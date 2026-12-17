"""PingOnJoin: ghostping members or roles when they join your server.

A "ghost ping" is a message that pings a target and is removed (or blanked) so
fast that the receiver only sees the notification, not the message itself. When
a configured target joins, the bot posts a ping in the configured channel and
then applies the chosen delivery method (delete, edit, or timeout) after the
configured delay.

This is a command mixin merged into the Server cog (Server(PingOnJoinMixin,
CogMeta)). The owning cog supplies self.bot and calls pingonjoin_load /
pingonjoin_unload from its own cog_load / cog_unload.
"""

from __future__ import annotations

import asyncio
import re
import time
from typing import Any, Dict, List, Optional, Tuple

import discord
from discord import AllowedMentions, Embed, Member, Message, Role, TextChannel
from discord.ext import commands
from loguru import logger

from base.config import COLORS, EMOJIS
from base.context import Context
from base.managers.EmbedBuilder import EmbedBuilder
from base.managers.predicates import has_permissions
from cogs.engagement.utils import parse_duration

DELIVERY_METHODS = ("delete", "edit", "timeout")

DEFAULT_MESSAGE = "{mention}"
DEFAULT_DELAY_MS = 1000
MIN_DELAY_MS = 500
MAX_DELAY_MS = 60_000
DEFAULT_COOLDOWN_MS = 10_000

DEBOUNCE_WINDOW = 15.0  # Discord can fire on_member_join twice, in seconds.
RATE_CAP = 30  # Hard cap of ghostpings per guild per minute.
BLANK = "\u200b"  # Zero width space, used to blank an edited message.

# Whitelisted config columns. Values are never interpolated into SQL; only these
# identifiers are allowed to reach the column position of an UPDATE.
_CONFIG_COLUMNS = {
    "enabled": bool,
    "channel_id": int,
    "method": str,
    "delay_ms": int,
    "cooldown_ms": int,
    "message": str,
    "log_channel_id": int,
    "stats": int,
}

# The three target tables share one shape, so the repo takes a table name that
# is validated against this set before it reaches any query.
_TARGET_TABLES = ("pingonjoin_targets", "pingonjoin_blacklist", "pingonjoin_bypass")

SCHEMA = """
CREATE TABLE IF NOT EXISTS pingonjoin_config (
    guild_id       BIGINT PRIMARY KEY,
    enabled        BOOLEAN NOT NULL DEFAULT FALSE,
    channel_id     BIGINT,
    method         TEXT    NOT NULL DEFAULT 'delete',
    delay_ms       INTEGER NOT NULL DEFAULT 1000,
    cooldown_ms    INTEGER NOT NULL DEFAULT 10000,
    message        TEXT,
    log_channel_id BIGINT,
    stats          BIGINT  NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS pingonjoin_targets (
    guild_id    BIGINT NOT NULL,
    target_type TEXT   NOT NULL,
    target_id   BIGINT NOT NULL,
    PRIMARY KEY (guild_id, target_type, target_id)
);

CREATE TABLE IF NOT EXISTS pingonjoin_blacklist (
    guild_id    BIGINT NOT NULL,
    target_type TEXT   NOT NULL,
    target_id   BIGINT NOT NULL,
    PRIMARY KEY (guild_id, target_type, target_id)
);

CREATE TABLE IF NOT EXISTS pingonjoin_bypass (
    guild_id BIGINT NOT NULL,
    role_id  BIGINT NOT NULL,
    PRIMARY KEY (guild_id, role_id)
);
"""


def _in_guild() -> Any:
    # The cog-wide cog_check used to do this. As a mixin merged into Server it
    # must be scoped to these commands only, so it ships as a local check.
    async def predicate(ctx: Context) -> bool:
        if ctx.guild is None:
            await ctx.warn("This command can only be used in a **server**.")
            return False
        return True

    return commands.check(predicate)


