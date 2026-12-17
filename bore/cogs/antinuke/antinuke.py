import asyncio
import time
from dataclasses import dataclass, field
from functools import partial
from typing import Awaitable, Callable, Dict, List, Literal, Optional, Set, Tuple, Union

import discord
from discord import (
    AuditLogAction,
    AuditLogEntry,
    ChannelType,
    Embed,
    Guild,
    Member,
    Object,
    Permissions,
    TextChannel,
    User,
)
from discord.ext.commands import Cog as CogBase, CommandError, group
from discord.utils import utcnow
from loguru import logger

from base.config import COLORS, EMOJIS
from base.context import Context
from base.managers.types import CogMeta

# --------------------------------------------------------------------------- #
# Constants
# --------------------------------------------------------------------------- #

MODULES: Dict[str, str] = {
    "ban": "Mass Member Ban",
    "kick": "Mass Member Kick",
    "role": "Role Deletion",
    "rolecreate": "Role Creation",
    "channel": "Channel Creation/Deletion",
    "emoji": "Emoji Deletion",
    "webhook": "Webhook Creation",
    "invite": "Invite Deletion",
    "botadd": "Bot Additions",
    "prune": "Member Prune",
    "vanity": "Vanity URL Changes",
    "guild": "Server Rename",
}

# Modules that punish on the very first action (no threshold).
INSTANT = {"botadd", "prune", "vanity", "guild", "permissions"}

PUNISHMENTS = ["ban", "kick", "stripstaff", "kickstripstaff"]

DANGEROUS_PERMISSIONS = [
    "administrator",
    "manage_guild",
    "manage_roles",
    "manage_channels",
    "manage_webhooks",
    "ban_members",
    "kick_members",
    "mention_everyone",
    "manage_messages",
]

ACTION_MAP: Dict[AuditLogAction, str] = {
    AuditLogAction.ban: "ban",
    AuditLogAction.kick: "kick",
    AuditLogAction.role_delete: "role",
    AuditLogAction.role_create: "rolecreate",
    AuditLogAction.channel_delete: "channel",
    AuditLogAction.channel_create: "channel",
    AuditLogAction.emoji_delete: "emoji",
    AuditLogAction.webhook_create: "webhook",
    AuditLogAction.invite_delete: "invite",
    AuditLogAction.bot_add: "botadd",
    AuditLogAction.member_prune: "prune",
}
if hasattr(AuditLogAction, "bulk_ban"):
    ACTION_MAP[AuditLogAction.bulk_ban] = "ban"

DEFAULT_WINDOW = 10  # seconds
DEFAULT_THRESHOLD = 3
PUNISH_MEMORY = 120  # seconds a punished user's further actions get reverted
MAX_WINDOW = 60

USAGE = "(on or off) --do <punishment> --threshold <amount>"
USAGE_INSTANT = "(on or off) --do <punishment>"

Revert = Callable[[], Awaitable[object]]


@dataclass
class GuildState:
    enabled: bool = True
    log_channel: Optional[int] = None
    window: int = DEFAULT_WINDOW
    modules: Dict[str, dict] = field(default_factory=dict)
    whitelist: Set[int] = field(default_factory=set)
    admins: Set[int] = field(default_factory=set)
    # (type, permission) -> punishment
    permissions: Dict[Tuple[str, str], str] = field(default_factory=dict)


