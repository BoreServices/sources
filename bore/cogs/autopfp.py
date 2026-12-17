from __future__ import annotations

import asyncio
import re
from datetime import datetime, timedelta, timezone
from typing import Optional

import asyncpg
import discord
from discord.ext import commands
from discord.utils import format_dt
from loguru import logger

from base.config import COLORS
from base.context import Context
from base.managers.pinterest import PinterestScraper
from base.managers.predicates import has_permissions
from base.managers.types import CogMeta

_AUTOPFP_SCHEMA = """
CREATE TABLE IF NOT EXISTS autopfp_feeds (
    id               BIGSERIAL PRIMARY KEY,
    guild_id         BIGINT      NOT NULL,
    channel_id       BIGINT      NOT NULL,
    query            TEXT        NOT NULL,
    interval_minutes INT         NOT NULL DEFAULT 60,
    enabled          BOOLEAN     NOT NULL DEFAULT TRUE,
    last_posted_at   TIMESTAMPTZ,
    last_error       TEXT,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (guild_id, channel_id)
);
CREATE INDEX IF NOT EXISTS autopfp_feeds_due
    ON autopfp_feeds(enabled, last_posted_at)
    WHERE enabled = TRUE;

CREATE TABLE IF NOT EXISTS autopfp_seen (
    feed_id    BIGINT      NOT NULL REFERENCES autopfp_feeds(id) ON DELETE CASCADE,
    pin_id     TEXT        NOT NULL,
    posted_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (feed_id, pin_id)
);
CREATE INDEX IF NOT EXISTS autopfp_seen_feed_posted
    ON autopfp_seen(feed_id, posted_at DESC);
"""