class PingOnJoinRepo:
    """Async database layer for pingonjoin.

    Every read and write goes through this class so the SQL is written once and
    the rest of the mixin deals in typed values. Column and table names are
    validated against whitelists before they reach a query; only the values are
    bound as parameters.
    """

    def __init__(self, pool) -> None:
        self.pool = pool

    async def get_config(self, guild_id: int) -> Optional[Dict[str, Any]]:
        row = await self.pool.fetchrow(
            "SELECT * FROM pingonjoin_config WHERE guild_id = $1", guild_id
        )
        return dict(row) if row else None

    async def set_config(self, guild_id: int, column: str, value: Any) -> None:
        if column not in _CONFIG_COLUMNS:
            raise ValueError(f"Unknown config column: {column}")
        await self.pool.execute(
            f"""INSERT INTO pingonjoin_config (guild_id, {column})
                VALUES ($1, $2)
                ON CONFLICT (guild_id) DO UPDATE SET {column} = EXCLUDED.{column}""",
            guild_id,
            value,
        )

    async def toggle_enabled(self, guild_id: int, enabled: bool) -> None:
        await self.set_config(guild_id, "enabled", enabled)

    async def delete_config(self, guild_id: int) -> None:
        await self.pool.execute("DELETE FROM pingonjoin_config WHERE guild_id = $1", guild_id)

    async def increment_stats(self, guild_id: int) -> None:
        await self.pool.execute(
            """INSERT INTO pingonjoin_config (guild_id, stats)
               VALUES ($1, 1)
               ON CONFLICT (guild_id) DO UPDATE SET stats = pingonjoin_config.stats + 1""",
            guild_id,
        )

    async def add_target(
        self, guild_id: int, table: str, target_type: str, target_id: int
    ) -> None:
        self._check_table(table)
        await self.pool.execute(
            f"INSERT INTO {table} (guild_id, target_type, target_id) "
            "VALUES ($1, $2, $3) ON CONFLICT DO NOTHING",
            guild_id,
            target_type,
            target_id,
        )

    async def remove_target(
        self, guild_id: int, table: str, target_type: str, target_id: int
    ) -> bool:
        self._check_table(table)
        result = await self.pool.execute(
            f"DELETE FROM {table} WHERE guild_id = $1 AND target_type = $2 AND target_id = $3",
            guild_id,
            target_type,
            target_id,
        )
        return result.endswith("1")

    async def list_targets(self, guild_id: int, table: str) -> List[Tuple[str, int]]:
        self._check_table(table)
        if table == "pingonjoin_bypass":
            rows = await self.pool.fetch(
                "SELECT role_id FROM pingonjoin_bypass WHERE guild_id = $1", guild_id
            )
            return [("role", row["role_id"]) for row in rows]
        rows = await self.pool.fetch(
            f"SELECT target_type, target_id FROM {table} WHERE guild_id = $1", guild_id
        )
        return [(row["target_type"], row["target_id"]) for row in rows]

    async def clear_guild(self, guild_id: int) -> None:
        for table in ("pingonjoin_targets", "pingonjoin_blacklist", "pingonjoin_bypass"):
            await self.pool.execute(f"DELETE FROM {table} WHERE guild_id = $1", guild_id)

    @staticmethod
    def _check_table(table: str) -> None:
        if table not in _TARGET_TABLES:
            raise ValueError(f"Unknown target table: {table}")


