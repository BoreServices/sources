from __future__ import annotations

import asyncio
import io
import shutil
import subprocess
from datetime import datetime, timezone
from typing import Optional

import aiohttp
import discord
from discord.ext import commands
from discord.ext.commands import BucketType, cooldown
from discord.utils import format_dt
from loguru import logger

from base.config import COLORS
from base.context import Context
from base.managers.tiktok import TikTokScraper

_MAX_REPOST_BYTES = 24 * 1024 * 1024


class TikTokService:
    """TikTok command mixin. The owning Integration cog supplies self.bot."""

    _tiktok: TikTokScraper | None = None

    async def cog_load(self) -> None:
        # Don't capture bot.http._HTTPClient__session here: at cog_load time
        # (setup_hook, before login) it's still discord's MISSING sentinel.
        # _tiktok_scraper() grabs it lazily on first use, once login has created it.
        self._tiktok = None
        await super().cog_load()

    async def cog_unload(self) -> None:
        await super().cog_unload()
        self._tiktok = None

    def _tiktok_scraper(self) -> Optional[TikTokScraper]:
        if self._tiktok is None:
            session = self.bot.http._HTTPClient__session
            if not isinstance(session, aiohttp.ClientSession):
                logger.warning("TikTok scraper not initialised (shared session not ready)")
                return None
            self._tiktok = TikTokScraper(session)
        return self._tiktok

    def _user_embed(self, profile: dict) -> discord.Embed:
        username = profile.get("username", "")
        embed = discord.Embed(
            title=profile.get("nickname") or f"@{username}",
            url=f"https://www.tiktok.com/@{username}",
            description=(profile.get("signature") or "")[:200] or None,
            color=COLORS.neutral,
        )
        if profile.get("avatar_url"):
            embed.set_thumbnail(url=profile["avatar_url"])
        embed.add_field(name="Followers", value=str(profile.get("follower_count", 0)), inline=True)
        embed.add_field(name="Following", value=str(profile.get("following_count", 0)), inline=True)
        embed.add_field(name="Hearts", value=str(profile.get("heart_count", 0)), inline=True)
        embed.add_field(name="Videos", value=str(profile.get("video_count", 0)), inline=True)
        embed.add_field(name="Verified", value="Yes" if profile.get("verified") else "No", inline=True)
        embed.set_footer(text=f"tiktok.com/@{username}")
        return embed

    def _video_embeds(self, videos: list[dict]) -> list[discord.Embed]:
        embeds: list[discord.Embed] = []
        for video in videos[:15]:
            desc = video.get("description") or ""
            embed = discord.Embed(
                title=desc[:80] or "(no caption)",
                url=video.get("url"),
                description=desc[:300] or None,
                color=COLORS.neutral,
            )
            embed.set_image(url=video["cover_url"])
            stats = video.get("stats") or {}
            embed.set_footer(
                text=f"@{video.get('author_username', '')} · ♥ {stats.get('likes', 0)} · ▶ {stats.get('plays', 0)}"
            )
            embeds.append(embed)
        return embeds

    @commands.group(
        name="tiktok",
        aliases=["tok"],
        invoke_without_command=True,
        description="Look up TikTok users, videos, and tags",
    )
    async def tiktok(self, ctx: Context) -> None:
        """Look up TikTok users, videos, and tags"""
        await ctx.send_help(ctx.command)

    @tiktok.command(
        name="user",
        aliases=["profile"],
        example="charliedamelio",
        description="View a TikTok user's profile",
    )
    @cooldown(1, 5, BucketType.user)
    async def tiktok_user(self, ctx: Context, *, username: str) -> None:
        """View a TikTok user's profile"""
        username = username.strip().lstrip("@")
        try:
            scraper = self._tiktok_scraper()
            if scraper is None:
                return await ctx.warn("TikTok is not responding. Try again later.")
            profile = await scraper.resolve_user(username)
            if not profile:
                return await ctx.warn(f"No TikTok user found for `{username}`.")
            await ctx.send(embed=self._user_embed(profile))
        except Exception:
            logger.exception("tiktok user failed for {!r}", username)
            await ctx.warn("TikTok isn't responding right now. Try again later.")

    @tiktok.command(
        name="posts",
        aliases=["videos"],
        example="charliedamelio",
        description="View a user's recent videos",
    )
    @cooldown(1, 5, BucketType.user)
    async def tiktok_posts(self, ctx: Context, *, username: str) -> None:
        """View a user's recent videos"""
        username = username.strip().lstrip("@")
        try:
            scraper = self._tiktok_scraper()
            if scraper is None:
                return await ctx.warn("TikTok is not responding. Try again later.")
            videos = await scraper.user_posts(username, 15)
            if not videos:
                return await ctx.warn(
                    f"No videos found for `{username}`. The user may be private or TikTok may have changed their markup."
                )
            await ctx.paginate(self._video_embeds(videos))
        except Exception:
            logger.exception("tiktok posts failed for {!r}", username)
            await ctx.warn("TikTok isn't responding right now. Try again later.")

    @tiktok.command(
        name="video",
        example="https://www.tiktok.com/@user/video/...",
        description="View details about a TikTok video",
    )
    @cooldown(1, 5, BucketType.user)
    async def tiktok_video(self, ctx: Context, *, url: str) -> None:
        """View details about a TikTok video"""
        url = url.strip()
        try:
            scraper = self._tiktok_scraper()
            if scraper is None:
                return await ctx.warn("TikTok is not responding. Try again later.")
            video = await scraper.video_detail(url)
            if not video:
                return await ctx.warn("No TikTok video found for that URL.")
            desc = video.get("description") or ""
            stats = video.get("stats") or {}
            posted = format_dt(datetime.fromtimestamp(video["created_at"], tz=timezone.utc), style="R") if video.get("created_at") else "Unknown"
            embed = discord.Embed(
                title=desc[:80] or "(no caption)",
                url=video.get("url"),
                description=desc[:500] or None,
                color=COLORS.neutral,
            )
            embed.set_image(url=video["cover_url"])
            embed.add_field(name="Author", value=f"@{video.get('author_username', '')}", inline=True)
            embed.add_field(name="Duration", value=f"{video.get('duration_seconds', 0)}s", inline=True)
            embed.add_field(name="Plays", value=str(stats.get("plays", 0)), inline=True)
            embed.add_field(name="Likes", value=str(stats.get("likes", 0)), inline=True)
            embed.add_field(name="Comments", value=str(stats.get("comments", 0)), inline=True)
            embed.add_field(name="Shares", value=str(stats.get("shares", 0)), inline=True)
            embed.add_field(name="Music", value=video.get("music_title") or "None", inline=True)
            embed.add_field(name="Posted", value=posted, inline=True)
            await ctx.send(embed=embed)
        except Exception:
            logger.exception("tiktok video failed for {!r}", url)
            await ctx.warn("TikTok isn't responding right now. Try again later.")

    @tiktok.command(
        name="hashtag",
        aliases=["tag"],
        example="fyp",
        description="View videos tagged with a hashtag",
    )
    @cooldown(1, 5, BucketType.user)
    async def tiktok_hashtag(self, ctx: Context, *, tag: str) -> None:
        """View videos tagged with a hashtag"""
        tag = tag.strip().lstrip("#")
        try:
            scraper = self._tiktok_scraper()
            if scraper is None:
                return await ctx.warn("TikTok is not responding. Try again later.")
            videos = await scraper.hashtag_videos(tag, 15)
            if not videos:
                return await ctx.warn(
                    "No videos found. TikTok doesn't expose hashtag pages reliably to bots — try `,tiktok video <url>` on a specific video instead."
                )
            await ctx.paginate(self._video_embeds(videos))
        except Exception:
            logger.exception("tiktok hashtag failed for {!r}", tag)
            await ctx.warn("TikTok isn't responding right now. Try again later.")

    @tiktok.command(
        name="trending",
        example="",
        description="View currently trending TikTok videos",
    )
    @cooldown(1, 15, BucketType.user)
    async def tiktok_trending(self, ctx: Context) -> None:
        """View currently trending TikTok videos"""
        try:
            scraper = self._tiktok_scraper()
            if scraper is None:
                return await ctx.warn("TikTok is not responding. Try again later.")
            videos = await scraper.trending()
            if not videos:
                return await ctx.warn(
                    "Trending is not currently available. TikTok blocks automated requests to their trending API."
                )
            await ctx.paginate(self._video_embeds(videos))
        except Exception:
            logger.exception("tiktok trending failed")
            await ctx.warn("TikTok isn't responding right now. Try again later.")

    @tiktok.command(
        name="comments",
        example="https://www.tiktok.com/@user/video/...",
        description="View comments on a TikTok video",
    )
    @cooldown(1, 5, BucketType.user)
    async def tiktok_comments(self, ctx: Context, *, url: str) -> None:
        """View comments on a TikTok video"""
        url = url.strip()
        try:
            scraper = self._tiktok_scraper()
            if scraper is None:
                return await ctx.warn("TikTok is not responding. Try again later.")
            comments = await scraper.comments(url)
            if not comments:
                return await ctx.warn(
                    "No comments available. TikTok only embeds the top ~20 comments in the page HTML, and often serves an empty list to bots."
                )
            lines = []
            for comment in comments[:10]:
                lines.append(f"**@{comment.get('author_username', 'unknown')}** · ♥ {comment.get('likes', 0)}\n> {(comment.get('text') or '')[:200]}")
            embed = discord.Embed(
                title=f"Comments ({len(comments)})",
                description="\n".join(lines)[:4000],
                color=COLORS.neutral,
            )
            await ctx.send(embed=embed)
        except Exception:
            logger.exception("tiktok comments failed for {!r}", url)
            await ctx.warn("TikTok isn't responding right now. Try again later.")

    @tiktok.command(
        name="search",
        example="dance",
        description="Search TikTok users",
    )
    @cooldown(1, 10, BucketType.user)
    async def tiktok_search(self, ctx: Context, *, query: str) -> None:
        """Search TikTok users"""
        query = query.strip()
        try:
            scraper = self._tiktok_scraper()
            if scraper is None:
                return await ctx.warn("TikTok is not responding. Try again later.")
            users = await scraper.search_users(query)
            if not users:
                return await ctx.warn(
                    f"No TikTok users found for `{query}`. Try `,tiktok user <username>` if you know the exact username."
                )
            await ctx.paginate([self._user_embed(u) for u in users])
        except Exception:
            logger.exception("tiktok search failed for {!r}", query)
            await ctx.warn("TikTok isn't responding right now. Try again later.")

    @tiktok.command(
        name="repost",
        example="https://www.tiktok.com/@user/video/...",
        description="Download and repost a TikTok video",
    )
    @cooldown(1, 30, BucketType.user)
    async def tiktok_repost(self, ctx: Context, *, url: str) -> None:
        """Download and repost a TikTok video"""
        url = url.strip()
        if "tiktok.com" not in url and "vm.tiktok.com" not in url:
            return await ctx.warn("That doesn't look like a TikTok URL.")
        try:
            scraper = self._tiktok_scraper()
            if scraper is None:
                return await ctx.warn("TikTok is not responding. Try again later.")
            data: bytes | None = None
            video = await scraper.video_detail(url)
            video_id = video["id"] if video else "video"
            if video and video.get("play_url"):
                try:
                    session = self.bot.http._HTTPClient__session
                    async with session.get(video["play_url"], timeout=aiohttp.ClientTimeout(total=30)) as response:
                        if response.status == 200:
                            chunks: list[bytes] = []
                            total = 0
                            async for chunk in response.content.iter_chunked(64 * 1024):
                                total += len(chunk)
                                if total > _MAX_REPOST_BYTES:
                                    return await ctx.warn("That video is over 24 MB — I can't repost it.")
                                chunks.append(chunk)
                            data = b"".join(chunks) or None
                except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                    logger.warning("tiktok repost: play_url download failed: {}", exc)
                    data = None
            if not data:
                ytdlp = shutil.which("yt-dlp")
                if ytdlp:
                    try:
                        result = await asyncio.to_thread(
                            lambda: subprocess.run(
                                [ytdlp, "-f", "mp4", "-o", "-", url],
                                capture_output=True,
                                timeout=60,
                            )
                        )
                        if result.stdout:
                            if len(result.stdout) > _MAX_REPOST_BYTES:
                                return await ctx.warn("That video is over 24 MB — I can't repost it.")
                            data = result.stdout
                    except (subprocess.SubprocessError, OSError) as exc:
                        logger.warning("tiktok repost: yt-dlp failed: {}", exc)
                        data = None
            if not data:
                return await ctx.warn("Couldn't download that video. It may be region-locked, private, or over 24 MB.")
            if len(data) > _MAX_REPOST_BYTES:
                return await ctx.warn("That video is over 24 MB — I can't repost it.")
            desc = (video.get("description") or "")[:200] if video else ""
            embed = discord.Embed(
                title=desc or "TikTok video",
                url=video.get("url") if video else url,
                color=COLORS.neutral,
            )
            if video and video.get("cover_url"):
                embed.set_image(url=video["cover_url"])
            if video:
                embed.set_footer(text=f"@{video.get('author_username', '')}")
            await ctx.send(embed=embed, file=discord.File(io.BytesIO(data), filename=f"tiktok_{video_id}.mp4"))
        except Exception:
            logger.exception("tiktok repost failed for {!r}", url)
            await ctx.warn("TikTok isn't responding right now. Try again later.")
