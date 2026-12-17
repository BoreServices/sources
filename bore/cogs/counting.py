from __future__ import annotations

import asyncio
import time
from datetime import datetime, timezone
from typing import Optional

import asyncpg
import discord
from discord.ext import commands
from discord.ext.commands import BucketType, cooldown
from discord.utils import format_dt
from loguru import logger

from base.config import COLORS
from base.context import Context
from base.managers.predicates import has_permissions
from base.managers.types import CogMeta

_ATTEMPT_COOLDOWN = 1.0  # seconds, per user per counting channel
_ANNOUNCE_COOLDOWN = 5.0  # seconds, fail messages per counting channel
_COUNTING_SCHEMA = """
CREATE TABLE IF NOT EXISTS counting_config (
    guild_id         BIGINT PRIMARY KEY,
    channel_id       BIGINT UNIQUE,
    enabled          BOOLEAN     NOT NULL DEFAULT TRUE,
    strict           BOOLEAN     NOT NULL DEFAULT TRUE,
    current_count    INT         NOT NULL DEFAULT 0,
    last_poster_id   BIGINT,
    best_count       INT         NOT NULL DEFAULT 0,
    best_achieved_at TIMESTAMPTZ,
    log_channel_id   BIGINT,
    updated_at       TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS counting_config_channel
    ON counting_config(channel_id) WHERE channel_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS counting_stats (
    guild_id BIGINT NOT NULL,
    user_id  BIGINT NOT NULL,
    counts   INT    NOT NULL DEFAULT 0,
    ruined   INT    NOT NULL DEFAULT 0,
    PRIMARY KEY (guild_id, user_id)
);
"""


class _ConfirmView(discord.ui.View):
    """One-shot yes/no for moving the counting channel."""

    def __init__(self, ctx: Context, on_confirm) -> None:
        super().__init__(timeout=60)
        self.ctx = ctx
        self.on_confirm = on_confirm
        self.done = False

    async def _finish(self, interaction: discord.Interaction, value: bool) -> None:
        if interaction.user != self.ctx.author:
            await interaction.response.send_message(
                "Only the user who ran this command can confirm.", ephemeral=True
            )
            return
        self.done = True
        self.stop()
        if value:
            await self.on_confirm()
            await interaction.response.edit_message(content=None, view=None)
        else:
            await interaction.response.edit_message(content="Cancelled.", view=None)

    @discord.ui.button(label="Yes, move it", style=discord.ButtonStyle.danger)
    async def yes(self, interaction: discord.Interaction, _btn: discord.ui.Button) -> None:
        await self._finish(interaction, True)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def no(self, interaction: discord.Interaction, _btn: discord.ui.Button) -> None:
        await self._finish(interaction, False)


