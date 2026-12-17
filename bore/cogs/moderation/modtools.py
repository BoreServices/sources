"""Moderation case log + extended punishments for bore.

This cog adds to the moderation suite in ``cogs/moderation/moderation.py``
(which is untouched):

* New punishments: ``tempban``, ``softban``, ``massban``, ``hardban`` /
  ``removehardban`` / ``hardbanlist``, ``temprole`` / ``temprolelist`` and
  ``unbanall`` / ``unbanallcancel``.
* A guild-scoped case log (``case``, ``history``, ``reason``, ``proof``,
  ``notes``) with sequential per-guild case numbers.
* Audit-log listeners that auto-create cases for out-of-band actions taken
  via Discord's UI (ban, kick, timeout).
* Scheduler handlers that expire temporary punishments (unban / role
  removal) and mark their cases inactive.

Manual integration for ``warn``
-------------------------------
``warn`` lives in ``moderation.py`` and cannot be intercepted by a listener.
To route warns into the case log, add to its ``warn`` command, after the
warning is recorded:

    modtools = self.bot.get_cog("Moderation (Extended)")
    if modtools:
        await modtools.create_case(
            guild=ctx.guild, user=member, moderator=ctx.author,
            action="warn", reason=reason,
        )

Ban / kick / timeout are handled automatically by the audit-log listeners,
so no code changes are needed for those.
"""

from __future__ import annotations

import asyncio
import json
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse

import asyncpg  # FIX 6: moved from inside create_case to module top
import discord
from discord.ext import commands
from discord.ext.commands import BucketType, cooldown
from discord.utils import format_dt
from loguru import logger

from base.config import COLORS
from base.context import Context
from base.managers.predicates import has_permissions
from base.managers.types import CogMeta

_MODTOOLS_SCHEMA = """
CREATE TABLE IF NOT EXISTS mod_cases (
    id               BIGSERIAL PRIMARY KEY,
    case_number      INT          NOT NULL,
    guild_id         BIGINT       NOT NULL,
    user_id          BIGINT       NOT NULL,
    moderator_id     BIGINT       NOT NULL,
    action           TEXT         NOT NULL,
    reason           TEXT,
    duration_seconds INT,
    expires_at       TIMESTAMPTZ,
    active           BOOLEAN      NOT NULL DEFAULT TRUE,
    permanent        BOOLEAN      NOT NULL DEFAULT FALSE,
    proof            JSONB        NOT NULL DEFAULT '[]'::jsonb,
    created_at       TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
    updated_at       TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
    UNIQUE (guild_id, case_number)
);
-- A pre-existing mod_cases table (e.g. from an earlier moderation change)
-- may lack newer columns; add any missing ones instead of failing.
ALTER TABLE mod_cases ADD COLUMN IF NOT EXISTS case_number      INT;
ALTER TABLE mod_cases ADD COLUMN IF NOT EXISTS reason           TEXT;
ALTER TABLE mod_cases ADD COLUMN IF NOT EXISTS duration_seconds INT;
ALTER TABLE mod_cases ADD COLUMN IF NOT EXISTS expires_at       TIMESTAMPTZ;
ALTER TABLE mod_cases ADD COLUMN IF NOT EXISTS active           BOOLEAN NOT NULL DEFAULT TRUE;
ALTER TABLE mod_cases ADD COLUMN IF NOT EXISTS permanent        BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE mod_cases ADD COLUMN IF NOT EXISTS proof            JSONB   NOT NULL DEFAULT '[]'::jsonb;
ALTER TABLE mod_cases ADD COLUMN IF NOT EXISTS created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW();
ALTER TABLE mod_cases ADD COLUMN IF NOT EXISTS updated_at       TIMESTAMPTZ NOT NULL DEFAULT NOW();
CREATE INDEX IF NOT EXISTS mod_cases_guild_user ON mod_cases(guild_id, user_id);
CREATE INDEX IF NOT EXISTS mod_cases_active ON mod_cases(guild_id, active) WHERE active = TRUE;
CREATE INDEX IF NOT EXISTS mod_cases_expires ON mod_cases(expires_at) WHERE active = TRUE AND expires_at IS NOT NULL;
"""

_DURATION_PART = re.compile(r"(\d+(?:\.\d+)?)\s*([smhdw])", re.IGNORECASE)
_DURATION_UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}
_MENTION_RE = re.compile(r"^<@!?(\d+)>$")
_MAX_PROOFS = 20