class Antinuke(CogMeta):
    """Protects guilds against destructive actions taken by compromised accounts."""

    def __init__(self, bot) -> None:
        self.bot = bot
        self.cache: Dict[int, GuildState] = {}
        # (guild_id, user_id, module) -> [(timestamp, revert)]
        self.buckets: Dict[Tuple[int, int, str], List[Tuple[float, Optional[Revert]]]] = {}
        # (guild_id, user_id) -> timestamp of last punishment
        self.punished: Dict[Tuple[int, int], float] = {}
        self._last_sweep = time.monotonic()

    def cog_check(self, ctx: Context):
        return True

    async def cog_load(self) -> None:
        await self._load()

    # ----------------------------------------------------------------------- #
    # State / cache
    # ----------------------------------------------------------------------- #

    async def _load(self, guild_ids: Optional[List[int]] = None) -> None:
        ids = guild_ids if guild_ids is not None else [g.id for g in self.bot.guilds]
        if not ids:
            return

        pool = self.bot.pool
        cfg, modules, whitelist, admins, perms = await asyncio.gather(
            pool.fetch(
                "SELECT guild_id, enabled, log_channel_id, window_seconds "
                "FROM antinuke_guild WHERE guild_id = ANY($1::bigint[])",
                ids,
            ),
            pool.fetch(
                "SELECT guild_id, module, punishment, threshold "
                "FROM antinuke_settings WHERE guild_id = ANY($1::bigint[])",
                ids,
            ),
            pool.fetch(
                "SELECT guild_id, object_id FROM antinuke_whitelist "
                "WHERE guild_id = ANY($1::bigint[]) AND mode = 'user'",
                ids,
            ),
            pool.fetch(
                "SELECT guild_id, user_id FROM antinuke_admins WHERE guild_id = ANY($1::bigint[])",
                ids,
            ),
            pool.fetch(
                "SELECT guild_id, type, permission, punishment "
                "FROM antinuke_permissions WHERE guild_id = ANY($1::bigint[])",
                ids,
            ),
        )

        states = {gid: GuildState() for gid in ids}

        for row in cfg:
            state = states[row["guild_id"]]
            state.enabled = row["enabled"]
            state.log_channel = row["log_channel_id"]
            state.window = min(row["window_seconds"] or DEFAULT_WINDOW, MAX_WINDOW)

        for row in modules:
            states[row["guild_id"]].modules[row["module"]] = {
                "punishment": row["punishment"],
                "threshold": row["threshold"],
            }

        for row in whitelist:
            states[row["guild_id"]].whitelist.add(row["object_id"])

        for row in admins:
            states[row["guild_id"]].admins.add(row["user_id"])

        for row in perms:
            states[row["guild_id"]].permissions[(row["type"], row["permission"])] = (
                row["punishment"] or "stripstaff"
            )

        self.cache.update(states)

    async def _state(self, guild_id: int) -> GuildState:
        if guild_id not in self.cache:
            await self._load([guild_id])

        return self.cache.get(guild_id) or GuildState()

    @CogBase.listener()
    async def on_guild_join(self, guild: Guild) -> None:
        await self._load([guild.id])

    @CogBase.listener()
    async def on_guild_remove(self, guild: Guild) -> None:
        self.cache.pop(guild.id, None)

    # ----------------------------------------------------------------------- #
    # Core logic
    # ----------------------------------------------------------------------- #

    @staticmethod
    def _dangerous(role: discord.Role) -> bool:
        return any(getattr(role.permissions, perm, False) for perm in DANGEROUS_PERMISSIONS)

    def _exempt(self, guild: Guild, state: GuildState, user_id: int) -> bool:
        """Only the owner, this bot and explicitly whitelisted users are exempt.

        Antinuke admins are intentionally NOT exempt: a compromised admin is exactly
        the threat this cog exists to stop.
        """
        return (
            user_id == guild.owner_id
            or user_id == self.bot.user.id
            or user_id in state.whitelist
        )

    def _sweep(self, now: float) -> None:
        if now - self._last_sweep < 60:
            return

        self._last_sweep = now

        for key in [k for k, hits in self.buckets.items() if not hits or now - hits[-1][0] > MAX_WINDOW]:
            self.buckets.pop(key, None)

        for key in [k for k, at in self.punished.items() if now - at > PUNISH_MEMORY]:
            self.punished.pop(key, None)

    def _record(
        self,
        key: Tuple[int, int, str],
        revert: Optional[Revert],
        window: int,
        now: float,
    ) -> List[Tuple[float, Optional[Revert]]]:
        hits = [hit for hit in self.buckets.get(key, []) if now - hit[0] < window]
        hits.append((now, revert))
        self.buckets[key] = hits

        return hits

    async def _safe_revert(self, revert: Optional[Revert]) -> bool:
        if revert is None:
            return False

        try:
            await revert()
            return True
        except (discord.Forbidden, discord.HTTPException, discord.NotFound) as error:
            logger.warning(f"Antinuke revert failed: {error}")
            return False

    async def _handle(
        self,
        guild: Guild,
        user_id: Optional[int],
        module: str,
        settings: dict,
        revert: Optional[Revert] = None,
    ) -> None:
        if user_id is None:
            return

        state = await self._state(guild.id)

        if not state.enabled or self._exempt(guild, state, user_id):
            return

        now = time.monotonic()
        self._sweep(now)

        user_key = (guild.id, user_id)

        # Already punished: don't punish again, just undo whatever they do next.
        if now - self.punished.get(user_key, 0) < PUNISH_MEMORY:
            await self._safe_revert(revert)
            return

        threshold = 1 if module in INSTANT else max(1, settings.get("threshold") or DEFAULT_THRESHOLD)

        bucket_key = (guild.id, user_id, module)
        hits = self._record(bucket_key, revert, state.window, now)

        if len(hits) < threshold:
            return

        # Everything up to here is synchronous, so concurrent events for the same
        # user can't both reach this point.
        self.punished[user_key] = now
        self.buckets.pop(bucket_key, None)

        reason = f"Antinuke: {MODULES.get(module, module)} {len(hits)}/{threshold}"
        logger.info(f"Antinuke triggered: {module} in {guild.name} by {user_id}")

        result = await self._punish(guild, user_id, settings["punishment"], reason)

        outcomes = await asyncio.gather(*(self._safe_revert(h[1]) for h in hits))
        reverted = sum(1 for ok in outcomes if ok)

        await self._alert(guild, state, user_id, module, len(hits), threshold, settings["punishment"], result, reverted)

    async def _punish(self, guild: Guild, user_id: int, punishment: str, reason: str) -> str:
        member = guild.get_member(user_id)
        results: List[str] = []

        if punishment == "ban":
            try:
                await guild.ban(Object(id=user_id), reason=reason)
                return "banned"
            except discord.Forbidden:
                return "ban failed (missing permissions or role hierarchy)"
            except discord.HTTPException as error:
                return f"ban failed ({error.status})"

        if member is None:
            return "user is no longer in the server"

        if punishment in ("stripstaff", "kickstripstaff"):
            try:
                removed = await self._strip(member, reason)
                results.append(f"stripped {removed} role(s)")
            except discord.Forbidden:
                results.append("role strip failed (hierarchy)")
            except discord.HTTPException as error:
                results.append(f"role strip failed ({error.status})")

        if punishment in ("kick", "kickstripstaff"):
            try:
                await member.kick(reason=reason)
                results.append("kicked")
            except discord.Forbidden:
                results.append("kick failed (hierarchy)")
            except discord.HTTPException as error:
                results.append(f"kick failed ({error.status})")

        return ", ".join(results)

    async def _strip(self, member: Member, reason: str) -> int:
        """Removes only roles that carry dangerous permissions."""
        top = member.guild.me.top_role
        keep: List[discord.Role] = []
        removed = 0

        for role in member.roles:
            if role.is_default():
                continue

            if role.managed or role >= top or not self._dangerous(role):
                keep.append(role)
            else:
                removed += 1

        if removed:
            await member.edit(roles=keep, reason=reason)

        return removed

    async def _alert(
        self,
        guild: Guild,
        state: GuildState,
        user_id: int,
        module: str,
        count: int,
        threshold: int,
        punishment: str,
        result: str,
        reverted: int,
    ) -> None:
        user = self.bot.get_user(user_id)

        embed = Embed(
            color=COLORS.neutral,
            title="Antinuke Triggered",
            description=f"<@{user_id}> (`{user_id}`) triggered **{MODULES.get(module, module)}**.",
        )
        embed.add_field(name="Actions", value=f"{count}/{threshold}", inline=True)
        embed.add_field(name="Punishment", value=f"{punishment}: {result}", inline=True)
        embed.add_field(name="Actions reverted", value=str(reverted), inline=True)

        if user:
            embed.set_author(name=str(user), icon_url=user.display_avatar.url)

        channel = guild.get_channel(state.log_channel) if state.log_channel else None

        try:
            if channel:
                await channel.send(embed=embed)
            elif guild.owner:
                await guild.owner.send(embed=embed)
        except discord.HTTPException:
            pass

    # ----------------------------------------------------------------------- #
    # Reverting damage
    # ----------------------------------------------------------------------- #

    async def _revert_entry(self, entry: AuditLogEntry) -> None:
        guild = entry.guild
        action = entry.action
        before = entry.before
        reason = "Antinuke: reverting action"
        target_id = entry.target_id

        if action is AuditLogAction.ban and target_id:
            await guild.unban(Object(id=target_id), reason=reason)

        elif action is AuditLogAction.role_delete:
            await guild.create_role(
                name=getattr(before, "name", "restored-role"),
                permissions=getattr(before, "permissions", Permissions.none()),
                colour=getattr(before, "colour", discord.Colour.default()),
                hoist=getattr(before, "hoist", False),
                mentionable=getattr(before, "mentionable", False),
                reason=reason,
            )

        elif action is AuditLogAction.role_create:
            role = guild.get_role(target_id)
            if role:
                await role.delete(reason=reason)

        elif action is AuditLogAction.channel_create:
            channel = guild.get_channel(target_id)
            if channel:
                await channel.delete(reason=reason)

        elif action is AuditLogAction.channel_delete:
            await self._recreate_channel(guild, before, reason)

        elif action is AuditLogAction.webhook_create:
            for webhook in await guild.webhooks():
                if webhook.id == target_id:
                    await webhook.delete(reason=reason)
                    break

        elif action is AuditLogAction.bot_add and target_id:
            await guild.kick(Object(id=target_id), reason=reason)

        elif action is AuditLogAction.guild_update:
            if "name" in dict(before):
                await guild.edit(name=before.name, reason=reason)

        # Not reversible: kicks, emoji deletion (the image is gone), invite deletion
        # (codes can't be recreated) and member prunes.

    async def _recreate_channel(self, guild: Guild, before, reason: str) -> None:
        overwrites = dict(getattr(before, "overwrites", None) or [])
        name = getattr(before, "name", "restored-channel")
        ctype = getattr(before, "type", ChannelType.text)
        category = getattr(before, "category", None)
        if category is not None and not isinstance(category, discord.CategoryChannel):
            category = guild.get_channel(getattr(category, "id", 0))

        if ctype is ChannelType.category:
            await guild.create_category(name=name, overwrites=overwrites, reason=reason)
        elif ctype is ChannelType.voice:
            await guild.create_voice_channel(
                name=name,
                overwrites=overwrites,
                category=category,
                user_limit=getattr(before, "user_limit", 0) or 0,
                reason=reason,
            )
        else:
            await guild.create_text_channel(
                name=name,
                overwrites=overwrites,
                category=category,
                topic=getattr(before, "topic", None),
                nsfw=getattr(before, "nsfw", False),
                slowmode_delay=getattr(before, "slowmode_delay", 0) or 0,
                reason=reason,
            )

    # ----------------------------------------------------------------------- #
    # Listener (the only audit log event discord.py dispatches)
    # ----------------------------------------------------------------------- #

    @CogBase.listener()
    async def on_audit_log_entry_create(self, entry: AuditLogEntry) -> None:
        if entry.user_id is None:
            return

        guild = entry.guild
        state = await self._state(guild.id)

        if not state.enabled:
            return

        if entry.action is AuditLogAction.guild_update:
            return await self._on_guild_update(entry, state)

        if entry.action is AuditLogAction.role_update:
            return await self._on_role_update(entry, state)

        module = ACTION_MAP.get(entry.action)
        if not module:
            return

        settings = state.modules.get(module)
        if not settings:
            return

        # A whitelisted bot is allowed to join.
        if module == "botadd" and entry.target_id in state.whitelist:
            return

        await self._handle(
            guild,
            entry.user_id,
            module,
            settings,
            revert=partial(self._revert_entry, entry),
        )

    async def _on_guild_update(self, entry: AuditLogEntry, state: GuildState) -> None:
        changed = dict(entry.before)

        if "vanity_url_code" in changed and "vanity" in state.modules:
            # Vanity codes can't be restored through the API, so this only punishes.
            await self._handle(entry.guild, entry.user_id, "vanity", state.modules["vanity"])

        if "name" in changed and "guild" in state.modules:
            await self._handle(
                entry.guild,
                entry.user_id,
                "guild",
                state.modules["guild"],
                revert=partial(self._revert_entry, entry),
            )

    async def _on_role_update(self, entry: AuditLogEntry, state: GuildState) -> None:
        if not state.permissions:
            return

        before = getattr(entry.before, "permissions", None)
        after = getattr(entry.after, "permissions", None)

        if not isinstance(before, Permissions) or not isinstance(after, Permissions):
            return

        for (kind, permission), punishment in state.permissions.items():
            previously = getattr(before, permission, False)
            currently = getattr(after, permission, False)

            if previously == currently:
                continue

            if (kind == "grant" and currently) or (kind == "remove" and not currently):
                role = entry.guild.get_role(entry.target_id)
                revert = (
                    partial(role.edit, permissions=before, reason="Antinuke: reverting permission change")
                    if role
                    else None
                )

                await self._handle(
                    entry.guild,
                    entry.user_id,
                    "permissions",
                    {"punishment": punishment, "threshold": 1},
                    revert=revert,
                )
                break

    # ----------------------------------------------------------------------- #
    # Command helpers
    # ----------------------------------------------------------------------- #

    async def _check_admin(self, ctx: Context, owner_only: bool = False) -> GuildState:
        state = await self._state(ctx.guild.id)

        if ctx.author.id == ctx.guild.owner_id:
            return state

        if owner_only:
            raise CommandError("You must be the **server owner** to run this command.")

        if ctx.author.id in state.admins:
            return state

        raise CommandError("You must be an **antinuke admin** to run this command.")

    async def _set_module(
        self, ctx: Context, module: str, enabled: bool, punishment: str = None, threshold: int = None
    ) -> None:
        if enabled:
            await self.bot.pool.execute(
                """
                INSERT INTO antinuke_settings (guild_id, module, punishment, threshold)
                VALUES ($1, $2, $3, $4)
                ON CONFLICT (guild_id, module) DO UPDATE SET
                    punishment = EXCLUDED.punishment,
                    threshold = EXCLUDED.threshold
                """,
                ctx.guild.id,
                module,
                punishment,
                threshold,
            )
        else:
            await self.bot.pool.execute(
                "DELETE FROM antinuke_settings WHERE guild_id = $1 AND module = $2",
                ctx.guild.id,
                module,
            )

        await self._load([ctx.guild.id])

    def _parse_args(self, args: Optional[str]) -> Tuple[Optional[str], Optional[int]]:
        if not args:
            return None, None

        split = args.split()
        punishment = None
        threshold = None

        if "--do" in split:
            index = split.index("--do") + 1
            if index < len(split):
                punishment = split[index].lower()

        if "--threshold" in split:
            index = split.index("--threshold") + 1
            if index < len(split):
                try:
                    threshold = int(split[index])
                except ValueError:
                    threshold = None

        if punishment not in PUNISHMENTS:
            return None, None

        if threshold is not None:
            threshold = max(1, min(threshold, 25))

        return punishment, threshold

    async def _module_command(self, ctx: Context, module: str, enabled: bool, args: Optional[str]):
        name = MODULES[module]

        if not enabled:
            await self._set_module(ctx, module, False)

            return await ctx.approve(f"Disabled **{name}** antinuke module.")

        punishment, parsed_threshold = self._parse_args(args)

        if punishment is None:
            usage = f"{ctx.clean_prefix}antinuke {module} on --do <{'|'.join(PUNISHMENTS)}>"
            if module not in INSTANT:
                usage += " --threshold <amount>"

            return await ctx.warn(f"Invalid syntax! Use `{usage}`")

        threshold = 1 if module in INSTANT else (parsed_threshold or DEFAULT_THRESHOLD)

        await self._set_module(ctx, module, True, punishment, threshold)

        return await ctx.approve(
            f"Updated **{name}** antinuke module. "
            f"Punishment is set to **{punishment}** and threshold is set to **{threshold}**."
        )

    # ----------------------------------------------------------------------- #
    # Commands
    # ----------------------------------------------------------------------- #

    @group(
        name="antinuke",
        aliases=["an"],
        invoke_without_command=True,
        description="Configure antinuke to protect your server.",
    )
    async def antinuke(self, ctx: Context):
        """Antinuke to protect your server."""
        await self._check_admin(ctx)

        return await ctx.send_help(ctx.command)

    @antinuke.command(
        name="settings",
        aliases=["config", "configuration", "stats"],
        description="View the antinuke configuration.",
    )
    async def antinuke_settings(self, ctx: Context):
        state = await self._check_admin(ctx)

        bots = sum(1 for uid in state.whitelist if (u := self.bot.get_user(uid)) and u.bot)
        members = len(state.whitelist) - bots

        active = state.enabled and bool(state.modules)

        embed = Embed(
            color=COLORS.neutral,
            title="Antinuke Settings",
            description=f"Antinuke is **{'enabled' if active else 'disabled'}** in this server.",
        )
        embed.set_author(name=ctx.author.display_name, icon_url=ctx.author.display_avatar.url)

        embed.add_field(
            name="Modules",
            value="\n".join(
                f"**{name}:** {EMOJIS.APPROVE if key in state.modules else EMOJIS.DENY}"
                for key, name in MODULES.items()
            ),
            inline=True,
        )

        details = []
        for key, name in MODULES.items():
            settings = state.modules.get(key)
            if not settings:
                continue

            if key in INSTANT:
                details.append(f"**{name}:** (Do: **{settings['punishment']}**)")
            else:
                details.append(
                    f"**{name}:** (Do: **{settings['punishment']}**, Threshold: **{settings['threshold']}**)"
                )

        embed.add_field(
            name="Details",
            value="\n".join(details) or "No **antinuke modules** enabled.",
            inline=True,
        )

        log = f"<#{state.log_channel}>" if state.log_channel else "Owner DM"

        embed.add_field(
            name="General",
            value=(
                f"**Antinuke Admins:** {len(state.admins)}\n"
                f"**Whitelisted Bots:** {bots}\n"
                f"**Whitelisted Members:** {members}\n"
                f"**Watched Permissions:** {len(state.permissions)}\n"
                f"**Window:** {state.window}s\n"
                f"**Alerts:** {log}"
            ),
            inline=False,
        )

        return await ctx.send(embed=embed)

    @antinuke.command(name="list", description="View all enabled antinuke modules.")
    async def antinuke_list(self, ctx: Context):
        state = await self._check_admin(ctx)

        entries = []
        for key, name in MODULES.items():
            settings = state.modules.get(key)
            if not settings:
                continue

            extra = "" if key in INSTANT else f", threshold: {settings['threshold']}"
            entries.append(f"**{name.lower()}** (do: {settings['punishment']}{extra})")

        if not entries:
            return await ctx.warn("There are no **antinuke modules** enabled.")

        embed = Embed(color=COLORS.neutral, title="Antinuke Modules", description="\n".join(entries))

        return await ctx.send(embed=embed)

    @antinuke.command(name="enable", description="Turn antinuke protection back on.")
    async def antinuke_enable(self, ctx: Context):
        await self._check_admin(ctx)
        await self._set_enabled(ctx, True)

        return await ctx.approve("Antinuke is now **enabled**.")

    @antinuke.command(name="disable", description="Pause all antinuke protection without losing settings.")
    async def antinuke_disable(self, ctx: Context):
        await self._check_admin(ctx)
        await self._set_enabled(ctx, False)

        return await ctx.approve("Antinuke is now **disabled**. Your settings were kept.")

    async def _set_enabled(self, ctx: Context, enabled: bool) -> None:
        await self.bot.pool.execute(
            """
            INSERT INTO antinuke_guild (guild_id, enabled) VALUES ($1, $2)
            ON CONFLICT (guild_id) DO UPDATE SET enabled = EXCLUDED.enabled
            """,
            ctx.guild.id,
            enabled,
        )
        await self._load([ctx.guild.id])

    @antinuke.command(
        name="logs",
        usage="(channel or off)",
        description="Set the channel antinuke alerts are sent to.",
    )
    async def antinuke_logs(self, ctx: Context, channel: Union[TextChannel, Literal["off"]]):
        await self._check_admin(ctx)

        channel_id = None if channel == "off" else channel.id

        await self.bot.pool.execute(
            """
            INSERT INTO antinuke_guild (guild_id, log_channel_id) VALUES ($1, $2)
            ON CONFLICT (guild_id) DO UPDATE SET log_channel_id = EXCLUDED.log_channel_id
            """,
            ctx.guild.id,
            channel_id,
        )
        await self._load([ctx.guild.id])

        if channel_id is None:
            return await ctx.approve("Antinuke alerts will now be sent to the **server owner's DMs**.")

        return await ctx.approve(f"Antinuke alerts will now be sent to {channel.mention}.")

    @antinuke.command(
        name="window",
        usage="(seconds)",
        description="Set how many seconds actions are counted over (5-60).",
    )
    async def antinuke_window(self, ctx: Context, seconds: int):
        await self._check_admin(ctx)

        if not 5 <= seconds <= MAX_WINDOW:
            return await ctx.warn(f"The window must be between **5** and **{MAX_WINDOW}** seconds.")

        await self.bot.pool.execute(
            """
            INSERT INTO antinuke_guild (guild_id, window_seconds) VALUES ($1, $2)
            ON CONFLICT (guild_id) DO UPDATE SET window_seconds = EXCLUDED.window_seconds
            """,
            ctx.guild.id,
            seconds,
        )
        await self._load([ctx.guild.id])

        return await ctx.approve(f"Antinuke will now count actions over **{seconds} seconds**.")

    # ---- module toggles ---------------------------------------------------- #

    @antinuke.command(name="ban", usage=USAGE, description="Prevent mass member bans.")
    async def antinuke_ban(self, ctx: Context, status: Literal["on", "off"], *, args: str = None):
        await self._check_admin(ctx)
        return await self._module_command(ctx, "ban", status == "on", args)

    @antinuke.command(name="kick", usage=USAGE, description="Prevent mass member kicks.")
    async def antinuke_kick(self, ctx: Context, status: Literal["on", "off"], *, args: str = None):
        await self._check_admin(ctx)
        return await self._module_command(ctx, "kick", status == "on", args)

    @antinuke.command(name="role", usage=USAGE, description="Prevent mass role deletion.")
    async def antinuke_role(self, ctx: Context, status: Literal["on", "off"], *, args: str = None):
        await self._check_admin(ctx)
        return await self._module_command(ctx, "role", status == "on", args)

    @antinuke.command(name="rolecreate", usage=USAGE, description="Prevent mass role creation.")
    async def antinuke_rolecreate(self, ctx: Context, status: Literal["on", "off"], *, args: str = None):
        await self._check_admin(ctx)
        return await self._module_command(ctx, "rolecreate", status == "on", args)

    @antinuke.command(name="channel", usage=USAGE, description="Prevent mass channel creation and deletion.")
    async def antinuke_channel(self, ctx: Context, status: Literal["on", "off"], *, args: str = None):
        await self._check_admin(ctx)
        return await self._module_command(ctx, "channel", status == "on", args)

    @antinuke.command(name="emoji", usage=USAGE, description="Prevent mass emoji deletion.")
    async def antinuke_emoji(self, ctx: Context, status: Literal["on", "off"], *, args: str = None):
        await self._check_admin(ctx)
        return await self._module_command(ctx, "emoji", status == "on", args)

    @antinuke.command(name="webhook", usage=USAGE, description="Prevent mass webhook creation.")
    async def antinuke_webhook(self, ctx: Context, status: Literal["on", "off"], *, args: str = None):
        await self._check_admin(ctx)
        return await self._module_command(ctx, "webhook", status == "on", args)

    @antinuke.command(name="invite", usage=USAGE, description="Prevent mass invite deletion.")
    async def antinuke_invite(self, ctx: Context, status: Literal["on", "off"], *, args: str = None):
        await self._check_admin(ctx)
        return await self._module_command(ctx, "invite", status == "on", args)

    @antinuke.command(name="botadd", usage=USAGE_INSTANT, description="Prevent new bot additions.")
    async def antinuke_botadd(self, ctx: Context, status: Literal["on", "off"], *, args: str = None):
        await self._check_admin(ctx)
        return await self._module_command(ctx, "botadd", status == "on", args)

    @antinuke.command(name="prune", usage=USAGE_INSTANT, description="Prevent member prunes.")
    async def antinuke_prune(self, ctx: Context, status: Literal["on", "off"], *, args: str = None):
        await self._check_admin(ctx)
        return await self._module_command(ctx, "prune", status == "on", args)

    @antinuke.command(name="vanity", usage=USAGE_INSTANT, description="Prevent vanity URL changes.")
    async def antinuke_vanity(self, ctx: Context, status: Literal["on", "off"], *, args: str = None):
        await self._check_admin(ctx)
        return await self._module_command(ctx, "vanity", status == "on", args)

    @antinuke.command(name="guild", aliases=["rename"], usage=USAGE_INSTANT, description="Prevent server renames.")
    async def antinuke_guild(self, ctx: Context, status: Literal["on", "off"], *, args: str = None):
        await self._check_admin(ctx)
        return await self._module_command(ctx, "guild", status == "on", args)

    # ---- whitelist --------------------------------------------------------- #

    @antinuke.command(
        name="whitelist",
        aliases=["wl"],
        description="Whitelist a member from triggering antinuke or a bot to join.",
    )
    async def antinuke_whitelist(self, ctx: Context, *, member: Union[Member, User]):
        await self._check_admin(ctx)
        state = await self._state(ctx.guild.id)

        if member.id in state.whitelist:
            return await ctx.warn(f"**{member}** is already whitelisted.")

        await self.bot.pool.execute(
            "INSERT INTO antinuke_whitelist (guild_id, object_id, mode) VALUES ($1, $2, 'user') "
            "ON CONFLICT DO NOTHING",
            ctx.guild.id,
            member.id,
        )
        await self._load([ctx.guild.id])

        suffix = "can join the server" if member.bot else "will not trigger **antinuke**"

        return await ctx.approve(f"**{member}** is now whitelisted and {suffix}.")

    @antinuke.command(
        name="unwhitelist",
        aliases=["unwl"],
        description="Remove a member from the antinuke whitelist.",
    )
    async def antinuke_unwhitelist(self, ctx: Context, *, member: Union[Member, User]):
        await self._check_admin(ctx)
        state = await self._state(ctx.guild.id)

        if member.id not in state.whitelist:
            return await ctx.warn(f"**{member}** is not whitelisted.")

        await self.bot.pool.execute(
            "DELETE FROM antinuke_whitelist WHERE guild_id = $1 AND object_id = $2 AND mode = 'user'",
            ctx.guild.id,
            member.id,
        )
        await self._load([ctx.guild.id])

        return await ctx.approve(f"**{member}** is no longer whitelisted on **antinuke** events.")

    @antinuke.command(name="whitelists", description="View all whitelisted users.")
    async def antinuke_whitelists(self, ctx: Context):
        state = await self._check_admin(ctx)

        if not state.whitelist:
            return await ctx.warn("There are no **whitelisted** users.")

        entries = []
        for index, user_id in enumerate(sorted(state.whitelist), start=1):
            user = self.bot.get_user(user_id)
            name = user.name if user else "Unknown User"
            tag = " (bot)" if user and user.bot else ""
            entries.append(f"`{index}` **{name}**{tag} (`{user_id}`)")

        embed = Embed(color=COLORS.neutral, title="Antinuke Whitelists", description="\n".join(entries))

        return await ctx.paginate([embed])

    # ---- admins (owner only) ---------------------------------------------- #

    @antinuke.command(
        name="admin",
        description="Give a member permissions to edit antinuke settings.",
    )
    async def antinuke_admin(self, ctx: Context, *, member: Union[Member, User]):
        state = await self._check_admin(ctx, owner_only=True)

        if member.bot:
            return await ctx.warn("You cannot make a bot an **antinuke admin**.")

        if member.id in state.admins:
            await self.bot.pool.execute(
                "DELETE FROM antinuke_admins WHERE guild_id = $1 AND user_id = $2",
                ctx.guild.id,
                member.id,
            )
            await self._load([ctx.guild.id])

            return await ctx.approve(f"**{member}** is no longer an **antinuke admin**.")

        await self.bot.pool.execute(
            "INSERT INTO antinuke_admins (guild_id, user_id) VALUES ($1, $2) ON CONFLICT DO NOTHING",
            ctx.guild.id,
            member.id,
        )
        await self._load([ctx.guild.id])

        return await ctx.approve(
            f"**{member}** is now an **antinuke admin** and can edit **antinuke settings**."
        )

    @antinuke.command(name="admins", description="View all antinuke admins.")
    async def antinuke_admins(self, ctx: Context):
        state = await self._check_admin(ctx, owner_only=True)

        if not state.admins:
            return await ctx.warn("There are no **antinuke admins**.")

        entries = []
        for index, user_id in enumerate(sorted(state.admins), start=1):
            user = self.bot.get_user(user_id)
            name = user.name if user else "Unknown User"
            entries.append(f"`{index}` **{name}** (`{user_id}`)")

        embed = Embed(color=COLORS.neutral, title="Antinuke Admins", description="\n".join(entries))

        return await ctx.paginate([embed])

    # ---- watched permissions ---------------------------------------------- #

    @antinuke.command(
        name="permissions",
        aliases=["perms"],
        usage="(grant or remove) (permission) --do <punishment>",
        description="Watch for dangerous permissions being granted or removed on roles.",
    )
    async def antinuke_permissions(
        self,
        ctx: Context,
        option: Literal["grant", "remove"],
        permission: str,
        *,
        args: str = None,
    ):
        state = await self._check_admin(ctx)

        permission = permission.lower()
        if permission not in DANGEROUS_PERMISSIONS:
            return await ctx.warn(
                "You passed an **invalid permission name**. "
                f"Valid permissions are: `{'`, `'.join(DANGEROUS_PERMISSIONS)}`"
            )

        label = "granting" if option == "grant" else "removal"
        watched = (option, permission) in state.permissions

        if watched and not args:
            await self.bot.pool.execute(
                "DELETE FROM antinuke_permissions WHERE guild_id = $1 AND type = $2 AND permission = $3",
                ctx.guild.id,
                option,
                permission,
            )
            await self._load([ctx.guild.id])

            return await ctx.approve(f"No longer monitoring **{label} of** permission `{permission}`.")

        punishment = "stripstaff"
        if args:
            parsed, _ = self._parse_args(args)
            if parsed is None:
                return await ctx.warn(
                    f"Invalid punishment! Use `--do <{'|'.join(PUNISHMENTS)}>`"
                )
            punishment = parsed

        await self.bot.pool.execute(
            """
            INSERT INTO antinuke_permissions (guild_id, type, permission, punishment)
            VALUES ($1, $2, $3, $4)
            ON CONFLICT (guild_id, type, permission) DO UPDATE SET punishment = EXCLUDED.punishment
            """,
            ctx.guild.id,
            option,
            permission,
            punishment,
        )
        await self._load([ctx.guild.id])

        return await ctx.approve(
            f"Now monitoring **{label} of** permission `{permission}` (punishment: **{punishment}**)."
        )
