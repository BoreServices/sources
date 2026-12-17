from __future__ import annotations

import asyncio
from datetime import datetime, timezone, timedelta
from typing import Optional

import discord
from discord.ext import commands
from discord.ext.commands import BucketType, cooldown
from loguru import logger

from base.config import COLORS
from base.context import Context
from base.managers.predicates import has_permissions
from base.managers.types import CogMeta

_COUNTERS_SCHEMA = """
CREATE TABLE IF NOT EXISTS counters (
    id              BIGSERIAL PRIMARY KEY,
    guild_id        BIGINT      NOT NULL,
    channel_id      BIGINT      NOT NULL,
    option          TEXT        NOT NULL,
    template        TEXT        NOT NULL DEFAULT '{count}',
    last_renamed_at TIMESTAMPTZ,
    enabled         BOOLEAN     NOT NULL DEFAULT TRUE,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (guild_id, channel_id)
);
CREATE INDEX IF NOT EXISTS counters_guild ON counters(guild_id);
"""

_OPTIONS = (
    "members", "humans", "bots", "boosts", "roles", "channels",
    "text_channels", "voice_channels", "stage_channels", "threads",
    "emojis", "stickers",
)

_RATE_WINDOW = timedelta(minutes=10)


class Counters(CogMeta):
    """Live server-stat counters in channel names."""

    __cog_name__ = "Counters"

    def __init__(self, bot) -> None:
        """Initialise caches for debounce, locks and rate-limit pending names."""
        super().__init__(bot)
        self._enabled_guilds: set[int] = set()
        self._pending_guilds: set[int] = set()
        self._pending: dict[int, str] = {}
        self._locks: dict[int, asyncio.Lock] = {}

    # ------------------------------------------------------------------ lifecycle #

    async def cog_load(self) -> None:
        """Create the schema, register scheduler handlers and populate the enabled-guild cache."""
        await self.bot.pool.execute(_COUNTERS_SCHEMA)
        self.bot.scheduler._handlers["counters_tick"] = self._handle_counters_tick
        self.bot.scheduler._handlers["counters_retry"] = self._handle_counters_retry
        rows = await self.bot.pool.fetch(
            "SELECT DISTINCT guild_id FROM counters WHERE enabled = TRUE"
        )
        self._enabled_guilds = {row["guild_id"] for row in rows}
        existing = await self.bot.pool.fetchval(
            "SELECT 1 FROM tasks WHERE kind = 'counters_retry' AND failed = FALSE LIMIT 1"
        )
        if not existing:
            await self._arm_retry()
        await super().cog_load()

    async def cog_unload(self) -> None:
        """Drop scheduler handlers and clear caches."""
        await super().cog_unload()
        self.bot.scheduler._handlers.pop("counters_tick", None)
        self.bot.scheduler._handlers.pop("counters_retry", None)
        self._pending_guilds.clear()
        self._pending.clear()
        self._locks.clear()

    # ------------------------------------------------------------------- helpers #

    def _get_lock(self, guild_id: int) -> asyncio.Lock:
        """Return (creating if needed) the per-guild refresh lock."""
        lock = self._locks.get(guild_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[guild_id] = lock
        return lock

    async def _sync_enabled_guild(self, guild_id: int) -> None:
        """Refresh the enabled-guild cache entry after add/set/remove."""
        count = await self.bot.pool.fetchval(
            "SELECT COUNT(*) FROM counters WHERE guild_id = $1 AND enabled = TRUE", guild_id
        )
        if count:
            self._enabled_guilds.add(guild_id)
        else:
            self._enabled_guilds.discard(guild_id)

    def _valid_option(self, option: str) -> bool:
        """Check whether a counter option name is supported."""
        return option.strip().lower() in _OPTIONS

    def _valid_template(self, template: str) -> bool:
        """Check a template holds a count placeholder and fits the name limit."""
        template = (template or "").strip()
        if len(template) > 100:
            return False
        if "{count" not in template and "{count_n" not in template:
            return False
        try:
            template.format(count=0, count_n="0")
        except (KeyError, ValueError, IndexError):
            return False
        return True

    async def _schedule_refresh(self, guild_id: int) -> None:
        """Debounce: schedule a counters_tick for the guild 5s out, skipping duplicates."""
        if guild_id in self._pending_guilds:
            return
        self._pending_guilds.add(guild_id)
        try:
            await self.bot.scheduler.schedule(
                "counters_tick",
                datetime.now(timezone.utc) + timedelta(seconds=5),
                {"guild_id": guild_id},
                guild_id=guild_id,
            )
        except Exception:
            self._pending_guilds.discard(guild_id)
            logger.exception("counters: could not schedule tick for guild {}", guild_id)

    async def _arm_retry(self) -> None:
        """Arm the counters_retry job for 60 seconds from now."""
        await self.bot.scheduler.schedule(
            "counters_retry",
            datetime.now(timezone.utc) + timedelta(seconds=60),
            {},
            guild_id=None,
        )

    # ----------------------------------------------------------------- scheduler #

    async def _handle_counters_tick(self, bot, payload: dict) -> None:
        """Pop the guild from the debounce set and refresh it."""
        guild_id = payload.get("guild_id")
        if guild_id is None:
            return
        self._pending_guilds.discard(guild_id)
        try:
            async with self._get_lock(guild_id):
                await self._refresh_guild(guild_id)
        except Exception:
            logger.exception("counters: tick failed for guild {}", guild_id)

    async def _handle_counters_retry(self, bot, payload: dict) -> None:
        """Retry rate-limited renames past their 10-minute window, then re-arm."""
        try:
            for channel_id, new_name in list(self._pending.items()):
                try:
                    await self._retry_pending(channel_id, new_name)
                except Exception:
                    logger.exception("counters: retry failed for channel {}", channel_id)
        finally:
            try:
                await self._arm_retry()
            except Exception:
                logger.exception("counters: could not re-arm retry")

    async def _retry_pending(self, channel_id: int, new_name: str) -> None:
        """Attempt one pending rename if it is outside the rate window."""
        row = await self.bot.pool.fetchrow(
            "SELECT * FROM counters WHERE channel_id = $1", channel_id
        )
        if not row or not row["enabled"]:
            self._pending.pop(channel_id, None)
            return
        last = row["last_renamed_at"]
        if last is not None and datetime.now(timezone.utc) - last < _RATE_WINDOW:
            return  # still inside the window, keep pending
        guild = self.bot.get_guild(row["guild_id"])
        channel = guild.get_channel(channel_id) if guild else None
        if channel is None:
            self._pending.pop(channel_id, None)
            return
        try:
            await channel.edit(name=new_name[:100], reason="Counter refresh")
        except discord.Forbidden as exc:
            logger.warning("counters: forbidden renaming channel {}: {}", channel_id, exc)
            await self.bot.pool.execute(
                "UPDATE counters SET enabled = FALSE WHERE channel_id = $1", channel_id
            )
            self._pending.pop(channel_id, None)
            return
        except discord.HTTPException as exc:
            logger.warning("counters: HTTP error renaming channel {}: {}", channel_id, exc)
            if getattr(exc, "status", None) != 429:
                self._pending.pop(channel_id, None)
            return
        await self.bot.pool.execute(
            "UPDATE counters SET last_renamed_at = NOW() WHERE channel_id = $1", channel_id
        )
        self._pending.pop(channel_id, None)

    # ------------------------------------------------------------------- refresh #

    def _compute_stats(self, guild: discord.Guild) -> dict[str, int]:
        """Compute every supported stat once for a guild refresh."""
        return {
            "members": guild.member_count or 0,
            "humans": sum(1 for m in guild.members if not m.bot),
            "bots": sum(1 for m in guild.members if m.bot),
            "boosts": guild.premium_subscription_count or 0,
            "roles": max(0, len(guild.roles) - 1),
            "channels": len(guild.channels),
            "text_channels": len(guild.text_channels),
            "voice_channels": len(guild.voice_channels),
            "stage_channels": len(guild.stage_channels),
            "threads": sum(len(c.threads) for c in guild.text_channels),
            "emojis": len(guild.emojis),
            "stickers": len(guild.stickers),
        }

    async def _refresh_guild(self, guild_id: int) -> None:
        """Rename every enabled counter channel in the guild, respecting the rate limit."""
        guild = self.bot.get_guild(guild_id)
        if guild is None:
            return
        rows = await self.bot.pool.fetch(
            "SELECT * FROM counters WHERE guild_id = $1 AND enabled = TRUE", guild_id
        )
        if not rows:
            self._enabled_guilds.discard(guild_id)
            return
        stats = self._compute_stats(guild)
        now = datetime.now(timezone.utc)
        for row in rows:
            channel = guild.get_channel(row["channel_id"])
            if channel is None:
                logger.warning(
                    "counters: channel {} missing in guild {}, disabling",
                    row["channel_id"], guild_id,
                )
                await self.bot.pool.execute(
                    "UPDATE counters SET enabled = FALSE WHERE id = $1", row["id"]
                )
                self._pending.pop(row["channel_id"], None)
                continue
            value = stats.get(row["option"], 0)
            try:
                new_name = row["template"].format(count=value, count_n=f"{value:,}")
            except (KeyError, ValueError, IndexError) as exc:
                logger.warning(
                    "counters: bad template for row {} ({}): {}",
                    row["id"], row["template"], exc,
                )
                continue
            new_name = new_name[:100]
            if new_name == channel.name:
                continue
            last = row["last_renamed_at"]
            if last is not None and now - last < _RATE_WINDOW:
                self._pending[channel.id] = new_name
                continue
            try:
                await channel.edit(name=new_name, reason="Counter refresh")
            except discord.Forbidden as exc:
                logger.warning("counters: forbidden renaming channel {}: {}", channel.id, exc)
                await self.bot.pool.execute(
                    "UPDATE counters SET enabled = FALSE WHERE id = $1", row["id"]
                )
                self._enabled_guilds.discard(guild_id)
                self._pending.pop(channel.id, None)
                continue
            except discord.HTTPException as exc:
                logger.warning("counters: HTTP error renaming channel {}: {}", channel.id, exc)
                if getattr(exc, "status", None) == 429:
                    self._pending[channel.id] = new_name
                continue
            await self.bot.pool.execute(
                "UPDATE counters SET last_renamed_at = NOW() WHERE id = $1", row["id"]
            )
            self._pending.pop(channel.id, None)

    # ------------------------------------------------------------------ commands #

    @commands.group(
        name="counter",
        aliases=["counters", "cnt"],
        invoke_without_command=True,
        description="Live server-stat counters in channel names",
    )
    @has_permissions(manage_channels=True)
    async def counter(self, ctx: Context) -> None:
        """Live server-stat counters in channel names"""
        await ctx.send_help(ctx.command)

    async def _link_counter(self, ctx: Context, channel: discord.abc.GuildChannel, option: str) -> None:
        """Link an existing voice channel as a counter (shared by `set` and `add`)."""
        if not isinstance(channel, discord.VoiceChannel):
            return await ctx.warn(f"{channel.mention} isn't a voice channel. Counters must be voice channels.")
        option = option.strip().lower()
        if not self._valid_option(option):
            return await ctx.warn(
                f"Unknown option `{option}`. Valid: {', '.join(_OPTIONS)}."
            )
        existing = await self.bot.pool.fetchrow(
            "SELECT * FROM counters WHERE guild_id = $1 AND channel_id = $2",
            ctx.guild.id, channel.id,
        )
        if existing:
            await ctx.warn(f"{channel.mention} is already a counter.")
        await self.bot.pool.execute(
            "INSERT INTO counters (guild_id, channel_id, option) VALUES ($1, $2, $3) "
            "ON CONFLICT (guild_id, channel_id) DO UPDATE SET option = EXCLUDED.option, enabled = TRUE",
            ctx.guild.id, channel.id, option,
        )
        self._enabled_guilds.add(ctx.guild.id)
        async with self._get_lock(ctx.guild.id):
            await self._refresh_guild(ctx.guild.id)
        await ctx.approve(f"{channel.mention} now shows **{option}**.")

    @counter.command(
        name="add",
        example="members",
        description="Create a new counter channel, or link an existing one",
    )
    @has_permissions(manage_channels=True)
    @cooldown(2, 10, BucketType.user)
    async def counter_add(
        self, ctx: Context, option: str, channel: Optional[discord.abc.GuildChannel] = None
    ) -> None:
        """Create a new counter channel, or link an existing one"""
        if ctx.guild is None:
            return await ctx.warn("Only in servers.")
        option = option.strip().lower()
        if not self._valid_option(option):
            return await ctx.warn(
                f"Unknown option `{option}`. Valid: {', '.join(_OPTIONS)}."
            )
        if channel is not None:
            return await self._link_counter(ctx, channel, option)
        me = ctx.guild.me
        if me is None or not me.guild_permissions.manage_channels:
            return await ctx.warn("I need the **Manage Channels** permission to create counters.")
        template = "{count}"
        value = self._compute_stats(ctx.guild).get(option, 0)
        try:
            name = template.format(count=value, count_n=f"{value:,}")[:100]
        except (KeyError, ValueError, IndexError):
            name = str(value)
        overwrites = {
            ctx.guild.default_role: discord.PermissionOverwrite(
                view_channel=False, connect=False
            )
        }
        category = ctx.channel.category if ctx.channel else None
        try:
            new_channel = await ctx.guild.create_voice_channel(
                name=name, category=category, overwrites=overwrites,
                reason=f"Counter created by {ctx.author}",
            )
        except discord.HTTPException as exc:
            logger.warning("counters: channel creation failed in guild {}: {}", ctx.guild.id, exc)
            return await ctx.warn("I couldn't create the channel. Check my permissions and try again.")
        await self.bot.pool.execute(
            "INSERT INTO counters (guild_id, channel_id, option, template) VALUES ($1, $2, $3, $4) "
            "ON CONFLICT (guild_id, channel_id) DO UPDATE SET option = EXCLUDED.option, "
            "template = EXCLUDED.template, enabled = TRUE",
            ctx.guild.id, new_channel.id, option, template,
        )
        self._enabled_guilds.add(ctx.guild.id)
        async with self._get_lock(ctx.guild.id):
            await self._refresh_guild(ctx.guild.id)
        await ctx.approve(f"Created {new_channel.mention} showing **{option}**.")

    @counter.command(
        name="set",
        example="#voice members",
        description="Link an existing voice channel as a counter",
    )
    @has_permissions(manage_channels=True)
    @cooldown(2, 10, BucketType.user)
    async def counter_set(
        self, ctx: Context, channel: discord.abc.GuildChannel, option: str
    ) -> None:
        """Link an existing voice channel as a counter"""
        if ctx.guild is None:
            return await ctx.warn("Only in servers.")
        await self._link_counter(ctx, channel, option)

    @counter.command(
        name="template",
        example="#voice 👥 Members: {count_n}",
        description="Change a counter's format string",
    )
    @has_permissions(manage_channels=True)
    @cooldown(2, 10, BucketType.user)
    async def counter_template(
        self, ctx: Context, channel: discord.abc.GuildChannel, *, template: str
    ) -> None:
        """Change a counter's format string"""
        if ctx.guild is None:
            return await ctx.warn("Only in servers.")
        if not self._valid_template(template):
            return await ctx.warn(
                "Template must contain `{count}` (or `{count:,}` / `{count_n}`) and be under 100 characters."
            )
        result = await self.bot.pool.execute(
            "UPDATE counters SET template = $1 WHERE guild_id = $2 AND channel_id = $3",
            template.strip(), ctx.guild.id, channel.id,
        )
        if result.endswith("0"):
            return await ctx.warn(f"{channel.mention} isn't a counter in this server.")
        async with self._get_lock(ctx.guild.id):
            await self._refresh_guild(ctx.guild.id)
        await ctx.approve(f"Template for {channel.mention} updated to `{template.strip()}`.")

    @counter.command(
        name="list",
        example="",
        description="List this server's counters",
    )
    @has_permissions(manage_channels=True)
    @cooldown(3, 10, BucketType.user)
    async def counter_list(self, ctx: Context) -> None:
        """List this server's counters"""
        if ctx.guild is None:
            return await ctx.warn("Only in servers.")
        rows = await self.bot.pool.fetch(
            "SELECT * FROM counters WHERE guild_id = $1 ORDER BY id", ctx.guild.id
        )
        if not rows:
            return await ctx.warn("No counters in this server.")
        embeds = []
        for i in range(0, len(rows), 8):
            lines = []
            for row in rows[i:i + 8]:
                channel = ctx.guild.get_channel(row["channel_id"])
                mention = channel.mention if channel else f"#{row['channel_id']}"
                lines.append(
                    f"**#{row['id']}** · {mention} · `{row['option']}` · template `{row['template']}`"
                )
            embeds.append(
                discord.Embed(
                    title="Counters",
                    description="\n".join(lines),
                    color=COLORS.neutral,
                ).set_footer(text=f"Page {i // 8 + 1}/{-(-len(rows) // 8)} · {len(rows)} total")
            )
        await ctx.paginate(embeds)

    @counter.command(
        name="remove",
        example="#voice",
        description="Unlink a counter, or delete its channel with --delete",
        flags=[commands.Flag(name="delete", default=False)],
    )
    @has_permissions(manage_channels=True)
    @commands.bot_has_permissions(manage_channels=True)
    @cooldown(2, 10, BucketType.user)
    async def counter_remove(
        self, ctx: Context, channel: discord.abc.GuildChannel, *, delete: bool = False
    ) -> None:
        """Unlink a counter, or delete its channel with --delete"""
        if ctx.guild is None:
            return await ctx.warn("Only in servers.")
        result = await self.bot.pool.execute(
            "DELETE FROM counters WHERE guild_id = $1 AND channel_id = $2",
            ctx.guild.id, channel.id,
        )
        if result.endswith("0"):
            return await ctx.warn(f"{channel.mention} isn't a counter in this server.")
        self._pending.pop(channel.id, None)
        await self._sync_enabled_guild(ctx.guild.id)
        if delete:
            try:
                await channel.delete(reason=f"Counter removed by {ctx.author}")
            except discord.HTTPException as exc:
                logger.warning("counters: channel delete failed for {}: {}", channel.id, exc)
                return await ctx.warn(f"Counter unlinked, but I couldn't delete {channel.mention}.")
            await ctx.approve(f"Counter removed and {channel.mention} deleted.")
        else:
            await ctx.approve(f"Counter unlinked from {channel.mention}.")

    @counter.command(
        name="refresh",
        example="",
        description="Force refresh all counters in this server",
    )
    @has_permissions(manage_channels=True)
    @cooldown(1, 60, BucketType.guild)
    async def counter_refresh(self, ctx: Context) -> None:
        """Force refresh all counters in this server"""
        if ctx.guild is None:
            return await ctx.warn("Only in servers.")
        async with self._get_lock(ctx.guild.id):
            await self._refresh_guild(ctx.guild.id)
        await ctx.approve("Counters refreshed.")

    # ----------------------------------------------------------------- listeners #

    async def _maybe_schedule(self, guild: Optional[discord.Guild]) -> None:
        """Schedule a debounced refresh if the guild has counters."""
        if guild is None:
            return
        if guild.id not in self._enabled_guilds:
            return
        await self._schedule_refresh(guild.id)

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member) -> None:
        """Refresh counters when a member joins."""
        await self._maybe_schedule(member.guild)

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member) -> None:
        """Refresh counters when a member leaves."""
        await self._maybe_schedule(member.guild)

    @commands.Cog.listener()
    async def on_guild_update(self, before: discord.Guild, after: discord.Guild) -> None:
        """Refresh counters when guild stats like boosts change."""
        await self._maybe_schedule(after)

    @commands.Cog.listener()
    async def on_guild_role_create(self, role: discord.Role) -> None:
        """Refresh counters when a role is created."""
        await self._maybe_schedule(role.guild)

    @commands.Cog.listener()
    async def on_guild_role_delete(self, role: discord.Role) -> None:
        """Refresh counters when a role is deleted."""
        await self._maybe_schedule(role.guild)

    @commands.Cog.listener()
    async def on_guild_channel_create(self, channel: discord.abc.GuildChannel) -> None:
        """Refresh counters when a channel is created."""
        await self._maybe_schedule(channel.guild)

    @commands.Cog.listener()
    async def on_guild_channel_delete(self, channel: discord.abc.GuildChannel) -> None:
        """Refresh counters when a channel is deleted."""
        await self._maybe_schedule(channel.guild)

    @commands.Cog.listener()
    async def on_guild_emojis_update(self, guild: discord.Guild, before, after) -> None:
        """Refresh counters when emojis change."""
        await self._maybe_schedule(guild)

    @commands.Cog.listener()
    async def on_guild_stickers_update(self, guild: discord.Guild, before, after) -> None:
        """Refresh counters when stickers change."""
        await self._maybe_schedule(guild)

    @commands.Cog.listener()
    async def on_thread_create(self, thread: discord.Thread) -> None:
        """Refresh counters when a thread is created."""
        await self._maybe_schedule(thread.guild)

    @commands.Cog.listener()
    async def on_thread_delete(self, thread: discord.Thread) -> None:
        """Refresh counters when a thread is deleted."""
        await self._maybe_schedule(thread.guild)


async def setup(bot) -> None:
    await bot.add_cog(Counters(bot))
