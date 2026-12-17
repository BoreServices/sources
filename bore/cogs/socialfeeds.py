from __future__ import annotations

import asyncio
import re
from datetime import datetime, timedelta, timezone
from typing import Optional

import aiohttp
import asyncpg
import discord
from discord.ext import commands
from discord.utils import format_dt
from loguru import logger

from base.config import COLORS
from base.context import Context
from base.managers.predicates import has_permissions
from base.managers.tiktok import TikTokScraper
from base.managers.types import CogMeta

_SCHEMA = """
CREATE TABLE IF NOT EXISTS social_feeds (
    id                  BIGSERIAL PRIMARY KEY,
    guild_id            BIGINT      NOT NULL,
    channel_id          BIGINT      NOT NULL,
    provider            TEXT        NOT NULL,
    target              TEXT        NOT NULL,
    message_template    TEXT,
    ping_roles          BIGINT[]    NOT NULL DEFAULT '{}',
    enabled             BOOLEAN     NOT NULL DEFAULT TRUE,
    last_polled_at      TIMESTAMPTZ,
    last_item_id        TEXT,
    last_item_posted_at TIMESTAMPTZ,
    last_error          TEXT,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (guild_id, channel_id, provider, target)
);
CREATE INDEX IF NOT EXISTS social_feeds_due
    ON social_feeds(enabled, last_polled_at)
    WHERE enabled = TRUE;
"""

_USERNAME_RE = re.compile(r"^[a-zA-Z0-9_.]{2,24}$")


class FeedProvider:
    name: str

    async def validate_target(self, target: str) -> tuple[bool, str]:
        """Return (ok, normalised_target_or_error)."""
        raise NotImplementedError

    async def fetch_latest(self, target: str, since_id: Optional[str]) -> list[dict]:
        """New items (dicts) newer than since_id, oldest first."""
        raise NotImplementedError

    async def fetch_preview(self, target: str) -> Optional[dict]:
        """Return the latest item right now."""
        raise NotImplementedError


def _video_to_item(video: dict) -> dict:
    posted = datetime.fromtimestamp(video.get("created_at") or 0, tz=timezone.utc)
    return {
        "id": str(video.get("id", "")),
        "url": video.get("url", ""),
        "title": video.get("description") or "",
        "image": video.get("cover_url"),
        "author": video.get("author_nickname") or video.get("author_username") or "",
        "posted": posted,
    }


class TikTokFeedProvider(FeedProvider):
    name = "tiktok"

    def __init__(self, scraper: Optional[TikTokScraper] = None) -> None:
        self._scraper = scraper

    def attach(self, scraper: TikTokScraper) -> None:
        self._scraper = scraper

    async def validate_target(self, target: str) -> tuple[bool, str]:
        username = (target or "").strip().lstrip("@")
        if not _USERNAME_RE.match(username):
            return (False, "TikTok usernames must be 2-24 characters (letters, numbers, _ or .).")
        if self._scraper is None:
            return (False, "TikTok is not responding. Try again later.")
        try:
            user = await self._scraper.resolve_user(username)
        except Exception:
            logger.exception("socialfeeds validate_target failed for {!r}", username)
            return (False, "TikTok is not responding. Try again later.")
        if not user:
            return (False, f"No TikTok user found for `{username}`.")
        return (True, user.get("username") or username)

    async def fetch_latest(self, target: str, since_id: Optional[str]) -> list[dict]:
        if self._scraper is None:
            return []
        videos = await self._scraper.user_posts(target, 20)
        if not videos:
            return []
        if since_id is None:
            return [_video_to_item(videos[0])]
        idx = next((i for i, v in enumerate(videos) if str(v.get("id")) == str(since_id)), None)
        if idx is None:
            return [_video_to_item(videos[0])]
        fresh = videos[:idx]
        return [_video_to_item(v) for v in reversed(fresh)]

    async def fetch_preview(self, target: str) -> Optional[dict]:
        if self._scraper is None:
            return None
        videos = await self._scraper.user_posts(target, 1)
        return _video_to_item(videos[0]) if videos else None