class Counting(CogMeta):
    __cog_name__ = "Counting"

    def __init__(self, bot) -> None:
        super().__init__(bot)
        self._configs: dict[int, dict] = {}
        self._locks: dict[int, asyncio.Lock] = {}
        self._last_attempt: dict[tuple[int, int], float] = {}
        self._last_announce: dict[int, float] = {}

    async def cog_load(self) -> None:
        await self.bot.pool.execute(_COUNTING_SCHEMA)
        rows = await self.bot.pool.fetch(
            "SELECT * FROM counting_config WHERE channel_id IS NOT NULL"
        )
        for row in rows:
            cfg = dict(row)
            self._configs[cfg["channel_id"]] = cfg
        await super().cog_load()

    async def cog_unload(self) -> None:
        self._configs.clear()
        self._locks.clear()
        self._last_attempt.clear()
        self._last_announce.clear()
        await super().cog_unload()

    async def _reload_config(self, guild_id: int) -> Optional[dict]:
        row = await self.bot.pool.fetchrow(
            "SELECT * FROM counting_config WHERE guild_id = $1", guild_id
        )
        cfg = dict(row) if row else None
        for key, value in list(self._configs.items()):
            if value["guild_id"] == guild_id:
                del self._configs[key]
        if cfg and cfg.get("channel_id") is not None:
            self._configs[cfg["channel_id"]] = cfg
        return cfg

    async def _require_config(self, ctx: Context) -> Optional[dict]:
        cfg = await self._reload_config(ctx.guild.id)
        if cfg is None:
            await ctx.warn("Counting is **not set up** in this server. Run `counting setup <channel>` first.")
        return cfg

    def _mention(self, guild: Optional[discord.Guild], user_id: int) -> str:
        member = guild.get_member(user_id) if guild else None
        return member.mention if member else f"<@{user_id}>"

    async def _log(self, cfg: dict, text: str) -> None:
        guild = self.bot.get_guild(cfg["guild_id"])
        if not guild:
            return
        channel = guild.get_channel(cfg["log_channel_id"])
        if not isinstance(channel, discord.TextChannel):
            return
        try:
            await channel.send(text, allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException:
            logger.warning("counting log failed for guild {}", cfg["guild_id"])

    # ---------------------------------------------------------------- game #

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if message.author.bot or not message.guild:
            return
        cfg = self._configs.get(message.channel.id)
        if cfg is None or not cfg["enabled"]:
            return

        content = message.content.strip()
        if not content.isdigit():
            return
        try:
            number = int(content)
        except ValueError:
            return

        # Throttle before the lock so a spammer cannot queue DB work or API calls.
        now = time.monotonic()
        key = (message.channel.id, message.author.id)
        if now - self._last_attempt.get(key, 0) < _ATTEMPT_COOLDOWN:
            return
        self._last_attempt[key] = now
        if len(self._last_attempt) > 5000:
            self._last_attempt = {k: v for k, v in self._last_attempt.items() if now - v < _ATTEMPT_COOLDOWN}

        lock = self._locks.setdefault(message.channel.id, asyncio.Lock())
        async with lock:
            # Fresh config under the lock, another message may have landed first.
            cfg = self._configs.get(message.channel.id) or await self._reload_config(cfg["guild_id"])
            if not cfg or not cfg["enabled"]:
                return

            expected = (cfg["current_count"] or 0) + 1
            last_poster = cfg["last_poster_id"]

            fail_reason = None
            if cfg["strict"] and last_poster == message.author.id:
                fail_reason = "same_user"
            elif number != expected:
                fail_reason = "wrong_number"

            if fail_reason:
                await self._handle_fail(message, cfg, fail_reason, number)
                return
            await self._handle_success(message, cfg, number)

    async def _handle_success(self, message: discord.Message, cfg: dict, number: int) -> None:
        new_best = max(cfg["best_count"] or 0, number)
        best_ts = (
            datetime.now(timezone.utc) if new_best > (cfg["best_count"] or 0)
            else cfg["best_achieved_at"]
        )
        await self.bot.pool.execute(
            "UPDATE counting_config SET current_count=$1, last_poster_id=$2, "
            "best_count=$3, best_achieved_at=$4, updated_at=NOW() WHERE guild_id=$5",
            number, message.author.id, new_best, best_ts, cfg["guild_id"],
        )
        try:
            await self.bot.pool.execute(
                "INSERT INTO counting_stats (guild_id, user_id, counts) "
                "VALUES ($1, $2, 1) ON CONFLICT (guild_id, user_id) DO UPDATE "
                "SET counts = counting_stats.counts + 1",
                cfg["guild_id"], message.author.id,
            )
        except Exception:
            logger.warning("counting stats write failed for guild {}", cfg["guild_id"])
        await self._reload_config(cfg["guild_id"])

        try:
            await message.add_reaction("💯" if number % 100 == 0 else "✅")
        except discord.HTTPException:
            pass

        if cfg["log_channel_id"]:
            await self._log(cfg, f"✅ **{number}** by {message.author.mention}")

    async def _handle_fail(self, message: discord.Message, cfg: dict, reason: str, attempted_number: int) -> None:
        try:
            await message.add_reaction("❌")
        except discord.HTTPException:
            pass

        try:
            await message.delete()
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            pass  # Could not delete, the reset still proceeds.

        old_count = cfg["current_count"] or 0
        old_best = cfg["best_count"] or 0
        guild_id = cfg["guild_id"]

        # Best-effort: the reset message below is sent even if these writes fail.
        try:
            await self.bot.pool.execute(
                "UPDATE counting_config SET current_count=0, last_poster_id=NULL, "
                "updated_at=NOW() WHERE guild_id=$1",
                guild_id,
            )
        except Exception:
            logger.warning("counting reset write failed for guild {}", guild_id)
        try:
            await self.bot.pool.execute(
                "INSERT INTO counting_stats (guild_id, user_id, ruined) VALUES ($1, $2, 1) "
                "ON CONFLICT (guild_id, user_id) DO UPDATE "
                "SET ruined = counting_stats.ruined + 1",
                guild_id, message.author.id,
            )
        except Exception:
            logger.warning("counting stats write failed for guild {}", guild_id)
        try:
            await self._reload_config(guild_id)
        except Exception:
            logger.warning("counting cache refresh failed for guild {}", guild_id)

        if reason == "same_user":
            text = (
                f"💥 {message.author.mention} counted twice in a row! "
                f"Reset at **{old_count}**. Best: **{old_best}**."
            )
        else:
            text = (
                f"💥 {message.author.mention} posted **{attempted_number}**, "
                f"expected **{old_count + 1}**. Reset at **{old_count}**. "
                f"Best: **{old_best}**."
            )
        now = time.monotonic()
        if now - self._last_announce.get(message.channel.id, 0) < _ANNOUNCE_COOLDOWN:
            if cfg["log_channel_id"]:
                await self._log(cfg, f"❌ {reason}, {message.author.mention} at **{old_count}**")
            return
        self._last_announce[message.channel.id] = now

        try:
            await message.channel.send(
                text, allowed_mentions=discord.AllowedMentions.none(), delete_after=10
            )
        except discord.HTTPException:
            pass

        if cfg["log_channel_id"]:
            await self._log(cfg, f"❌ {reason}, {message.author.mention} at **{old_count}**")

    # -------------------------------------------------------------- commands #

    @commands.group(
        name="counting",
        invoke_without_command=True,
        description="Count up together in a dedicated channel",
        example="setup #counting",
    )
    @has_permissions(manage_channels=True)
    async def counting(self, ctx: Context) -> None:
        """Show the current counting state.

        Run `,counting setup #channel` to start counting in a channel.
        """
        cfg = await self._reload_config(ctx.guild.id)
        if cfg is None or cfg.get("channel_id") is None:
            await ctx.warn("Counting is **not set up** in this server. Run `counting setup <channel>` first.")
            return
        channel = ctx.guild.get_channel(cfg["channel_id"])
        last_poster = (
            self._mention(ctx.guild, cfg["last_poster_id"]) if cfg["last_poster_id"] else "Nobody yet"
        )
        await ctx.embed(
            title=f"Counting, {ctx.guild.name}",
            color=COLORS.neutral,
            fields=[
                {"name": "Channel", "value": channel.mention if channel else cfg["channel_id"], "inline": True},
                {"name": "Enabled", "value": "Yes" if cfg["enabled"] else "No", "inline": True},
                {"name": "Strict", "value": "On" if cfg["strict"] else "Off", "inline": True},
                {"name": "Current", "value": f"**{cfg['current_count']:,}**", "inline": True},
                {"name": "Best", "value": f"**{cfg['best_count']:,}**", "inline": True},
                {"name": "Last poster", "value": last_poster, "inline": True},
            ],
        )

    @counting.command(name="setup", description="Set the counting channel for this server")
    @cooldown(1, 5, BucketType.user)
    @has_permissions(manage_guild=True)
    async def setup(self, ctx: Context, channel: discord.TextChannel) -> None:
        """Set the counting channel.

        Example: `,counting setup #counting`
        """
        cfg = await self._reload_config(ctx.guild.id)

        async def _apply() -> None:
            try:
                await self.bot.pool.execute(
                    "INSERT INTO counting_config (guild_id, channel_id) VALUES ($1, $2) "
                    "ON CONFLICT (guild_id) DO UPDATE "
                    "SET channel_id=$2, current_count=0, last_poster_id=NULL, updated_at=NOW()",
                    ctx.guild.id, channel.id,
                )
            except asyncpg.UniqueViolationError:
                await ctx.warn(f"{channel.mention} is **already claimed** by another server.")
                return
            await self._reload_config(ctx.guild.id)
            await ctx.approve(f"Counting channel **set** to {channel.mention}.")
            try:
                await channel.send("🎯 Counting starts at 1!")
            except (discord.Forbidden, discord.HTTPException):
                pass

        if cfg is not None and cfg.get("channel_id") == channel.id:
            await ctx.warn(f"{channel.mention} is **already** the counting channel.")
            return
        if cfg is not None and cfg.get("channel_id") is not None:
            old = ctx.guild.get_channel(cfg["channel_id"])
            view = _ConfirmView(ctx, _apply)
            await ctx.send(
                f"Move counting from {old.mention if old else cfg['channel_id']} to {channel.mention}? "
                "The current count will be **reset**.",
                view=view,
            )
            return
        await _apply()

    @counting.command(name="disable", description="Turn counting off without removing it")
    @cooldown(1, 5, BucketType.user)
    @has_permissions(manage_guild=True)
    async def disable(self, ctx: Context) -> None:
        """Turn counting off.

        Example: `,counting disable`
        """
        if await self._require_config(ctx) is None:
            return
        await self.bot.pool.execute(
            "UPDATE counting_config SET enabled=FALSE, updated_at=NOW() WHERE guild_id=$1", ctx.guild.id
        )
        await self._reload_config(ctx.guild.id)
        await ctx.approve("Counting has been **disabled**.")

    @counting.command(name="enable", description="Turn counting back on")
    @cooldown(1, 5, BucketType.user)
    @has_permissions(manage_guild=True)
    async def enable(self, ctx: Context) -> None:
        """Turn counting on.

        Example: `,counting enable`
        """
        if await self._require_config(ctx) is None:
            return
        await self.bot.pool.execute(
            "UPDATE counting_config SET enabled=TRUE, updated_at=NOW() WHERE guild_id=$1", ctx.guild.id
        )
        await self._reload_config(ctx.guild.id)
        await ctx.approve("Counting has been **enabled**.")

    @counting.command(name="reset", description="Reset the current count to 0, the best count is kept")
    @cooldown(1, 5, BucketType.user)
    @has_permissions(manage_guild=True)
    async def reset(self, ctx: Context) -> None:
        """Reset the current count.

        Example: `,counting reset`
        """
        cfg = await self._require_config(ctx)
        if cfg is None:
            return
        await self.bot.pool.execute(
            "UPDATE counting_config SET current_count=0, last_poster_id=NULL, "
            "updated_at=NOW() WHERE guild_id=$1",
            ctx.guild.id,
        )
        await self._reload_config(ctx.guild.id)
        await ctx.approve("The current count has been **reset** to 0.")
        channel = ctx.guild.get_channel(cfg["channel_id"])
        if isinstance(channel, discord.TextChannel):
            try:
                await channel.send("🔄 Counter reset to 0.")
            except (discord.Forbidden, discord.HTTPException):
                pass

    @counting.command(name="resetbest", description="Reset the best count to 0")
    @cooldown(1, 5, BucketType.user)
    @has_permissions(manage_guild=True)
    async def resetbest(self, ctx: Context) -> None:
        """Reset the best count.

        Example: `,counting resetbest`
        """
        if await self._require_config(ctx) is None:
            return
        await self.bot.pool.execute(
            "UPDATE counting_config SET best_count=0, best_achieved_at=NULL, "
            "updated_at=NOW() WHERE guild_id=$1",
            ctx.guild.id,
        )
        await self._reload_config(ctx.guild.id)
        await ctx.approve("The best count has been **reset** to 0.")

    @counting.command(name="strict", description="Toggle the rule against counting twice in a row")
    @cooldown(1, 5, BucketType.user)
    @has_permissions(manage_guild=True)
    async def strict(self, ctx: Context, mode: str) -> None:
        """Turn the strict rule on or off.

        Example: `,counting strict on`
        """
        if await self._require_config(ctx) is None:
            return
        mode = mode.lower()
        if mode not in ("on", "off"):
            await ctx.warn("Use `counting strict on` or `counting strict off`.")
            return
        await self.bot.pool.execute(
            "UPDATE counting_config SET strict=$1, updated_at=NOW() WHERE guild_id=$2",
            mode == "on", ctx.guild.id,
        )
        await self._reload_config(ctx.guild.id)
        await ctx.approve(f"The strict rule has been **turned {mode}**.")

    @counting.command(name="log", description="Set or clear the channel for count and ruin logs")
    @cooldown(1, 5, BucketType.user)
    @has_permissions(manage_guild=True)
    async def log(self, ctx: Context, channel: Optional[discord.TextChannel] = None) -> None:
        """Set the log channel, or clear it with no argument.

        Example: `,counting log #counting-log`
        """
        if await self._require_config(ctx) is None:
            return
        await self.bot.pool.execute(
            "UPDATE counting_config SET log_channel_id=$1, updated_at=NOW() WHERE guild_id=$2",
            channel.id if channel else None, ctx.guild.id,
        )
        await self._reload_config(ctx.guild.id)
        if channel:
            await ctx.approve(f"Log channel **set** to {channel.mention}.")
        else:
            await ctx.approve("The log channel has been **cleared**.")

    @counting.command(name="stats", description="Show the current count, best count and top counters")
    @cooldown(1, 5, BucketType.user)
    async def stats(self, ctx: Context) -> None:
        """Show counting stats for this server.

        Example: `,counting stats`
        """
        cfg = await self._require_config(ctx)
        if cfg is None:
            return
        counters = await self.bot.pool.fetch(
            "SELECT user_id, counts FROM counting_stats WHERE guild_id=$1 ORDER BY counts DESC LIMIT 3",
            ctx.guild.id,
        )
        ruiners = await self.bot.pool.fetch(
            "SELECT user_id, ruined FROM counting_stats WHERE guild_id=$1 ORDER BY ruined DESC LIMIT 3",
            ctx.guild.id,
        )
        best = f"**{cfg['best_count']:,}**"
        if cfg["best_achieved_at"]:
            best += f" ({format_dt(cfg['best_achieved_at'], 'R')})"
        counter_lines = "\n".join(
            f"{i}. {self._mention(ctx.guild, row['user_id'])}: **{row['counts']:,}**"
            for i, row in enumerate(counters, 1)
        ) or "No counts yet."
        ruiner_lines = "\n".join(
            f"{i}. {self._mention(ctx.guild, row['user_id'])}: **{row['ruined']:,}**"
            for i, row in enumerate(ruiners, 1)
        ) or "No ruins yet."
        await ctx.embed(
            title=f"Counting, {ctx.guild.name}",
            color=COLORS.neutral,
            fields=[
                {"name": "Current", "value": f"**{cfg['current_count']:,}**", "inline": True},
                {"name": "Best", "value": best, "inline": True},
                {"name": "Top counters", "value": counter_lines, "inline": False},
                {"name": "Top ruiners", "value": ruiner_lines, "inline": False},
            ],
        )

    @counting.command(name="leaderboard", description="Show the top 10 counters")
    @cooldown(1, 10, BucketType.user)
    async def leaderboard(self, ctx: Context) -> None:
        """Show the counting leaderboard.

        Example: `,counting leaderboard`
        """
        rows = await self.bot.pool.fetch(
            "SELECT user_id, counts, ruined FROM counting_stats "
            "WHERE guild_id=$1 ORDER BY counts DESC LIMIT 100",
            ctx.guild.id,
        )
        if not rows:
            await ctx.warn("No counts recorded in this server yet.")
            return
        lines = [
            f"**#{i}** · {self._mention(ctx.guild, row['user_id'])} · **{row['counts']:,}** counts · {row['ruined']} ruins"
            for i, row in enumerate(rows[:100], 1)
        ]
        embeds = [
            discord.Embed(
                title=f"Counting leaderboard, {ctx.guild.name}",
                color=COLORS.neutral,
                description="\n".join(lines[i : i + 15]),
            )
            for i in range(0, len(lines), 15)
        ]
        await ctx.paginate(embeds)

    @counting.command(name="status", description="Show the full counting config for this server")
    @cooldown(1, 5, BucketType.user)
    @has_permissions(manage_guild=True)
    async def status(self, ctx: Context) -> None:
        """Show the full counting config.

        Example: `,counting status`
        """
        cfg = await self._require_config(ctx)
        if cfg is None:
            return
        channel = ctx.guild.get_channel(cfg["channel_id"])
        log_channel = ctx.guild.get_channel(cfg["log_channel_id"]) if cfg["log_channel_id"] else None
        top = await self.bot.pool.fetch(
            "SELECT user_id, counts FROM counting_stats WHERE guild_id=$1 ORDER BY counts DESC LIMIT 3",
            ctx.guild.id,
        )
        top_lines = "\n".join(
            f"{i}. {self._mention(ctx.guild, row['user_id'])}: **{row['counts']:,}**"
            for i, row in enumerate(top, 1)
        ) or "No counts yet."
        await ctx.embed(
            title=f"Counting status, {ctx.guild.name}",
            color=COLORS.neutral,
            fields=[
                {"name": "Channel", "value": channel.mention if channel else str(cfg["channel_id"]), "inline": True},
                {"name": "Enabled", "value": "Yes" if cfg["enabled"] else "No", "inline": True},
                {"name": "Strict", "value": "On" if cfg["strict"] else "Off", "inline": True},
                {"name": "Current", "value": f"**{cfg['current_count']:,}**", "inline": True},
                {
                    "name": "Best",
                    "value": (
                        f"**{cfg['best_count']:,}**"
                        + (f" ({format_dt(cfg['best_achieved_at'], 'R')})" if cfg["best_achieved_at"] else "")
                    ),
                    "inline": True,
                },
                {"name": "Log channel", "value": log_channel.mention if log_channel else "None", "inline": True},
                {"name": "Top counters", "value": top_lines, "inline": False},
            ],
        )

    @counting.command(name="remove", description="Remove the counting config for this server")
    @cooldown(1, 5, BucketType.user)
    @has_permissions(manage_guild=True)
    async def remove(self, ctx: Context) -> None:
        """Remove the counting config.

        Example: `,counting remove`
        """
        row = await self.bot.pool.fetchrow(
            "DELETE FROM counting_config WHERE guild_id=$1 RETURNING channel_id", ctx.guild.id
        )
        if row is None:
            await ctx.warn("Counting is **not set up** in this server. Run `counting setup <channel>` first.")
            return
        channel_id = row["channel_id"]
        self._configs.pop(channel_id, None)
        channel = ctx.guild.get_channel(channel_id)
        name = channel.mention if channel else str(channel_id)
        await ctx.approve(f"Counting has been **removed** from {name}.")


async def setup(bot) -> None:
    await bot.add_cog(Counting(bot))