class ModTools(CogMeta):
    """Extended punishments and the guild case log."""

    def __init__(self, bot) -> None:
        super().__init__(bot)
        self._unbanall_tasks: dict[int, asyncio.Task] = {}
        self._unbanall_cancelled: dict[int, bool] = {}

    async def cog_load(self) -> None:
        """Create the schema and register scheduler handlers."""
        await self.bot.pool.execute(_MODTOOLS_SCHEMA)
        self.bot.scheduler._handlers["modtools_tempban"] = self._handle_tempban_expiry
        self.bot.scheduler._handlers["modtools_temprole"] = self._handle_temprole_expiry
        await super().cog_load()

    async def cog_unload(self) -> None:
        """Unregister scheduler handlers and stop any unbanall task."""
        await super().cog_unload()
        self.bot.scheduler._handlers.pop("modtools_tempban", None)
        self.bot.scheduler._handlers.pop("modtools_temprole", None)
        # FIX 2: iterate a copy so _run_unbanall's finally can pop during cancellation
        for task in list(self._unbanall_tasks.values()):
            task.cancel()
        self._unbanall_tasks.clear()
        self._unbanall_cancelled.clear()

    async def cog_check(self, ctx: Context) -> bool:
        """Every command here is guild-scoped."""
        if ctx.guild is None:
            await ctx.warn("This command can only be used in a server.")
            return False
        return True

    # --------------------------------------------------------------- helpers #

    def _parse_duration(self, text: str) -> int:
        """Return total seconds from strings like ``1d12h30m``.

        Raises:
            ValueError: if the text is not a valid duration.
        """
        value = (text or "").strip().lower()
        if not value:
            raise ValueError("empty duration")
        total = sum(
            float(amount) * _DURATION_UNITS[unit]
            for amount, unit in _DURATION_PART.findall(value)
        )
        leftover = _DURATION_PART.sub("", value).strip(" ,")
        if total <= 0 or leftover:
            raise ValueError(f"invalid duration: {text!r}")
        return int(total)

    def _humanize_duration(self, seconds: int) -> str:
        """FIX 7: humanize a raw seconds count into ``7d`` / ``1h`` / ``45m``."""
        for unit, size in (("w", 604800), ("d", 86400), ("h", 3600), ("m", 60)):
            if seconds >= size and seconds % size == 0:
                return f"{seconds // size}{unit}"
        return f"{seconds}s"

    async def _next_case_number(self, guild_id: int) -> int:
        """Return the next sequential case number for a guild."""
        return await self.bot.pool.fetchval(
            "SELECT COALESCE(MAX(case_number), 0) + 1 FROM mod_cases WHERE guild_id = $1",
            guild_id,
        )

    async def _recent_case_exists(
        self, guild_id: int, user_id: int, within_seconds: int = 10
    ) -> bool:
        """Dedup helper: has this (guild, user) got a case in the last N seconds."""
        return bool(
            await self.bot.pool.fetchval(
                # FIX 9: idiomatic interval construction
                "SELECT 1 FROM mod_cases WHERE guild_id = $1 AND user_id = $2 "
                "AND created_at >= NOW() - ($3::int * INTERVAL '1 second') LIMIT 1",
                guild_id,
                user_id,
                within_seconds,
            )
        )

    def _short(self, value: str | None, limit: int = 60) -> str:
        """Collapse whitespace and truncate a reason for one-line display."""
        text = " ".join((value or "").split())
        return text if len(text) <= limit else text[: limit - 1] + "…"

    async def _guard_target(self, ctx: Context, member: discord.Member) -> bool:
        """Reject self/bot/owner/hierarchy targets. Warns and returns False."""
        if member.id == ctx.author.id:
            await ctx.warn("You cannot punish **yourself**.")
            return False
        if member.bot:
            await ctx.warn("You cannot punish **bots**.")
            return False
        if ctx.guild.owner_id == member.id:
            await ctx.warn("You cannot punish the **server owner**.")
            return False
        if ctx.guild.owner_id != ctx.author.id and ctx.author.top_role <= member.top_role:
            await ctx.warn("You cannot punish a member with an equal or higher role.")
            return False
        if ctx.guild.me and ctx.guild.me.top_role <= member.top_role:
            await ctx.warn("That member's top role is above or equal to mine.")
            return False
        return True

    def _proofs(self, row: dict) -> list[str]:
        """Return the proof list from a case row, whatever asyncpg gives back."""
        proof = row["proof"]
        if isinstance(proof, str):
            try:
                proof = json.loads(proof or "[]")
            except ValueError:
                return []
        return list(proof) if isinstance(proof, list) else []

    def _format_case_embed(self, ctx: Context, row: dict) -> discord.Embed:
        """Build a feature-rich embed for a case row."""
        embed = discord.Embed(color=COLORS.neutral, title=f"Case #{row['case_number']}")
        target = ctx.guild.get_member(row["user_id"])
        target_name = target.mention if target else f"<@{row['user_id']}>"
        embed.add_field(name="Action", value=row["action"], inline=True)
        embed.add_field(name="Target", value=target_name, inline=True)
        embed.add_field(name="Moderator", value=f"<@{row['moderator_id']}>", inline=True)
        embed.add_field(
            name="Reason", value=self._short(row["reason"], 200) or "No reason provided",
            inline=False,
        )
        if row["permanent"]:
            duration = "Permanent"
        elif row["duration_seconds"]:
            # FIX 7: humanized duration instead of raw "604,800s"
            duration = self._humanize_duration(row["duration_seconds"])
        else:
            duration = "—"
        embed.add_field(name="Duration", value=duration, inline=True)
        embed.add_field(name="Active", value="Yes" if row["active"] else "No", inline=True)
        embed.add_field(name="Proof", value=str(len(self._proofs(row))), inline=True)
        embed.add_field(name="Created", value=format_dt(row["created_at"], style="R"), inline=True)
        if row["expires_at"] is not None:
            embed.add_field(name="Expires", value=format_dt(row["expires_at"], style="R"), inline=True)
        return embed

    def _pages(self, title: str, lines: list[str], per_page: int = 10) -> list[discord.Embed]:
        """Chunk lines into paginated embeds."""
        return [
            discord.Embed(
                color=COLORS.neutral,
                title=title,
                description="\n".join(lines[i : i + per_page]),
            )
            for i in range(0, len(lines), per_page)
        ]

    # ------------------------------------------------------------- create_case #

    async def create_case(
        self,
        *,
        guild: discord.Guild,
        user: discord.abc.User,
        moderator: discord.abc.User,
        action: str,
        reason: str | None = None,
        duration_seconds: int | None = None,
        permanent: bool = False,
        active: bool = True,
    ) -> dict:
        """Insert a new case for (guild, user). Returns the row as a dict.

        Computes ``case_number`` as ``MAX(case_number) + 1`` for the guild and
        retries the insert up to 5 times on a ``(guild_id, case_number)``
        conflict (concurrent inserts). If ``duration_seconds`` is provided,
        sets ``expires_at = now + duration``; if ``permanent=True``, sets
        ``active=True`` and ``expires_at=NULL``.

        Public so ``moderation.py``'s ``warn`` command can call it.
        """
        now = datetime.now(timezone.utc)
        expires_at = None
        if permanent:
            active = True
        elif duration_seconds is not None:
            expires_at = now + timedelta(seconds=duration_seconds)
        for attempt in range(5):
            case_number = await self._next_case_number(guild.id)
            try:
                row = await self.bot.pool.fetchrow(
                    """
                    INSERT INTO mod_cases
                        (case_number, guild_id, user_id, moderator_id, action,
                         reason, duration_seconds, expires_at, active, permanent)
                    VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10)
                    RETURNING *
                    """,
                    case_number,
                    guild.id,
                    user.id,
                    moderator.id,
                    action,
                    reason,
                    duration_seconds,
                    expires_at,
                    active,
                    permanent,
                )
                return dict(row)
            except asyncpg.UniqueViolationError:
                logger.warning(
                    "create_case case_number conflict in {} (attempt {})",
                    guild.id,
                    attempt + 1,
                )
        raise RuntimeError(f"Could not create case in guild {guild.id} after 5 attempts")

    # -------------------------------------------------------------- tempban #

    @commands.command(
        name="tempban",
        aliases=["tb"],
        example="@user 7d spamming",
        description="Temporarily ban a member for a duration",
    )
    @has_permissions(ban_members=True)
    @commands.bot_has_permissions(ban_members=True)
    @cooldown(3, 10, BucketType.user)
    async def tempban(
        self, ctx: Context, member: discord.Member, duration: str, *, reason: str = "No reason provided"
    ) -> None:
        """Temporarily ban a member for a duration"""
        if not await self._guard_target(ctx, member):
            return
        try:
            secs = self._parse_duration(duration)
        except ValueError:
            return await ctx.warn("Invalid duration. Examples: `1h`, `7d`, `2w`, `1d12h`.")
        if secs > 365 * 86400:
            return await ctx.warn("Maximum tempban is 365 days.")
        try:
            await member.ban(reason=f"Tempban ({duration}): {reason}", delete_message_days=0)
        except discord.Forbidden:
            return await ctx.warn("I don't have permission to ban that member.")
        case = await self.create_case(
            guild=ctx.guild, user=member, moderator=ctx.author,
            action="tempban", reason=reason, duration_seconds=secs,
        )
        expires_at = datetime.now(timezone.utc) + timedelta(seconds=secs)
        await self.bot.scheduler.schedule(
            "modtools_tempban",
            expires_at,
            {"guild_id": ctx.guild.id, "user_id": member.id, "case_id": case["id"]},
            guild_id=ctx.guild.id,
        )
        await ctx.approve(
            f"Temporarily banned {member.mention} for **{duration}**. Case **#{case['case_number']}**."
        )

    # -------------------------------------------------------------- softban #

    @commands.command(
        name="softban",
        aliases=["sban"],
        example="@user spamming",
        description="Ban then immediately unban to purge 1 day of messages",
    )
    @has_permissions(ban_members=True)
    @commands.bot_has_permissions(ban_members=True)
    @cooldown(3, 10, BucketType.user)
    async def softban(
        self, ctx: Context, member: discord.Member, *, reason: str = "No reason provided"
    ) -> None:
        """Ban then immediately unban to purge 1 day of messages"""
        if not await self._guard_target(ctx, member):
            return
        try:
            await member.ban(reason=f"Softban: {reason}", delete_message_days=1)
            await ctx.guild.unban(member, reason=f"Softban: {reason}")
        except discord.Forbidden:
            return await ctx.warn("I don't have permission to ban that member.")
        case = await self.create_case(
            guild=ctx.guild, user=member, moderator=ctx.author,
            action="softban", reason=reason, active=False,
        )
        await ctx.approve(
            f"Softbanned {member.mention} (banned and unbanned to purge 1d of messages). "
            f"Case **#{case['case_number']}**."
        )

    # -------------------------------------------------------------- massban #

    @commands.command(
        name="massban",
        aliases=["mban"],
        example="123456789012345678,987654321098765432 raiding",
        description="Ban up to 20 user IDs at once",
    )
    @has_permissions(ban_members=True)
    @commands.bot_has_permissions(ban_members=True)
    @cooldown(1, 30, BucketType.user)
    async def massban(self, ctx: Context, *, input: str) -> None:
        """Ban up to 20 user IDs at once"""
        # FIX 3: consume leading IDs/mentions separated by any mix of
        # whitespace and commas; everything after the first non-ID token is
        # the reason. Handles "123, 456 raiding", "123 456 raiding",
        # "<@123> <@456> raiding", and "123,456" (no reason).
        tokens = re.split(r"[\s,]+", (input or "").strip())
        ids: list[int] = []
        i = 0
        while i < len(tokens):
            token = tokens[i]
            if not token:
                i += 1
                continue
            mention = _MENTION_RE.match(token)
            if mention:
                ids.append(int(mention.group(1)))
            elif token.isdigit():
                ids.append(int(token))
            else:
                break
            i += 1
        reason = " ".join(tokens[i:]).strip() or "Massban"
        if not ids:
            return await ctx.warn("Provide at least one user ID.")
        if len(ids) > 20:
            return await ctx.warn("Massban is limited to 20 users at a time.")
        success = 0
        for user_id in ids:
            member = ctx.guild.get_member(user_id)
            if member is not None and not await self._guard_target(ctx, member):
                continue
            target = discord.Object(id=user_id)
            try:
                await ctx.guild.ban(target, reason=f"Massban: {reason}", delete_message_days=0)
                await self.create_case(
                    guild=ctx.guild, user=target, moderator=ctx.author,
                    action="massban", reason=reason,
                )
                success += 1
            except (discord.NotFound, discord.Forbidden, ValueError) as exc:
                logger.warning("massban skipped {} in {}: {}", user_id, ctx.guild.id, exc)
        await ctx.approve(f"Banned **{success}/{len(ids)}** users. Failures logged.")

    # -------------------------------------------------------------- hardban #

    @commands.command(
        name="hardban",
        aliases=["hban"],
        example="@user raiding",
        description="Ban a user who is re-banned automatically if unbanned",
    )
    @has_permissions(administrator=True)
    @commands.bot_has_permissions(ban_members=True)
    @cooldown(3, 10, BucketType.user)
    async def hardban(
        self, ctx: Context, user: discord.User, *, reason: str = "No reason provided"
    ) -> None:
        """Ban a user who is re-banned automatically if unbanned"""
        existing = await self.bot.pool.fetchval(
            "SELECT id FROM mod_cases WHERE guild_id = $1 AND user_id = $2 "
            "AND action = 'hardban' AND active = TRUE",
            ctx.guild.id,
            user.id,
        )
        if existing is not None:
            return await ctx.warn("Already hardbanned.")
        try:
            await ctx.guild.ban(user, reason=f"Hardban: {reason}", delete_message_days=0)
        except discord.Forbidden:
            return await ctx.warn("I don't have permission to ban that member.")
        case = await self.create_case(
            guild=ctx.guild, user=user, moderator=ctx.author,
            action="hardban", reason=reason, permanent=True,
        )
        await ctx.approve(
            f"Hardbanned **{user}**. They will be re-banned if unbanned. "
            f"Case **#{case['case_number']}**."
        )

    @commands.command(
        name="removehardban",
        aliases=["rhb", "unhardban"],
        example="123456789012345678",
        description="Remove a hardban so the user can be unbanned",
    )
    @has_permissions(administrator=True)
    async def removehardban(
        self, ctx: Context, user_id: int, *, reason: str = "No reason given"
    ) -> None:
        """Remove a hardban so the user can be unbanned"""
        result = await self.bot.pool.execute(
            "UPDATE mod_cases SET active = FALSE, updated_at = NOW(), "
            "reason = COALESCE(reason, '') || ' [removed by ' || $3::text || ']' "
            "WHERE guild_id = $1 AND user_id = $2 AND action = 'hardban' AND active = TRUE",
            ctx.guild.id,
            user_id,
            ctx.author.id,
        )
        if result == "UPDATE 0":
            return await ctx.warn("That user is not hardbanned.")
        await ctx.approve(f"Removed hardban from <@{user_id}>. You may now unban them.")

    @commands.command(
        name="hardbanlist",
        aliases=["hblist"],
        example="",
        description="List active hardbans",
    )
    @has_permissions(administrator=True)
    async def hardbanlist(self, ctx: Context) -> None:
        """List active hardbans"""
        rows = await self.bot.pool.fetch(
            "SELECT user_id, reason, created_at, case_number FROM mod_cases "
            "WHERE guild_id = $1 AND action = 'hardban' AND active = TRUE "
            "ORDER BY created_at DESC",
            ctx.guild.id,
        )
        if not rows:
            return await ctx.warn("No active hardbans.")
        lines = [
            f"**#{row['case_number']}** <@{row['user_id']}> — "
            f"{self._short(row['reason'])} ({format_dt(row['created_at'], style='R')})"
            for row in rows
        ]
        await ctx.paginate(self._pages("Active hardbans", lines))

    # -------------------------------------------------------------- temprole #

    @commands.command(
        name="temprole",
        aliases=["trole"],
        example="@user 1h @Trial",
        description="Grant a role for a limited duration",
    )
    @has_permissions(manage_roles=True)
    @commands.bot_has_permissions(manage_roles=True)
    @cooldown(3, 10, BucketType.user)
    async def temprole(
        self, ctx: Context, member: discord.Member, duration: str, role: discord.Role
    ) -> None:
        """Grant a role for a limited duration"""
        try:
            secs = self._parse_duration(duration)
        except ValueError:
            return await ctx.warn("Invalid duration. Examples: `1h`, `7d`, `2w`, `1d12h`.")
        if secs > 90 * 86400:
            return await ctx.warn("Maximum temprole is 90 days.")
        if ctx.guild.me and role.position >= ctx.guild.me.top_role.position:
            return await ctx.warn("That role is above my top role.")
        try:
            await member.add_roles(role, reason=f"Temprole ({duration})")
        except discord.Forbidden:
            return await ctx.warn("I don't have permission to grant that role.")
        case = await self.create_case(
            guild=ctx.guild, user=member, moderator=ctx.author,
            action="temprole", reason=f"Granted {role.name}", duration_seconds=secs,
        )
        expires_at = datetime.now(timezone.utc) + timedelta(seconds=secs)
        await self.bot.scheduler.schedule(
            "modtools_temprole",
            expires_at,
            {
                "guild_id": ctx.guild.id,
                "user_id": member.id,
                "role_id": role.id,
                "case_id": case["id"],
            },
            guild_id=ctx.guild.id,
        )
        await ctx.approve(
            f"Granted {role.mention} to {member.mention} for **{duration}**. "
            f"Case **#{case['case_number']}**."
        )

    @commands.command(
        name="temprolelist",
        aliases=["trlist"],
        example="",
        description="List active temporary roles",
    )
    @has_permissions(manage_roles=True)
    async def temprolelist(self, ctx: Context) -> None:
        """List active temporary roles"""
        rows = await self.bot.pool.fetch(
            "SELECT case_number, user_id, expires_at, reason FROM mod_cases "
            "WHERE guild_id = $1 AND action = 'temprole' AND active = TRUE "
            "ORDER BY expires_at",
            ctx.guild.id,
        )
        if not rows:
            return await ctx.warn("No active temporary roles.")
        lines = []
        for row in rows:
            role_name = (row["reason"] or "").removeprefix("Granted ").strip() or "unknown"
            expires = (
                format_dt(row["expires_at"], style="R") if row["expires_at"] else "—"
            )
            lines.append(
                f"**#{row['case_number']}** <@{row['user_id']}> — {role_name} — expires {expires}"
            )
        await ctx.paginate(self._pages("Active temporary roles", lines))

    # -------------------------------------------------------------- unbanall #

    @commands.command(
        name="unbanall",
        aliases=["massunban"],
        example="",
        description="Unban every banned user in the server",
    )
    @has_permissions(administrator=True)
    @commands.bot_has_permissions(ban_members=True)
    async def unbanall(self, ctx: Context) -> None:
        """Unban every banned user in the server"""
        if ctx.guild.id in self._unbanall_tasks:
            return await ctx.warn("An unbanall is already running.")
        has_bans = False
        async for _ in ctx.guild.bans(limit=1):
            has_bans = True
            break
        if not has_bans:
            return await ctx.warn("This server has no bans.")

        cog = self

        class ConfirmView(discord.ui.View):
            def __init__(self, author_id: int) -> None:
                super().__init__(timeout=60)
                self.author_id = author_id
                self.confirmed = False

            async def interaction_check(self, interaction: discord.Interaction) -> bool:
                if interaction.user.id != self.author_id:
                    await interaction.response.send_message(
                        "You cannot confirm this action.", ephemeral=True
                    )
                    return False
                return True

            @discord.ui.button(label="Yes", style=discord.ButtonStyle.green)
            async def yes(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
                self.confirmed = True
                await interaction.response.edit_message(view=self)
                self.stop()

            @discord.ui.button(label="No", style=discord.ButtonStyle.red)
            async def no(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
                await interaction.response.edit_message(
                    embed=discord.Embed(color=COLORS.neutral, description="Cancelled."),
                    view=None,
                )
                self.stop()

        view = ConfirmView(ctx.author.id)
        message = await ctx.send(
            embed=discord.Embed(
                color=COLORS.neutral,
                description=(
                    "This will **unban every banned user** in this server. "
                    "This cannot be undone. Are you sure?"
                ),
            ),
            view=view,
        )
        await view.wait()
        if not view.confirmed:
            return
        try:
            await message.edit(view=None)
        except discord.HTTPException:
            pass
        self._unbanall_cancelled.pop(ctx.guild.id, None)
        self._unbanall_tasks[ctx.guild.id] = asyncio.create_task(
            cog._run_unbanall(ctx), name=f"unbanall-{ctx.guild.id}"
        )

    async def _run_unbanall(self, ctx: Context) -> None:
        """Unban every banned user, updating a status embed as it goes."""
        guild_id = ctx.guild.id
        status_msg = await ctx.send(
            embed=discord.Embed(color=COLORS.neutral, description="Unbanning everyone…")
        )
        unban_count = 0
        errors = 0
        try:
            async for ban_entry in ctx.guild.bans(limit=None):
                if self._unbanall_cancelled.get(guild_id):
                    break
                try:
                    await ctx.guild.unban(ban_entry.user, reason=f"Unbanall by {ctx.author}")
                    unban_count += 1
                except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                    errors += 1
                if unban_count % 10 == 0:
                    try:
                        await status_msg.edit(
                            embed=discord.Embed(
                                color=COLORS.neutral,
                                description=f"Unbanned {unban_count} so far…",
                            )
                        )
                    except discord.HTTPException:
                        pass
                    await asyncio.sleep(1.0)  # rate-limit safety
            await status_msg.edit(
                embed=discord.Embed(
                    color=COLORS.approve,
                    description=f"Done: **{unban_count}** unbanned, **{errors}** errors.",
                )
            )
        except asyncio.CancelledError:
            logger.info("unbanall cancelled in {}", guild_id)
            raise
        # FIX 8: catch any other exception so the status embed isn't stuck forever
        except Exception:
            logger.exception("unbanall crashed in {}", guild_id)
            try:
                await status_msg.edit(
                    embed=discord.Embed(
                        color=COLORS.deny,
                        description="Unbanall failed. Check the logs.",
                    )
                )
            except discord.HTTPException:
                pass
        finally:
            self._unbanall_tasks.pop(guild_id, None)
            self._unbanall_cancelled.pop(guild_id, None)

    @commands.command(
        name="unbanallcancel",
        # FIX 5: "unbanall stop" cannot be an alias (contains a space)
        aliases=[],
        example="",
        description="Cancel a running unbanall",
    )
    @has_permissions(administrator=True)
    async def unbanallcancel(self, ctx: Context) -> None:
        """Cancel a running unbanall"""
        if ctx.guild.id not in self._unbanall_tasks:
            return await ctx.warn("No unbanall is running.")
        # Let the loop exit cleanly at its next iteration; do not task.cancel()
        # (that could leave a partial state).
        self._unbanall_cancelled[ctx.guild.id] = True
        await ctx.approve("Cancelling unbanall…")

    # ------------------------------------------------------------------ case #

    @commands.command(
        name="case",
        aliases=["caselog", "cl"],
        example="42",
        description="View a specific moderation case",
    )
    @has_permissions(manage_messages=True)
    async def case(self, ctx: Context, case_number: int) -> None:
        """View a specific moderation case"""
        row = await self.bot.pool.fetchrow(
            "SELECT * FROM mod_cases WHERE guild_id = $1 AND case_number = $2",
            ctx.guild.id,
            case_number,
        )
        if row is None:
            return await ctx.warn(f"No case **#{case_number}** in this server.")
        await ctx.send(embed=self._format_case_embed(ctx, dict(row)))

    # --------------------------------------------------------------- history #

    @commands.group(
        name="history",
        aliases=["hist", "hi"],
        invoke_without_command=True,
        example="@user",
        description="View a member's moderation history",
    )
    @has_permissions(manage_messages=True)
    async def history(self, ctx: Context, member: discord.Member = None) -> None:
        """View a member's moderation history"""
        member = member or ctx.author
        rows = await self.bot.pool.fetch(
            "SELECT * FROM mod_cases WHERE guild_id = $1 AND user_id = $2 "
            "AND action <> 'note' ORDER BY created_at DESC",
            ctx.guild.id,
            member.id,
        )
        if not rows:
            return await ctx.warn(f"No cases on file for {member.mention}.")
        lines = []
        for row in rows:
            dot = "🟢" if row["active"] else "⚪"
            lines.append(
                f"{dot} **#{row['case_number']}** · **{row['action']}** · "
                f"{self._short(row['reason'])} · {format_dt(row['created_at'], style='R')} "
                f"· by <@{row['moderator_id']}>"
            )
        await ctx.paginate(self._pages(f"History for {member.display_name}", lines))

    @history.command(
        name="remove",
        aliases=["del"],
        example="@user 42",
        description="Delete a single case from a member's history",
    )
    @has_permissions(manage_messages=True)
    async def history_remove(
        self, ctx: Context, member: discord.Member, case_number: int
    ) -> None:
        """Delete a single case from a member's history"""
        result = await self.bot.pool.execute(
            "DELETE FROM mod_cases WHERE guild_id = $1 AND user_id = $2 "
            "AND case_number = $3",
            ctx.guild.id,
            member.id,
            case_number,
        )
        if result == "DELETE 0":
            return await ctx.warn("Case not found.")
        await ctx.approve(f"Removed case **#{case_number}**.")

    @history.command(
        name="removeall",
        aliases=["delall", "clear"],
        example="@user",
        description="Delete all cases for a member",
    )
    @has_permissions(administrator=True)
    async def history_removeall(self, ctx: Context, member: discord.Member) -> None:
        """Delete all cases for a member"""
        result = await self.bot.pool.execute(
            "DELETE FROM mod_cases WHERE guild_id = $1 AND user_id = $2",
            ctx.guild.id,
            member.id,
        )
        count = int(result.split()[-1]) if result else 0
        if count == 0:
            return await ctx.warn("No cases to remove.")
        await ctx.approve(f"Removed **{count}** cases for {member.mention}.")

    # ---------------------------------------------------------------- reason #

    @commands.command(
        name="reason",
        example="42 spamming #general",
        description="Edit the reason on a case",
    )
    @has_permissions(manage_messages=True)
    async def reason(self, ctx: Context, case_number: int, *, reason: str) -> None:
        """Edit the reason on a case"""
        result = await self.bot.pool.execute(
            "UPDATE mod_cases SET reason = $1, updated_at = NOW() "
            "WHERE guild_id = $2 AND case_number = $3",
            reason,
            ctx.guild.id,
            case_number,
        )
        if result == "UPDATE 0":
            return await ctx.warn("Case not found.")
        await ctx.approve(f"Updated reason on case **#{case_number}**.")

    # ------------------------------------------------------------------ proof #

    @commands.group(
        name="proof",
        aliases=["evidence"],
        invoke_without_command=True,
        example="42 https://cdn.discordapp.com/…",
        description="Manage evidence attached to a case",
    )
    @has_permissions(manage_messages=True)
    async def proof(self, ctx: Context) -> None:
        """Manage evidence attached to a case"""
        await ctx.send_help(ctx.command)

    @proof.command(
        name="add",
        example="42 https://cdn.discordapp.com/…",
        description="Attach evidence to a case",
    )
    @has_permissions(manage_messages=True)
    async def proof_add(
        self, ctx: Context, case_number: int, *, url_or_attachment: str = None
    ) -> None:
        """Attach evidence to a case"""
        if ctx.message.attachments:
            url = ctx.message.attachments[0].url
        elif url_or_attachment and urlparse(url_or_attachment).scheme in {"http", "https"}:
            url = url_or_attachment
        else:
            return await ctx.warn("Provide a URL or attach a file.")
        if urlparse(url).scheme not in {"http", "https"} or not urlparse(url).netloc:
            return await ctx.warn("Provide a valid http(s) URL.")
        row = await self.bot.pool.fetchrow(
            "SELECT proof FROM mod_cases WHERE guild_id = $1 AND case_number = $2",
            ctx.guild.id,
            case_number,
        )
        if row is None:
            return await ctx.warn("Case not found.")
        if len(self._proofs(dict(row))) >= _MAX_PROOFS:
            return await ctx.warn("This case already has the maximum of 20 proofs.")
        count = await self.bot.pool.fetchval(
            "UPDATE mod_cases SET proof = proof || jsonb_build_array($1::text), "
            "updated_at = NOW() WHERE guild_id = $2 AND case_number = $3 "
            "RETURNING jsonb_array_length(proof)",
            url,
            ctx.guild.id,
            case_number,
        )
        await ctx.approve(f"Added proof #{count} to case **#{case_number}**.")

    @proof.command(
        name="remove",
        example="42 1",
        description="Remove a piece of evidence from a case",
    )
    @has_permissions(manage_messages=True)
    async def proof_remove(
        self, ctx: Context, case_number: int, index: int
    ) -> None:
        """Remove a piece of evidence from a case"""
        row = await self.bot.pool.fetchrow(
            "SELECT proof FROM mod_cases WHERE guild_id = $1 AND case_number = $2",
            ctx.guild.id,
            case_number,
        )
        if row is None:
            return await ctx.warn("Case not found.")
        if not (1 <= index <= len(self._proofs(dict(row)))):
            return await ctx.warn("Invalid index.")
        # FIX 1: cast to int4 so the JSONB array-remove operator resolves.
        # asyncpg sends Python int as int8; Postgres only has jsonb - integer.
        await self.bot.pool.execute(
            "UPDATE mod_cases SET proof = proof - $1::int, updated_at = NOW() "
            "WHERE guild_id = $2 AND case_number = $3",
            index - 1,
            ctx.guild.id,
            case_number,
        )
        await ctx.approve(f"Removed proof #{index} from case **#{case_number}**.")

    @proof.command(
        name="view",
        aliases=["list"],
        example="42",
        description="List evidence attached to a case",
    )
    @has_permissions(manage_messages=True)
    async def proof_view(self, ctx: Context, case_number: int) -> None:
        """List evidence attached to a case"""
        row = await self.bot.pool.fetchrow(
            "SELECT proof FROM mod_cases WHERE guild_id = $1 AND case_number = $2",
            ctx.guild.id,
            case_number,
        )
        if row is None:
            return await ctx.warn("Case not found.")
        proofs = self._proofs(dict(row))
        if not proofs:
            return await ctx.warn("No proofs on this case.")
        lines = [f"**[{i}]** {url}" for i, url in enumerate(proofs, 1)]
        embed = discord.Embed(
            color=COLORS.neutral,
            title=f"Proof for case #{case_number}",
            description="\n".join(lines),
        )
        await ctx.send(embed=embed)

    # ------------------------------------------------------------------ notes #

    @commands.group(
        name="notes",
        aliases=["note"],
        invoke_without_command=True,
        example="@user",
        description="View or manage staff notes on a member",
    )
    @has_permissions(manage_messages=True)
    async def notes(self, ctx: Context, member: discord.Member = None) -> None:
        """View or manage staff notes on a member"""
        member = member or ctx.author
        rows = await self.bot.pool.fetch(
            "SELECT * FROM mod_cases WHERE guild_id = $1 AND user_id = $2 "
            "AND action = 'note' ORDER BY created_at DESC",
            ctx.guild.id,
            member.id,
        )
        if not rows:
            return await ctx.warn(f"No notes on {member.mention}.")
        lines = [
            f"**#{row['case_number']}** {self._short(row['reason'])} "
            f"— {format_dt(row['created_at'], style='R')}"
            for row in rows
        ]
        await ctx.paginate(self._pages(f"Notes for {member.display_name}", lines))

    @notes.command(
        name="add",
        example="@user watch this user",
        description="Add a note to a member",
    )
    @has_permissions(manage_messages=True)
    async def notes_add(
        self, ctx: Context, member: discord.Member, *, note: str
    ) -> None:
        """Add a note to a member"""
        case = await self.create_case(
            guild=ctx.guild, user=member, moderator=ctx.author,
            action="note", reason=note, active=False,
        )
        await ctx.approve(f"Added note **#{case['case_number']}** to {member.mention}.")

    @notes.command(
        name="remove",
        aliases=["del"],
        example="@user 42",
        description="Remove a note from a member",
    )
    @has_permissions(manage_messages=True)
    async def notes_remove(
        self, ctx: Context, member: discord.Member, case_number: int
    ) -> None:
        """Remove a note from a member"""
        result = await self.bot.pool.execute(
            "DELETE FROM mod_cases WHERE guild_id = $1 AND user_id = $2 "
            "AND action = 'note' AND case_number = $3",
            ctx.guild.id,
            member.id,
            case_number,
        )
        if result == "DELETE 0":
            return await ctx.warn("Note not found.")
        await ctx.approve(f"Removed note **#{case_number}**.")

    @notes.command(
        name="clear",
        aliases=["reset"],
        example="@user",
        description="Delete all notes for a member",
    )
    @has_permissions(manage_messages=True)
    async def notes_clear(self, ctx: Context, member: discord.Member) -> None:
        """Delete all notes for a member"""
        result = await self.bot.pool.execute(
            "DELETE FROM mod_cases WHERE guild_id = $1 AND user_id = $2 AND action = 'note'",
            ctx.guild.id,
            member.id,
        )
        count = int(result.split()[-1]) if result else 0
        if count == 0:
            return await ctx.warn("No notes to clear.")
        await ctx.approve(f"Cleared **{count}** notes for {member.mention}.")

    # ------------------------------------------------------- audit log listen #

    async def _audit_entry(self, guild, action):
        """Fetch the newest audit-log entry for an action, or None."""
        try:
            async for entry in guild.audit_logs(limit=1, action=action):
                return entry
        except (discord.Forbidden, discord.HTTPException) as exc:
            logger.warning("audit log fetch failed in {}: {}", guild.id, exc)
        return None

    @commands.Cog.listener()
    async def on_member_ban(self, guild, user) -> None:
        """Auto-log bans taken via Discord's UI or by other bots."""
        if await self._recent_case_exists(guild.id, user.id):
            return
        entry = await self._audit_entry(guild, discord.AuditLogAction.ban)
        if entry is None or entry.target.id != user.id:
            return
        if entry.created_at < datetime.now(timezone.utc) - timedelta(seconds=10):
            return
        await self.create_case(
            guild=guild, user=user, moderator=entry.user,
            action="ban", reason=entry.reason or None,
        )

    @commands.Cog.listener()
    async def on_member_remove(self, guild, user) -> None:
        """Auto-log kicks taken via Discord's UI or by other bots."""
        if await self._recent_case_exists(guild.id, user.id):
            return
        entry = await self._audit_entry(guild, discord.AuditLogAction.kick)
        if entry is None or entry.target.id != user.id:
            return
        if entry.created_at < datetime.now(timezone.utc) - timedelta(seconds=10):
            return
        await self.create_case(
            guild=guild, user=user, moderator=entry.user,
            action="kick", reason=entry.reason or None,
        )

    @commands.Cog.listener()
    async def on_member_update(self, before, after) -> None:
        """Auto-log timeouts taken via Discord's UI or by other bots."""
        before_timeout = getattr(before, "timed_out_until", None)
        after_timeout = getattr(after, "timed_out_until", None)
        if before_timeout == after_timeout or after_timeout is None:
            return
        if await self._recent_case_exists(after.guild.id, after.id):
            return
        entry = await self._audit_entry(
            after.guild, discord.AuditLogAction.member_update
        )
        if entry is None or entry.target.id != after.id:
            return
        duration = max(0, int((after_timeout - datetime.now(timezone.utc)).total_seconds()))
        await self.create_case(
            guild=after.guild, user=after, moderator=entry.user,
            action="timeout", duration_seconds=duration,
            reason=entry.reason or "No reason provided",
        )

    @commands.Cog.listener()
    async def on_member_unban(self, guild, user) -> None:
        """Re-ban hardbanned users who are unbanned via Discord's UI."""
        row = await self.bot.pool.fetchval(
            "SELECT id FROM mod_cases WHERE guild_id = $1 AND user_id = $2 "
            "AND action = 'hardban' AND active = TRUE",
            guild.id,
            user.id,
        )
        if row is None:
            return
        # Pre-insert the re-ban case so on_member_ban dedups against it.
        # FIX 4: if the re-ban itself fails, roll the case back so the log
        # does not claim a re-ban that did not happen.
        case = await self.create_case(
            guild=guild, user=user, moderator=self.bot.user,
            action="hardban", reason="Auto-rebanned after unban attempt",
            permanent=True,
        )
        try:
            await guild.ban(user, reason="Hardban enforcement (auto-reban)", delete_message_days=0)
            logger.info("hardban: re-banned {} in {}", user.id, guild.id)
        except (discord.Forbidden, discord.HTTPException) as exc:
            logger.warning("hardban re-ban failed for {} in {}: {}", user.id, guild.id, exc)
            await self.bot.pool.execute(
                "DELETE FROM mod_cases WHERE id = $1", case["id"],
            )

    # ------------------------------------------------------ scheduler handlers #
    # Plain async methods (not listeners) registered in cog_load as
    # ``bot.scheduler._handlers["modtools_tempban"]`` / ``["modtools_temprole"]``.

    async def _handle_tempban_expiry(self, bot, payload: dict) -> None:
        """Unban the user and deactivate the tempban case."""
        guild = bot.get_guild(payload["guild_id"])
        if guild is None:
            return
        try:
            await guild.unban(
                discord.Object(id=payload["user_id"]), reason="Tempban expired"
            )
        except (discord.NotFound, discord.Forbidden) as exc:
            logger.warning(
                "tempban expiry unban failed for {} in {}: {}",
                payload["user_id"],
                payload["guild_id"],
                exc,
            )
        await bot.pool.execute(
            "UPDATE mod_cases SET active = FALSE, updated_at = NOW() WHERE id = $1",
            payload["case_id"],
        )

    async def _handle_temprole_expiry(self, bot, payload: dict) -> None:
        """Remove the temporary role and deactivate the temprole case."""
        guild = bot.get_guild(payload["guild_id"])
        if guild is None:
            return
        member = guild.get_member(payload["user_id"])
        role = guild.get_role(payload["role_id"])
        if member and role and role in member.roles:
            try:
                await member.remove_roles(role, reason="Temprole expired")
            except (discord.Forbidden, discord.HTTPException) as exc:
                logger.warning("temprole expiry remove failed: {}", exc)
        await bot.pool.execute(
            "UPDATE mod_cases SET active = FALSE, updated_at = NOW() WHERE id = $1",
            payload["case_id"],
        )


ModTools.__cog_name__ = "Moderation (Extended)"


async def setup(bot) -> None:
    await bot.add_cog(ModTools(bot))