PROVIDERS: dict[str, FeedProvider] = {
    "tiktok": TikTokFeedProvider(),
}


class SocialFeeds(CogMeta):
    def __init__(self, bot):
        super().__init__(bot)
        self._scraper: TikTokScraper | None = None
        self._lock = asyncio.Lock()

    def _ensure_scraper(self) -> TikTokScraper | None:
        # Lazy for the same reason as TikTokService: the shared session is
        # a MISSING sentinel until login, after cog_load.
        if self._scraper is None:
            session = self.bot.http._HTTPClient__session
            if not isinstance(session, aiohttp.ClientSession):
                return None
            self._scraper = TikTokScraper(session)
            provider = PROVIDERS.get("tiktok")
            if isinstance(provider, TikTokFeedProvider):
                provider.attach(self._scraper)
        return self._scraper

    async def cog_load(self) -> None:
        await self.bot.pool.execute(_SCHEMA)
        self.bot.scheduler._handlers["socialfeeds_tick"] = self._handle_tick
        existing = await self.bot.pool.fetchval(
            "SELECT 1 FROM tasks WHERE kind = 'socialfeeds_tick' AND failed = FALSE LIMIT 1"
        )
        if not existing:
            await self.bot.scheduler.schedule(
                "socialfeeds_tick",
                datetime.now(timezone.utc) + timedelta(seconds=60),
                {},
                guild_id=None,
            )
        await super().cog_load()

    async def cog_unload(self) -> None:
        await super().cog_unload()
        self.bot.scheduler._handlers.pop("socialfeeds_tick", None)
        self._scraper = None

    # -- scheduler ----------------------------------------------------
    async def _handle_tick(self, bot, payload: dict) -> None:
        if self._lock.locked():
            await self._reschedule_tick()
            return
        async with self._lock:
            try:
                await self._process_due_feeds()
            except Exception:
                logger.exception("socialfeeds tick crashed")
            finally:
                await self._reschedule_tick()

    async def _reschedule_tick(self) -> None:
        await self.bot.scheduler.schedule(
            "socialfeeds_tick",
            datetime.now(timezone.utc) + timedelta(seconds=60),
            {},
            guild_id=None,
        )

    async def _process_due_feeds(self) -> None:
        due = await self.bot.pool.fetch(
            """
            SELECT * FROM social_feeds
             WHERE enabled = TRUE
               AND (last_polled_at IS NULL
                    OR last_polled_at + INTERVAL '5 minutes' <= NOW())
             ORDER BY COALESCE(last_polled_at, '1970-01-01'::timestamptz)
             LIMIT 30
            """
        )
        for feed in due:
            try:
                await self._process_feed(dict(feed))
            except Exception:
                logger.exception("socialfeeds failed for feed {}", feed["id"])
                await self.bot.pool.execute(
                    "UPDATE social_feeds SET last_error = $1 WHERE id = $2",
                    "internal error",
                    feed["id"],
                )

    async def _process_feed(self, feed: dict) -> None:
        guild = self.bot.get_guild(feed["guild_id"])
        if guild is None:
            await self.bot.pool.execute(
                "UPDATE social_feeds SET last_error = $1 WHERE id = $2",
                "guild not cached",
                feed["id"],
            )
            return
        channel = guild.get_channel(feed["channel_id"])
        if not isinstance(channel, discord.TextChannel):
            await self.bot.pool.execute(
                "UPDATE social_feeds SET enabled = FALSE, last_error = $1 WHERE id = $2",
                "channel deleted",
                feed["id"],
            )
            return
        if not channel.permissions_for(guild.me).send_messages:
            await self.bot.pool.execute(
                "UPDATE social_feeds SET enabled = FALSE, last_error = $1 WHERE id = $2",
                "channel missing permissions",
                feed["id"],
            )
            return
        provider = PROVIDERS.get(feed["provider"])
        if provider is None:
            await self.bot.pool.execute(
                "UPDATE social_feeds SET last_error = $1 WHERE id = $2",
                "unknown provider",
                feed["id"],
            )
            return
        self._ensure_scraper()
        items = await provider.fetch_latest(feed["target"], feed.get("last_item_id"))
        if items is None:
            items = []
        newest = None
        for item in items:
            content, embed = await self._render_post(feed, item)
            try:
                await channel.send(
                    content=content or None,
                    embed=embed,
                    allowed_mentions=discord.AllowedMentions(roles=True) if content else discord.AllowedMentions.none(),
                )
            except discord.HTTPException as exc:
                logger.warning("socialfeeds: send failed for feed {}: {}", feed["id"], exc)
                await self.bot.pool.execute(
                    "UPDATE social_feeds SET last_error = $1 WHERE id = $2",
                    "channel send failed",
                    feed["id"],
                )
                return
            newest = item
        if newest is not None:
            await self.bot.pool.execute(
                "UPDATE social_feeds SET last_item_id = $1, last_item_posted_at = $2, "
                "last_polled_at = NOW(), last_error = NULL WHERE id = $3",
                str(newest["id"]),
                newest["posted"],
                feed["id"],
            )
        else:
            await self.bot.pool.execute(
                "UPDATE social_feeds SET last_polled_at = NOW(), last_error = NULL WHERE id = $1",
                feed["id"],
            )

    # -- rendering ----------------------------------------------------
    async def _render_post(self, feed: dict, item: dict) -> tuple[str, discord.Embed]:
        content = ""
        if feed.get("ping_roles"):
            content = " ".join(f"<@&{r}>" for r in feed["ping_roles"])
        template = feed.get("message_template") or ""
        template = template.replace("{author}", item.get("author", ""))
        template = template.replace("{url}", item.get("url", ""))
        template = template.replace("{title}", (item.get("title") or "")[:100])
        embed = discord.Embed(
            color=COLORS.neutral,
            url=item.get("url"),
            title=(item.get("title") or "")[:256] or "New post",
            description=template or None,
        )
        embed.set_author(name=item.get("author") or "Unknown")
        if item.get("image"):
            embed.set_image(url=item["image"])
        embed.timestamp = item.get("posted")
        embed.set_footer(text=f"{feed.get('provider', '')} · feed #{feed.get('id', '')}")
        return content, embed

    # -- commands -----------------------------------------------------
    @commands.group(
        name="socialfeeds",
        aliases=["feeds", "sf"],
        invoke_without_command=True,
        description="Automatic notifications from social platforms",
    )
    @has_permissions(manage_channels=True)
    async def socialfeeds(self, ctx: Context) -> None:
        """Automatic notifications from social platforms"""
        await ctx.send_help(ctx.command)

    @socialfeeds.command(
        name="add",
        example="tiktok #news charliedamelio",
        description="Add a social feed",
    )
    @has_permissions(manage_channels=True)
    async def socialfeeds_add(
        self, ctx: Context, provider: str, channel: discord.TextChannel, *, target: str
    ) -> None:
        """Add a social feed"""
        if ctx.guild is None:
            return await ctx.warn("This command can only be used in a server.")
        provider = provider.strip().lower()
        if provider not in PROVIDERS:
            return await ctx.warn(f"Unknown provider. Available: {', '.join(PROVIDERS)}")
        self._ensure_scraper()
        ok, value = await PROVIDERS[provider].validate_target(target.strip())
        if not ok:
            return await ctx.warn(value)
        try:
            row = await self.bot.pool.fetchrow(
                "INSERT INTO social_feeds (guild_id, channel_id, provider, target) "
                "VALUES ($1, $2, $3, $4) RETURNING *",
                ctx.guild.id,
                channel.id,
                provider,
                value,
            )
        except asyncpg.UniqueViolationError:
            return await ctx.warn("That feed already exists.")
        except Exception:
            logger.exception("socialfeeds add failed for channel {}", channel.id)
            return await ctx.warn("Something went wrong. Try again later.")
        feed = dict(row)
        try:
            preview = await PROVIDERS[provider].fetch_preview(value)
            if preview is not None:
                content, embed = await self._render_post(feed, preview)
                await ctx.send(
                    content=content or None,
                    embed=embed,
                    allowed_mentions=discord.AllowedMentions(roles=True) if content else discord.AllowedMentions.none(),
                )
        except Exception:
            logger.exception("socialfeeds add preview failed for feed {}", feed["id"])
        await ctx.approve(f"Feed #{feed['id']} created for {channel.mention} ({provider} · `{value}`).")

    @socialfeeds.command(
        name="remove",
        example="42",
        description="Remove a feed by id",
    )
    @has_permissions(manage_channels=True)
    async def socialfeeds_remove(self, ctx: Context, feed_id: int) -> None:
        """Remove a feed by id"""
        if ctx.guild is None:
            return await ctx.warn("This command can only be used in a server.")
        result = await self.bot.pool.execute(
            "DELETE FROM social_feeds WHERE id = $1 AND guild_id = $2", feed_id, ctx.guild.id
        )
        if result.endswith("0"):
            return await ctx.warn(f"No feed #{feed_id} in this server.")
        await ctx.approve(f"Feed #{feed_id} removed.")

    @socialfeeds.command(
        name="list",
        example="",
        description="List this server's social feeds",
    )
    @has_permissions(manage_channels=True)
    async def socialfeeds_list(self, ctx: Context) -> None:
        """List this server's social feeds"""
        if ctx.guild is None:
            return await ctx.warn("This command can only be used in a server.")
        rows = await self.bot.pool.fetch(
            "SELECT * FROM social_feeds WHERE guild_id = $1 ORDER BY id", ctx.guild.id
        )
        if not rows:
            return await ctx.warn("No social feeds in this server.")
        embeds = []
        for i in range(0, len(rows), 8):
            chunk = rows[i : i + 8]
            lines = []
            for row in chunk:
                ch = ctx.guild.get_channel(row["channel_id"])
                mention = ch.mention if ch else f"#{row['channel_id']}"
                last = format_dt(row["last_item_posted_at"], "R") if row["last_item_posted_at"] else "never"
                state = "enabled" if row["enabled"] else "**paused**"
                lines.append(
                    f"**#{row['id']}** · {row['provider']} · {mention} · target `{row['target']}` · {state} · last posted {last}"
                )
            embeds.append(
                discord.Embed(
                    title="Social feeds",
                    description="\n".join(lines),
                    color=COLORS.neutral,
                ).set_footer(text=f"Page {i // 8 + 1}/{-(-len(rows) // 8)}")
            )
        await ctx.paginate(embeds)

    @socialfeeds.command(
        name="message",
        example="42 Check out this TikTok by {author}",
        description="Set a custom message for a feed",
    )
    @has_permissions(manage_channels=True)
    async def socialfeeds_message(self, ctx: Context, feed_id: int, *, text: str) -> None:
        """Set a custom message for a feed"""
        if ctx.guild is None:
            return await ctx.warn("This command can only be used in a server.")
        result = await self.bot.pool.execute(
            "UPDATE social_feeds SET message_template = $1 WHERE id = $2 AND guild_id = $3",
            text.strip(),
            feed_id,
            ctx.guild.id,
        )
        if result.endswith("0"):
            return await ctx.warn(f"No feed #{feed_id} in this server.")
        await ctx.approve(f"Feed #{feed_id}'s message updated. Placeholders: {{author}} {{url}} {{title}}.")

    @socialfeeds.command(
        name="ping",
        example="42 @updates",
        description="Set role pings for a feed",
    )
    @has_permissions(manage_channels=True)
    async def socialfeeds_ping(
        self, ctx: Context, feed_id: int, *roles: discord.Role
    ) -> None:
        """Set role pings for a feed"""
        if ctx.guild is None:
            return await ctx.warn("This command can only be used in a server.")
        if len(roles) > 3:
            return await ctx.warn("You can ping at most 3 roles per feed.")
        result = await self.bot.pool.execute(
            "UPDATE social_feeds SET ping_roles = $1 WHERE id = $2 AND guild_id = $3",
            [r.id for r in roles],
            feed_id,
            ctx.guild.id,
        )
        if result.endswith("0"):
            return await ctx.warn(f"No feed #{feed_id} in this server.")
        if not roles:
            return await ctx.approve(f"Feed #{feed_id}'s role pings cleared.")
        await ctx.approve(f"Feed #{feed_id} will now ping {', '.join(r.mention for r in roles)}.")

    @socialfeeds.command(
        name="pause",
        example="42",
        description="Pause a feed",
    )
    @has_permissions(manage_channels=True)
    async def socialfeeds_pause(self, ctx: Context, feed_id: int) -> None:
        """Pause a feed"""
        if ctx.guild is None:
            return await ctx.warn("This command can only be used in a server.")
        result = await self.bot.pool.execute(
            "UPDATE social_feeds SET enabled = FALSE WHERE id = $1 AND guild_id = $2",
            feed_id,
            ctx.guild.id,
        )
        if result.endswith("0"):
            return await ctx.warn(f"No feed #{feed_id} in this server.")
        await ctx.approve(f"Feed #{feed_id} paused.")

    @socialfeeds.command(
        name="resume",
        example="42",
        description="Resume a paused feed",
    )
    @has_permissions(manage_channels=True)
    async def socialfeeds_resume(self, ctx: Context, feed_id: int) -> None:
        """Resume a paused feed"""
        if ctx.guild is None:
            return await ctx.warn("This command can only be used in a server.")
        result = await self.bot.pool.execute(
            "UPDATE social_feeds SET enabled = TRUE WHERE id = $1 AND guild_id = $2",
            feed_id,
            ctx.guild.id,
        )
        if result.endswith("0"):
            return await ctx.warn(f"No feed #{feed_id} in this server.")
        await ctx.approve(f"Feed #{feed_id} resumed.")

    @socialfeeds.command(
        name="test",
        example="42",
        description="Preview what a feed's next post will look like",
    )
    @has_permissions(manage_channels=True)
    async def socialfeeds_test(self, ctx: Context, feed_id: int) -> None:
        """Preview what a feed's next post will look like"""
        if ctx.guild is None:
            return await ctx.warn("This command can only be used in a server.")
        feed = await self.bot.pool.fetchrow(
            "SELECT * FROM social_feeds WHERE id = $1 AND guild_id = $2", feed_id, ctx.guild.id
        )
        if not feed:
            return await ctx.warn(f"No feed #{feed_id} in this server.")
        provider = PROVIDERS.get(feed["provider"])
        if provider is None:
            return await ctx.warn(f"Unknown provider. Available: {', '.join(PROVIDERS)}")
        try:
            self._ensure_scraper()
            item = await provider.fetch_preview(feed["target"])
        except Exception:
            logger.exception("socialfeeds test failed for feed {}", feed_id)
            return await ctx.warn("That provider isn't responding right now. Try again later.")
        if not item:
            return await ctx.warn(f"No recent post found for `{feed['target']}`.")
        feed = dict(feed)
        content, embed = await self._render_post(feed, item)
        header = discord.Embed(
            title=f"Preview for feed #{feed_id} — NOT posted to #{feed['channel_id']}",
            color=COLORS.neutral,
        )
        await ctx.send(embed=header)
        await ctx.send(
            content=content or None,
            embed=embed,
            allowed_mentions=discord.AllowedMentions(roles=True) if content else discord.AllowedMentions.none(),
        )


async def setup(bot) -> None:
    await bot.add_cog(SocialFeeds(bot))