class PingOnJoinMixin:
    """Ghostping commands and join handler, mixed into the Server cog."""

    async def pingonjoin_load(self) -> None:
        self.pingonjoin_repo = PingOnJoinRepo(self.bot.pool)
        self._pj_debounce: Dict[Tuple[int, int], float] = {}  # (guild, member) -> ts
        self._pj_cooldown: Dict[int, float] = {}  # guild_id -> last ghost ts
        self._pj_rate: Dict[int, List[float]] = {}  # guild_id -> recent ghost ts
        self._pj_notified: set[int] = set()  # guilds already DMed about a disable
        self._pj_tasks: set[asyncio.Task] = set()  # scheduled delete/edit tasks
        await self.bot.pool.execute(SCHEMA)

    async def pingonjoin_unload(self) -> None:
        for task in list(self._pj_tasks):
            task.cancel()
        self._pj_tasks.clear()

    # ------------------------------------------------------------ listeners #

    @commands.Cog.listener("on_member_join")
    async def pingonjoin_join(self, member: Member) -> None:
        try:
            guild = member.guild
            config = await self.pingonjoin_repo.get_config(guild.id)
            if not config or not config["enabled"]:
                return

            key = (guild.id, member.id)
            now = time.time()
            # Discord can emit on_member_join twice within a second.
            if key in self._pj_debounce and now - self._pj_debounce[key] < DEBOUNCE_WINDOW:
                return
            self._pj_debounce[key] = now
            self._pj_prune_debounce(now)

            if await self._pj_is_bypassed(member):
                return
            if await self._pj_is_blacklisted(member):
                return

            mentions = await self._pj_resolve_targets(member)
            if not mentions:
                return

            if not self._pj_check_cooldown(guild.id, config.get("cooldown_ms") or DEFAULT_COOLDOWN_MS, now):
                return
            if not self._pj_check_rate_cap(guild.id, now):
                return

            channel = self._pj_resolve_channel(guild, config)
            if channel is None:
                await self._pj_report_unavailable(
                    guild, "no channel that I can send messages in"
                )
                return
            method = config.get("method", "delete")
            missing = self._pj_missing_permissions(channel, method)
            if missing:
                await self._pj_report_unavailable(
                    guild, f"missing {', '.join(missing)} in {channel.mention}"
                )
                return

            content, embed = await self._pj_render_message(
                config.get("message") or DEFAULT_MESSAGE, member, mentions
            )
            delay = max(MIN_DELAY_MS, min(config.get("delay_ms") or DEFAULT_DELAY_MS, MAX_DELAY_MS)) / 1000

            try:
                message = await channel.send(
                    content=content or None,
                    embed=embed,
                    allowed_mentions=AllowedMentions(
                        everyone=False, roles=True, users=True, replied_user=False
                    ),
                )
            except discord.Forbidden:
                await self._pj_report_unavailable(
                    guild, f"missing Send Messages in {channel.mention}"
                )
                return
            except discord.HTTPException as exc:
                logger.debug(f"PingOnJoin send failed in {guild.id}: {exc}")
                return

            await self.pingonjoin_repo.increment_stats(guild.id)
            await self._pj_log_event(guild, config, member, mentions, message, method)

            self._pj_tasks.add(
                asyncio.create_task(self._pj_deliver(message, channel, method, delay))
            )
        except discord.HTTPException as exc:
            logger.warning(f"PingOnJoin skipped a join over an API error: {exc}")

    # ------------------------------------------------------------- commands #

    @commands.group(
        name="pingonjoin",
        aliases=["poj", "ghostping", "gp"],
        invoke_without_command=True,
        description="Ghostping members or roles when they join your server",
    )
    @has_permissions(manage_guild=True)
    @_in_guild()
    async def pingonjoin(self, ctx: Context, setting: Optional[str] = None):
        if setting is None:
            return await self.config_view.callback(self, ctx)

        value = setting.lower()
        if value not in ("on", "off"):
            return await ctx.warn("Use `on` or `off`.")
        enabled = value == "on"

        await self.pingonjoin_repo.toggle_enabled(ctx.guild.id, enabled)
        await ctx.approve(f"Ghostping on join is now **{'enabled' if enabled else 'disabled'}**.")

    @pingonjoin.command(name="config", aliases=["settings", "view"], description="View the current pingonjoin configuration")
    @has_permissions(manage_guild=True)
    @_in_guild()
    async def config_view(self, ctx: Context):
        config = await self.pingonjoin_repo.get_config(ctx.guild.id)
        if not config:
            return await ctx.warn("Pingonjoin has not been configured for this server.")

        targets = await self.pingonjoin_repo.list_targets(ctx.guild.id, "pingonjoin_targets")
        channel = ctx.guild.get_channel(config["channel_id"]) if config["channel_id"] else None
        embed = Embed(title="PingOnJoin configuration", color=COLORS.neutral)
        embed.add_field(name="Status", value="Enabled" if config["enabled"] else "Disabled", inline=True)
        embed.add_field(name="Channel", value=channel.mention if channel else "Not set", inline=True)
        embed.add_field(name="Method", value=config["method"], inline=True)
        embed.add_field(name="Delay", value=f"{config['delay_ms']}ms", inline=True)
        embed.add_field(name="Cooldown", value=f"{config['cooldown_ms']}ms", inline=True)
        embed.add_field(name="Targets", value=str(len(targets)), inline=True)
        await ctx.send(embed=embed)

    @pingonjoin.command(name="channel", aliases=["set"], description="Set the channel where ghostpings are sent")
    @has_permissions(manage_guild=True)
    @_in_guild()
    async def pingonjoin_channel(self, ctx: Context, channel: TextChannel):
        config = await self.pingonjoin_repo.get_config(ctx.guild.id)
        missing = self._pj_missing_permissions(channel, (config or {}).get("method", "delete"))
        if missing:
            return await ctx.warn(f"I need **{', '.join(missing)}** in {channel.mention}.")
        await self.pingonjoin_repo.set_config(ctx.guild.id, "channel_id", channel.id)
        await ctx.approve(f"Ghostping channel set to {channel.mention}.")

    @pingonjoin.command(name="reset", aliases=["clear"], description="Reset all pingonjoin settings for the guild")
    @has_permissions(administrator=True)
    @_in_guild()
    async def pingonjoin_reset(self, ctx: Context):
        await self.pingonjoin_repo.delete_config(ctx.guild.id)
        await self.pingonjoin_repo.clear_guild(ctx.guild.id)
        self._pj_cooldown.pop(ctx.guild.id, None)
        self._pj_rate.pop(ctx.guild.id, None)
        await ctx.approve("Pingonjoin settings have been **reset**.")

    @pingonjoin.command(name="add", aliases=["create", "target"], description="Add a member/role (or all new joins) as a ghostping target")
    @has_permissions(manage_guild=True)
    @_in_guild()
    async def pingonjoin_add(self, ctx: Context, *, target: str):
        target_type, target_id, mention = self._pj_parse_target(ctx, target)
        await self.pingonjoin_repo.add_target(ctx.guild.id, "pingonjoin_targets", target_type, target_id)
        label = "all new members" if target_type == "all" else mention
        await ctx.approve(f"{label} is now a **ghostping target**.")

    @pingonjoin.command(name="remove", aliases=["delete", "del"], description="Remove a ghostping target")
    @has_permissions(manage_guild=True)
    @_in_guild()
    async def pingonjoin_remove(self, ctx: Context, *, target: str):
        target_type, target_id, mention = self._pj_parse_target(ctx, target)
        removed = await self.pingonjoin_repo.remove_target(ctx.guild.id, "pingonjoin_targets", target_type, target_id)
        if not removed:
            return await ctx.warn("That **target** was not configured.")
        label = "all new members" if target_type == "all" else mention
        await ctx.approve(f"{label} is no longer a **ghostping target**.")

    @pingonjoin.command(name="list", aliases=["all"], description="List all configured ghostping targets")
    @has_permissions(manage_guild=True)
    @_in_guild()
    async def pingonjoin_list(self, ctx: Context):
        targets = await self.pingonjoin_repo.list_targets(ctx.guild.id, "pingonjoin_targets")
        if not targets:
            return await ctx.warn("No **ghostping targets** are configured.")
        lines = [self._pj_describe_target(ctx, tt, tid) for tt, tid in targets]
        embed = Embed(
            title=f"Ghostping targets ({len(lines)})",
            description="\n".join(lines),
            color=COLORS.neutral,
        )
        await ctx.send(embed=embed)

    @pingonjoin.group(
        name="blacklist",
        aliases=["bl", "ignore"],
        invoke_without_command=True,
        description="Exclude a member or role from being pinged",
    )
    @has_permissions(manage_guild=True)
    @_in_guild()
    async def pingonjoin_blacklist(self, ctx: Context, *, target: Optional[str] = None):
        if target is None:
            return await ctx.send_help(ctx.command)

        target_type, target_id, mention = self._pj_parse_target(ctx, target, allow_all=False)
        await self.pingonjoin_repo.add_target(ctx.guild.id, "pingonjoin_blacklist", target_type, target_id)
        await ctx.approve(f"{mention} is now **blacklisted** from ghostpings.")

    @pingonjoin_blacklist.command(name="list", aliases=["view", "check"], description="View blacklisted members/roles")
    @has_permissions(manage_guild=True)
    @_in_guild()
    async def pingonjoin_blacklist_list(self, ctx: Context):
        rows = await self.pingonjoin_repo.list_targets(ctx.guild.id, "pingonjoin_blacklist")
        if not rows:
            return await ctx.warn("The **blacklist** is empty.")
        lines = [self._pj_describe_target(ctx, tt, tid) for tt, tid in rows]
        embed = Embed(
            title=f"Blacklist ({len(lines)})",
            description="\n".join(lines),
            color=COLORS.neutral,
        )
        await ctx.send(embed=embed)

    @pingonjoin.group(
        name="message",
        aliases=["msg"],
        invoke_without_command=True,
        description="Set the custom ghostping message (variables: {user}, {member}, {guild}, {mention})",
    )
    @has_permissions(manage_guild=True)
    @_in_guild()
    async def pingonjoin_message(self, ctx: Context, *, text: Optional[str] = None):
        if text is None:
            return await ctx.send_help(ctx.command)

        await self.pingonjoin_repo.set_config(ctx.guild.id, "message", text)
        await ctx.approve("Ghostping **message** updated.")

    @pingonjoin_message.command(name="view", aliases=["check"], description="View the current ghostping message")
    @has_permissions(manage_guild=True)
    @_in_guild()
    async def pingonjoin_message_view(self, ctx: Context):
        config = await self.pingonjoin_repo.get_config(ctx.guild.id)
        current = (config or {}).get("message") or DEFAULT_MESSAGE
        await ctx.embed(title="Ghostping message", description=f"```\n{current}\n```", color=COLORS.neutral)

    @pingonjoin.command(name="delay", aliases=["time"], description="Set how long the ping message stays before deletion")
    @has_permissions(manage_guild=True)
    @_in_guild()
    async def pingonjoin_delay(self, ctx: Context, duration: str):
        seconds = parse_duration(duration)
        if seconds is None:
            return await ctx.warn("Provide a duration such as `1s`, `500ms`, `1m`.")
        ms = int(seconds * 1000)
        if not MIN_DELAY_MS <= ms <= MAX_DELAY_MS:
            return await ctx.warn(f"The **delay** must be between `{MIN_DELAY_MS}ms` and `{MAX_DELAY_MS // 1000}s`.")
        await self.pingonjoin_repo.set_config(ctx.guild.id, "delay_ms", ms)
        await ctx.approve(f"Ghostping delay set to **{ms}ms**.")

    @pingonjoin.command(name="method", aliases=["mode"], description="Choose the delivery method: delete, edit or timeout")
    @has_permissions(manage_guild=True)
    @_in_guild()
    async def pingonjoin_method(self, ctx: Context, method: str):
        value = method.lower()
        if value not in DELIVERY_METHODS:
            return await ctx.warn(f"Method must be one of: `{', '.join(DELIVERY_METHODS)}`.")
        await self.pingonjoin_repo.set_config(ctx.guild.id, "method", value)
        await ctx.approve(f"Ghostping delivery method set to **{value}**.")

    @pingonjoin.command(name="cooldown", aliases=["cd"], description="Minimum time between ghostpings to avoid spam")
    @has_permissions(manage_guild=True)
    @_in_guild()
    async def pingonjoin_cooldown(self, ctx: Context, duration: str):
        seconds = parse_duration(duration)
        if seconds is None or seconds < 0:
            return await ctx.warn("Provide a duration such as `10s`, `1m`.")
        ms = int(seconds * 1000)
        await self.pingonjoin_repo.set_config(ctx.guild.id, "cooldown_ms", ms)
        await ctx.approve(f"Ghostping cooldown set to **{ms}ms**.")

    @pingonjoin.command(name="log", aliases=["logs"], description="Set a private log channel for ghostping events")
    @has_permissions(manage_guild=True)
    @_in_guild()
    async def pingonjoin_log(self, ctx: Context, channel: TextChannel):
        await self.pingonjoin_repo.set_config(ctx.guild.id, "log_channel_id", channel.id)
        await ctx.approve(f"Ghostping events will be logged to {channel.mention}.")

    @pingonjoin.command(name="test", aliases=["simulate", "try"], description="Simulate a join ghostping for a member")
    @has_permissions(manage_guild=True)
    @_in_guild()
    async def pingonjoin_test(self, ctx: Context, member: Member):
        await self.pingonjoin_join(member)
        await ctx.approve(f"Simulated a **ghostping** for {member.mention}.")

    @pingonjoin.command(name="stats", aliases=["statistics"], description="View ghostping counts for this guild")
    @has_permissions(manage_guild=True)
    @_in_guild()
    async def pingonjoin_stats(self, ctx: Context):
        config = await self.pingonjoin_repo.get_config(ctx.guild.id)
        stats = (config or {}).get("stats", 0)
        await ctx.approve(f"This server has triggered **{stats}** ghostpings.")

    @pingonjoin.command(name="bypass", aliases=["whitelist", "wl"], description="Roles that bypass ghostping triggering")
    @has_permissions(administrator=True)
    @_in_guild()
    async def pingonjoin_bypass(self, ctx: Context, role: Role):
        await self.pingonjoin_repo.add_target(ctx.guild.id, "pingonjoin_bypass", "role", role.id)
        await ctx.approve(f"{role.mention} now **bypasses** ghostpings.")

    # -------------------------------------------------------------- helpers #

    def _pj_parse_target(self, ctx: Context, raw: str, allow_all: bool = True) -> Tuple[str, int, str]:
        value = raw.strip()
        if allow_all and value.lower() == "all":
            return "all", 0, "all new members"

        mention = re.fullmatch(r"<@!?(\d+)>", value)
        role_mention = re.fullmatch(r"<@&(\d+)>", value)
        bare = value if value.isdigit() else None

        if mention:
            member = ctx.guild.get_member(int(mention.group(1)))
            return "member", member.id if member else int(mention.group(1)), (member.mention if member else f"<@{mention.group(1)}>")
        if role_mention:
            role = ctx.guild.get_role(int(role_mention.group(1)))
            if not role:
                raise commands.BadArgument("That role is not in this server.")
            return "role", role.id, role.mention
        if bare:
            member = ctx.guild.get_member(int(bare))
            if member:
                return "member", member.id, member.mention
            role = ctx.guild.get_role(int(bare))
            if role:
                return "role", role.id, role.mention
            raise commands.BadArgument("Could not find that member or role.")

        raise commands.BadArgument("Mention a member, mention a role, or type `all`.")

    def _pj_describe_target(self, ctx: Context, target_type: str, target_id: int) -> str:
        if target_type == "all":
            return "- **all** (every new member)"
        if target_type == "member":
            member = ctx.guild.get_member(target_id)
            return f"- {member.mention if member else f'<@{target_id}>'} (member)"
        role = ctx.guild.get_role(target_id)
        return f"- {role.mention if role else f'<@&{target_id}>'} (role)"

    async def _pj_is_bypassed(self, member: Member) -> bool:
        if member.bot:
            # Bots are skipped by default (spec default is skip bots).
            return True
        bypass = await self.pingonjoin_repo.list_targets(member.guild.id, "pingonjoin_bypass")
        bypass_ids = {tid for _, tid in bypass}
        return any(role.id in bypass_ids for role in member.roles)

    async def _pj_is_blacklisted(self, member: Member) -> bool:
        rows = await self.pingonjoin_repo.list_targets(member.guild.id, "pingonjoin_blacklist")
        member_ids = {tid for tt, tid in rows if tt == "member"}
        role_ids = {tid for tt, tid in rows if tt == "role"}
        if member.id in member_ids:
            return True
        return any(role.id in role_ids for role in member.roles)

    async def _pj_resolve_targets(self, member: Member) -> Optional[str]:
        rows = await self.pingonjoin_repo.list_targets(member.guild.id, "pingonjoin_targets")
        guild = member.guild
        mentions: List[str] = []

        for target_type, target_id in rows:
            if target_type == "all":
                mentions.append(member.mention)
            elif target_type == "member":
                target = guild.get_member(target_id)
                if target:
                    mentions.append(target.mention)
            elif target_type == "role":
                role = guild.get_role(target_id)
                # Never ping @everyone or a managed (bot/integration) role.
                if role and not role.is_default() and not role.managed:
                    mentions.append(role.mention)

        # De-duplicate while preserving order.
        seen: set[str] = set()
        unique = [m for m in mentions if not (m in seen or seen.add(m))]
        return " ".join(unique) if unique else None

    async def _pj_render_message(self, template: str, member: Member, mention: str) -> Tuple[Optional[str], Optional[Embed]]:
        rendered = (
            template.replace("{user}", str(member.name))
            .replace("{member}", member.mention)
            .replace("{guild}", str(member.guild.name))
            .replace("{mention}", mention)
        )

        if "$v" in rendered:
            content, embed, _ = await EmbedBuilder.to_object(rendered)
            return content, embed

        return rendered, None

    def _pj_resolve_channel(self, guild, config) -> Optional[TextChannel]:
        if config.get("channel_id"):
            channel = guild.get_channel(config["channel_id"])
            if isinstance(channel, TextChannel):
                return channel
        if isinstance(guild.system_channel, TextChannel):
            return guild.system_channel
        return next(
            (
                ch
                for ch in guild.text_channels
                if ch.permissions_for(guild.me).send_messages
            ),
            None,
        )

    def _pj_missing_permissions(self, channel: TextChannel, method: Optional[str] = None) -> List[str]:
        perms = channel.permissions_for(channel.guild.me)
        missing: List[str] = []
        if not perms.send_messages:
            missing.append("Send Messages")
        if not perms.embed_links:
            missing.append("Embed Links")
        if method in ("delete", "timeout") and not perms.manage_messages:
            missing.append("Manage Messages")
        return missing

    def _pj_check_cooldown(self, guild_id: int, cooldown_ms: int, now: float) -> bool:
        last = self._pj_cooldown.get(guild_id)
        if last is not None and (now - last) * 1000 < cooldown_ms:
            return False
        self._pj_cooldown[guild_id] = now
        return True

    def _pj_check_rate_cap(self, guild_id: int, now: float) -> bool:
        window = [ts for ts in self._pj_rate.get(guild_id, []) if now - ts < 60]
        if len(window) >= RATE_CAP:
            self._pj_rate[guild_id] = window
            return False
        window.append(now)
        self._pj_rate[guild_id] = window
        return True

    def _pj_prune_debounce(self, now: float) -> None:
        for key in [k for k, ts in self._pj_debounce.items() if now - ts > DEBOUNCE_WINDOW]:
            self._pj_debounce.pop(key, None)

    async def _pj_deliver(self, message: Message, channel: TextChannel, method: str, delay: float) -> None:
        try:
            await asyncio.sleep(delay)
            if method == "edit":
                await message.edit(content=BLANK, embed=None)
            else:
                # delete and timeout both remove the single message.
                await message.delete()
        except (discord.NotFound, discord.Forbidden):
            pass
        except discord.HTTPException as exc:
            logger.debug(f"PingOnJoin delivery failed: {exc}")

    async def _pj_log_event(self, guild, config, member, mentions, message, method) -> None:
        if not config.get("log_channel_id"):
            return
        channel = guild.get_channel(config["log_channel_id"])
        if not isinstance(channel, TextChannel):
            return
        embed = Embed(color=COLORS.neutral, description=f"{EMOJIS.VOICEMASTER.GHOST} Ghostping")
        embed.add_field(name="Joiner", value=str(member), inline=True)
        embed.add_field(name="Method", value=method, inline=True)
        embed.add_field(name="Message ID", value=str(message.id), inline=True)
        embed.add_field(name="Targets", value=mentions[:1024], inline=False)
        try:
            await channel.send(embed=embed)
        except discord.HTTPException:
            pass

    async def _pj_report_unavailable(self, guild, reason: str) -> None:
        # A delivery failure is persistent (deleted channel, lost permission),
        # so turn the system off and tell the owner once, not on every join.
        await self.pingonjoin_repo.toggle_enabled(guild.id, False)
        logger.debug(f"PingOnJoin disabled for {guild.id}: {reason}")
        if guild.id in self._pj_notified or not guild.owner:
            return
        self._pj_notified.add(guild.id)
        try:
            await guild.owner.send(
                f"Ghostping on join was **disabled** in **{guild.name}**: {reason}. "
                "Re-enable it with `,pingonjoin on` once that is fixed."
            )
        except discord.HTTPException:
            pass