class AutoPFP(CogMeta):
    def __init__(self, bot):
        super().__init__(bot)
        self._scraper: PinterestScraper | None = None
        self._session = None
        self._lock = asyncio.Lock()

    async def cog_load(self):
        await self.bot.pool.execute(_AUTOPFP_SCHEMA)
        # Discord's shared session uses a DummyCookieJar (drops all cookies),
        # so Pinterest will always 403 with "No CSRF cookie" on it.
        # Dedicated session with a real jar instead.
        import aiohttp
        self._session = aiohttp.ClientSession()
        self._scraper = PinterestScraper(self._session)
        self.bot.scheduler._handlers["autopfp_tick"] = self._handle_tick
        existing = await self.bot.pool.fetchval(
            "SELECT 1 FROM tasks WHERE kind = 'autopfp_tick' AND failed = FALSE LIMIT 1"
        )
        if not existing:
            await self.bot.scheduler.schedule(
                "autopfp_tick",
                datetime.now(timezone.utc) + timedelta(seconds=60),
                {},
                guild_id=None,
            )
        await super().cog_load()

    async def cog_unload(self):
        await super().cog_unload()
        self.bot.scheduler._handlers.pop("autopfp_tick", None)
        self._scraper = None
        session = getattr(self, "_session", None)
        if session is not None and not session.closed:
            await session.close()
        self._session = None

    # -- scheduler --------------------------------------------------
    async def _handle_tick(self, bot, payload: dict) -> None:
        if self._lock.locked():
            await self._reschedule_tick()
            return
        async with self._lock:
            try:
                await self._process_due_feeds()
            except Exception:
                logger.exception("autopfp tick crashed")
            finally:
                await self._reschedule_tick()

    async def _reschedule_tick(self) -> None:
        await self.bot.scheduler.schedule(
            "autopfp_tick",
            datetime.now(timezone.utc) + timedelta(seconds=60),
            {},
            guild_id=None,
        )

    async def _process_due_feeds(self) -> None:
        due = await self.bot.pool.fetch(
            """
            SELECT * FROM autopfp_feeds
             WHERE enabled = TRUE
               AND (last_posted_at IS NULL
                    OR last_posted_at
                       + (interval_minutes || ' minutes')::interval
                       <= NOW())
             ORDER BY COALESCE(last_posted_at, '1970-01-01'::timestamptz)
             LIMIT 50
            """
        )
        for feed in due:
            try:
                await self._post_next_pin(dict(feed))
            except Exception:
                logger.exception("autopfp failed for feed {}", feed["id"])
                await self.bot.pool.execute(
                    "UPDATE autopfp_feeds SET last_error = $1 WHERE id = $2",
                    "internal error",
                    feed["id"],
                )

    def _sync_scraper(self) -> None:
        pass

    async def _post_next_pin(self, feed: dict) -> bool:
        guild = self.bot.get_guild(feed["guild_id"])
        if guild is None:
            logger.warning("autopfp: guild {} not cached for feed {}", feed["guild_id"], feed["id"])
            return False
        channel = guild.get_channel(feed["channel_id"]) or guild.get_channel(feed["channel_id"])
        if not isinstance(channel, discord.TextChannel):
            await self.bot.pool.execute(
                "UPDATE autopfp_feeds SET enabled = FALSE, last_error = 'channel deleted' WHERE id = $1",
                feed["id"],
            )
            return False
        self._sync_scraper()
        scraper = self._scraper
        if scraper is None:
            logger.warning("autopfp: scraper not initialised for feed {}", feed["id"])
            return False
        pins, _ = await scraper.search_pins(feed["query"], count=25)
        if not pins:
            await self.bot.pool.execute(
                "UPDATE autopfp_feeds SET last_error = 'no results' WHERE id = $1",
                feed["id"],
            )
            logger.warning("autopfp: no results for feed {} query={}", feed["id"], feed["query"])
            return False
        seen = {
            row["pin_id"]
            for row in await self.bot.pool.fetch(
                "SELECT pin_id FROM autopfp_seen WHERE feed_id = $1", feed["id"]
            )
        }
        fresh = [p for p in pins if p["id"] not in seen]
        if not fresh:
            await self.bot.pool.execute(
                "UPDATE autopfp_feeds SET last_error = 'all pins already posted' WHERE id = $1",
                feed["id"],
            )
            return False
        pin = fresh[0]
        embed = discord.Embed(
            color=COLORS.neutral,
            url=pin.get("link") or f"https://www.pinterest.com/pin/{pin['id']}/",
            description=(pin.get("description") or "")[:2048] or None,
        )
        if pin.get("title"):
            embed.title = pin["title"][:256]
        embed.set_image(url=pin["image_url"])
        footer_bits = ["autopfp"]
        if pin.get("pinner_username"):
            footer_bits.append(f"by {pin['pinner_username']}")
        footer_bits.append(f"pin {pin['id']}")
        embed.set_footer(text=" · ".join(footer_bits))
        try:
            msg = await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException:
            logger.warning("autopfp: failed to post to {} for feed {}", feed["channel_id"], feed["id"])
            await self.bot.pool.execute(
                "UPDATE autopfp_feeds SET last_error = 'channel send failed' WHERE id = $1",
                feed["id"],
            )
            return False
        if msg is None:
            await self.bot.pool.execute(
                "UPDATE autopfp_feeds SET last_error = 'channel send failed' WHERE id = $1",
                feed["id"],
            )
            return False
        await self.bot.pool.execute(
            "INSERT INTO autopfp_seen (feed_id, pin_id) VALUES ($1, $2) ON CONFLICT DO NOTHING",
            feed["id"],
            pin["id"],
        )
        await self.bot.pool.execute(
            "UPDATE autopfp_feeds SET last_posted_at = NOW(), last_error = NULL WHERE id = $1",
            feed["id"],
        )
        await self.bot.pool.execute(
            """
            DELETE FROM autopfp_seen
             WHERE feed_id = $1
               AND pin_id NOT IN (
                   SELECT pin_id FROM autopfp_seen
                    WHERE feed_id = $1
                    ORDER BY posted_at DESC
                    LIMIT 500
               )
            """,
            feed["id"],
        )
        return True

    # -- helpers ----------------------------------------------------
    @staticmethod
    def _validate_query(query: str) -> Optional[str]:
        q = (query or "").strip()
        if len(q) < 2 or len(q) > 200:
            return "Query must be 2-200 characters."
        return None

    @staticmethod
    def _format_interval(minutes: int) -> str:
        if minutes % (24 * 60) == 0:
            return f"{minutes // (24 * 60)}d"
        if minutes % 60 == 0:
            return f"{minutes // 60}h"
        if minutes > 60:
            return f"{minutes // 60}h{minutes % 60}m"
        return f"{minutes}m"

    # -- commands ---------------------------------------------------
    @commands.group(
        name="autopfp",
        aliases=["autopfpfeeds"],
        invoke_without_command=True,
        example="list",
        description="Automatically post Pinterest images to a channel",
    )
    @has_permissions(manage_channels=True)
    async def autopfp(self, ctx: Context) -> None:
        """Automatically post Pinterest images to a channel"""
        await ctx.send_help(ctx.command)

    @autopfp.command(
        name="add",
        example="#pfp anime pfp",
        description="Add a Pinterest feed to a channel",
    )
    @has_permissions(manage_channels=True)
    async def autopfp_add(self, ctx: Context, channel: discord.TextChannel, *, query: str) -> None:
        """Add a Pinterest feed to a channel"""
        if ctx.guild is None:
            return await ctx.warn("This command can only be used in a server.")
        error = self._validate_query(query)
        if error:
            return await ctx.warn(error)
        try:
            row = await self.bot.pool.fetchrow(
                "INSERT INTO autopfp_feeds (guild_id, channel_id, query) VALUES ($1, $2, $3) RETURNING *",
                ctx.guild.id,
                channel.id,
                query.strip(),
            )
        except asyncpg.UniqueViolationError:
            return await ctx.warn("That channel already has an autopfp feed. Use `,autopfp edit` or `,autopfp remove` first.")
        except Exception:
            logger.exception("autopfp add failed for channel {}", channel.id)
            return await ctx.warn("Pinterest is not responding. Try again later.")
        posted = False
        last_error = None
        try:
            posted = await self._post_next_pin(dict(row))
            row = await self.bot.pool.fetchrow("SELECT * FROM autopfp_feeds WHERE id = $1", row["id"])
            last_error = row["last_error"] if row else None
        except Exception:
            logger.exception("autopfp first post failed for feed {}", row["id"])
        if posted:
            await ctx.approve(f"Feed created for {channel.mention} with query `{query}`. First pin posted.")
        elif last_error:
            await ctx.warn(f"Feed created for {channel.mention} with query `{query}`, but the first pin could not be posted ({last_error}). The tick will retry — check `,autopfp list` for details. Make sure I can Send Messages / Embed Links there.")
        else:
            await ctx.warn(f"Feed created for {channel.mention} with query `{query}`, but no pin posted yet. The tick will retry shortly — check `,autopfp list` or tweak the query.")

    @autopfp.command(
        name="edit",
        example="#pfp query: cat pfp enabled: true",
        description="Edit a feed's query or enabled state",
    )
    @has_permissions(manage_channels=True)
    async def autopfp_edit(self, ctx: Context, channel: discord.TextChannel, *, args: str = "") -> None:
        """Edit a feed's query or enabled state"""
        if ctx.guild is None:
            return await ctx.warn("This command can only be used in a server.")
        feed = await self.bot.pool.fetchrow(
            "SELECT * FROM autopfp_feeds WHERE guild_id = $1 AND channel_id = $2",
            ctx.guild.id,
            channel.id,
        )
        if not feed:
            return await ctx.warn("That channel does not have an autopfp feed.")
        if not args.strip():
            return await ctx.embed(
                title=f"Autopfp feed for {channel.mention}",
                description=f"Query: `{feed['query']}`\nInterval: {self._format_interval(feed['interval_minutes'])} ({feed['interval_minutes']}m)\nEnabled: {feed['enabled']}",
                color=COLORS.neutral,
            )
        keys = list(re.finditer(r"(query|enabled)\s*:", args, flags=re.IGNORECASE))
        if not keys:
            return await ctx.warn("Nothing to update. Use `query: <text>` or `enabled: true/false`.")
        new_query = None
        new_enabled = None
        for i, match in enumerate(keys):
            key = match.group(1).lower()
            start = match.end()
            end = keys[i + 1].start() if i + 1 < len(keys) else len(args)
            value = args[start:end].strip()
            if key == "query":
                new_query = value
            elif key == "enabled":
                if value.lower() not in ("true", "false"):
                    return await ctx.warn("`enabled:` must be `true` or `false`.")
                new_enabled = value.lower() == "true"
        if new_query is not None:
            error = self._validate_query(new_query)
            if error:
                return await ctx.warn(error)
        await self.bot.pool.execute(
            """
            UPDATE autopfp_feeds
               SET query = COALESCE($1, query),
                   enabled = COALESCE($2, enabled)
             WHERE guild_id = $3 AND channel_id = $4
            """,
            new_query,
            new_enabled,
            ctx.guild.id,
            channel.id,
        )
        await ctx.approve(f"Feed for {channel.mention} updated.")

    @autopfp.command(
        name="list",
        example="",
        description="List this server's autopfp feeds",
    )
    @has_permissions(manage_channels=True)
    async def autopfp_list(self, ctx: Context) -> None:
        """List this server's autopfp feeds"""
        if ctx.guild is None:
            return await ctx.warn("This command can only be used in a server.")
        rows = await self.bot.pool.fetch(
            "SELECT * FROM autopfp_feeds WHERE guild_id = $1 ORDER BY id", ctx.guild.id
        )
        if not rows:
            return await ctx.warn("No autopfp feeds in this server.")
        embeds = []
        for i in range(0, len(rows), 8):
            chunk = rows[i : i + 8]
            lines = []
            for row in chunk:
                ch = ctx.guild.get_channel(row["channel_id"])
                mention = ch.mention if ch else f"#{row['channel_id']}"
                last = format_dt(row["last_posted_at"], "R") if row["last_posted_at"] else "never"
                state = "enabled" if row["enabled"] else "**disabled**"
                err = f" · error: {row['last_error']}" if row.get("last_error") else ""
                lines.append(f"**#{row['id']}** · {mention} · query `{row['query']}` · every {self._format_interval(row['interval_minutes'])} · {state} · last posted {last}{err}")
            embeds.append(discord.Embed(title="Autopfp feeds", description="\n".join(lines), color=COLORS.neutral).set_footer(text=f"Page {i // 8 + 1}/{-(-len(rows) // 8)}"))
        await ctx.paginate(embeds)

    @autopfp.command(
        name="remove",
        example="#pfp",
        description="Remove a channel's autopfp feed",
    )
    @has_permissions(manage_channels=True)
    async def autopfp_remove(self, ctx: Context, channel: discord.TextChannel) -> None:
        """Remove a channel's autopfp feed"""
        if ctx.guild is None:
            return await ctx.warn("This command can only be used in a server.")
        result = await self.bot.pool.execute(
            "DELETE FROM autopfp_feeds WHERE guild_id = $1 AND channel_id = $2",
            ctx.guild.id,
            channel.id,
        )
        if result.endswith("0"):
            return await ctx.warn("That channel does not have an autopfp feed.")
        await ctx.approve(f"Removed the autopfp feed for {channel.mention}.")

    @autopfp.command(
        name="interval",
        example="#pfp 30",
        description="Set how often a feed posts (minimum 5 minutes)",
    )
    @has_permissions(manage_channels=True)
    async def autopfp_interval(self, ctx: Context, channel: discord.TextChannel, minutes: int) -> None:
        """Set how often a feed posts (minimum 5 minutes)"""
        if ctx.guild is None:
            return await ctx.warn("This command can only be used in a server.")
        if minutes < 5:
            return await ctx.warn("Minimum interval is 5 minutes.")
        if minutes > 10080:
            return await ctx.warn("Maximum interval is 10080 minutes (7 days).")
        result = await self.bot.pool.execute(
            "UPDATE autopfp_feeds SET interval_minutes = $1 WHERE guild_id = $2 AND channel_id = $3",
            minutes,
            ctx.guild.id,
            channel.id,
        )
        if result.endswith("0"):
            return await ctx.warn("That channel does not have an autopfp feed.")
        await ctx.approve(f"Feed for {channel.mention} now posts every {minutes}m. The scheduler ticks every 60 seconds, so a {minutes}m interval will post every {minutes}–{minutes + 1} minutes.")

    @autopfp.command(
        name="reset",
        example="",
        description="Remove every autopfp feed in this server",
    )
    @has_permissions(administrator=True)
    async def autopfp_reset(self, ctx: Context) -> None:
        """Remove every autopfp feed in this server"""
        if ctx.guild is None:
            return await ctx.warn("This command can only be used in a server.")
        rows = await self.bot.pool.fetch(
            "DELETE FROM autopfp_feeds WHERE guild_id = $1 RETURNING id", ctx.guild.id
        )
        if not rows:
            return await ctx.warn("No autopfp feeds in this server.")
        await ctx.approve(f"Removed {len(rows)} autopfp feed(s).")


__cog_name__ = "AutoPFP"


async def setup(bot) -> None:
    await bot.add_cog(AutoPFP(bot))
