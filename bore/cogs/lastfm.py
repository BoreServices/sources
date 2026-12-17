from __future__ import annotations

import asyncio
import html
import io
import os
import random
import re
import subprocess
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional
from urllib.parse import quote, quote_plus, urlparse

import aiohttp
import discord
from discord import Embed, Message
from discord.ext import commands
from discord.ext.commands import BucketType, Command, cooldown
from discord.utils import escape_markdown, format_dt
from loguru import logger

from base.config import COLORS, CONFIG
from base.context import Context
from base.managers.EmbedBuilder import EmbedBuilder, EmbedScript
from base.managers.predicates import has_permissions
from base.managers.types import CogMeta

LASTFM_API = "https://ws.audioscrobbler.com/2.0/"
ITUNES_API = "https://itunes.apple.com/search"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS lastfm_users (
    user_id BIGINT PRIMARY KEY,
    username TEXT NOT NULL,
    mode TEXT NOT NULL DEFAULT 'default',
    color INT NOT NULL DEFAULT 0x2F3136,
    custom_upvote TEXT,
    custom_downvote TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS lastfm_scrobbles (
    user_id BIGINT NOT NULL,
    artist TEXT NOT NULL,
    track TEXT NOT NULL,
    album TEXT,
    playcount INT NOT NULL DEFAULT 0,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (user_id, artist, track)
);
CREATE INDEX IF NOT EXISTS lastfm_scrobbles_artist ON lastfm_scrobbles(artist);
CREATE INDEX IF NOT EXISTS lastfm_scrobbles_album ON lastfm_scrobbles(artist, album);

CREATE TABLE IF NOT EXISTS lastfm_artists (
    user_id BIGINT NOT NULL,
    artist TEXT NOT NULL,
    playcount INT NOT NULL DEFAULT 0,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (user_id, artist)
);
CREATE INDEX IF NOT EXISTS lastfm_artists_artist ON lastfm_artists(artist);

CREATE TABLE IF NOT EXISTS lastfm_albums (
    user_id BIGINT NOT NULL,
    artist TEXT NOT NULL,
    album TEXT NOT NULL,
    playcount INT NOT NULL DEFAULT 0,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (user_id, artist, album)
);

CREATE TABLE IF NOT EXISTS lastfm_custom_commands (
    guild_id BIGINT NOT NULL,
    user_id BIGINT NOT NULL,
    command TEXT NOT NULL,
    public BOOL NOT NULL DEFAULT FALSE,
    PRIMARY KEY (guild_id, user_id)
);
CREATE INDEX IF NOT EXISTS lastfm_custom_commands_cmd ON lastfm_custom_commands(guild_id, command);

CREATE TABLE IF NOT EXISTS lastfm_custom_command_blacklist (
    guild_id BIGINT NOT NULL,
    user_id BIGINT NOT NULL,
    PRIMARY KEY (guild_id, user_id)
);

CREATE TABLE IF NOT EXISTS lastfm_react (
    guild_id BIGINT PRIMARY KEY,
    upvote TEXT NOT NULL,
    downvote TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS lastfm_hides (
    guild_id BIGINT NOT NULL,
    user_id BIGINT NOT NULL,
    PRIMARY KEY (guild_id, user_id)
);

CREATE TABLE IF NOT EXISTS lastfm_collages (
    user_id BIGINT NOT NULL,
    period TEXT NOT NULL,
    size TEXT NOT NULL,
    url TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (user_id, period, size)
);
CREATE INDEX IF NOT EXISTS lastfm_collages_age ON lastfm_collages(created_at);

CREATE TABLE IF NOT EXISTS lastfm_custom_artwork (
    artist TEXT NOT NULL,
    album TEXT NOT NULL,
    url TEXT NOT NULL,
    submitter_id BIGINT NOT NULL,
    votes INT NOT NULL DEFAULT 0,
    PRIMARY KEY (artist, album)
);
"""

_PERIODS = {
    "7d": "7day",
    "week": "7day",
    "7day": "7day",
    "1m": "1month",
    "month": "1month",
    "1month": "1month",
    "3m": "3month",
    "quarter": "3month",
    "3month": "3month",
    "6m": "6month",
    "half": "6month",
    "6month": "6month",
    "1y": "12month",
    "year": "12month",
    "12month": "12month",
    "all": "overall",
    "overall": "overall",
}
_PERIOD_LABELS = {
    "7day": "the last 7 days",
    "1month": "the last month",
    "3month": "the last 3 months",
    "6month": "the last 6 months",
    "12month": "the last year",
    "overall": "all time",
}
_SIZE_RE = re.compile(r"^(\d{1,2})x(\d{1,2})$", re.IGNORECASE)
_TRACK_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
_COVER_SIZE = 300


class Lastfm(CogMeta):
    def __init__(self, bot) -> None:
        super().__init__(bot)
        lastfm_config = getattr(CONFIG, "LASTFM", None)
        configured = getattr(lastfm_config, "API_KEY", "") or os.environ.get(
            "LASTFM_API_KEY", ""
        )
        self._lfm_key: str = configured.strip()
        self._lfm_sem = asyncio.Semaphore(5)
        self._lfm_custom_commands: dict[str, Command] = {}
        self._lfm_task: Optional[asyncio.Task] = None
        self._lfm_collage_dir = Path(__file__).resolve().parent.parent / "cache" / "lastfm_collages"

    async def cog_load(self) -> None:
        await self.bot.pool.execute(_SCHEMA)
        await self.bot.pool.execute(
            """
            DO $$
            BEGIN
                IF to_regclass('lastfm') IS NOT NULL THEN
                    INSERT INTO lastfm_users (user_id, username)
                    SELECT user_id, username FROM lastfm
                    WHERE user_id IS NOT NULL AND username IS NOT NULL
                    ON CONFLICT (user_id) DO NOTHING;
                END IF;
                IF to_regclass('lastfm_reactions') IS NOT NULL THEN
                    INSERT INTO lastfm_react (guild_id, upvote, downvote)
                    SELECT guild_id, upvote, downvote FROM lastfm_reactions
                    WHERE upvote IS NOT NULL AND downvote IS NOT NULL
                    ON CONFLICT (guild_id) DO NOTHING;
                END IF;
            END $$;
            """
        )
        self._lfm_collage_dir.mkdir(parents=True, exist_ok=True)
        self._lfm_task = asyncio.create_task(self._lfm_restore_custom_commands())

    async def _lfm_restore_custom_commands(self) -> None:
        if not self.bot.is_ready():
            await self.bot.wait_until_ready()
        await self._lfm_sync_custom_commands()

    async def cog_unload(self) -> None:
        if self._lfm_task is not None:
            self._lfm_task.cancel()
            self._lfm_task = None
        for name in list(self._lfm_custom_commands):
            command = self._lfm_custom_commands.pop(name, None)
            if command is not None:
                self.bot.remove_command(name)

    async def cog_check(self, ctx: Context) -> bool:
        return await self._lfm_require_key(ctx)

    async def _lfm_require_key(self, ctx: Context) -> bool:
        if self._lfm_key:
            return True
        await ctx.warn("Last.fm is not configured on this bot.")
        return False

    @property
    def _lfm_session(self) -> aiohttp.ClientSession:
        return self.bot.http._HTTPClient__session

    async def _lfm_get_json(
        self,
        url: str,
        *,
        params: Optional[dict[str, Any]] = None,
        headers: Optional[dict[str, str]] = None,
    ) -> Optional[Any]:
        try:
            async with self._lfm_session.get(
                url,
                params=params,
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=20),
            ) as response:
                if response.status != 200:
                    logger.warning(
                        "Last.fm HTTP {} from {}",
                        response.status,
                        urlparse(url).netloc,
                    )
                    return None
                return await response.json(content_type=None)
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as error:
            logger.warning("Last.fm request failed for {}: {}", urlparse(url).netloc, error)
            return None

    async def _lfm_call(self, method: str, **params: Any) -> Optional[dict[str, Any]]:
        payload = {
            "method": method,
            "api_key": self._lfm_key,
            "format": "json",
            **{key: value for key, value in params.items() if value is not None},
        }
        async with self._lfm_sem:
            await asyncio.sleep(0.2)
            data = await self._lfm_get_json(LASTFM_API, params=payload)
        if not isinstance(data, dict):
            return None
        if "error" in data:
            logger.warning(
                "Last.fm error {} for {}: {}",
                data.get("error"),
                method,
                data.get("message"),
            )
            return None
        return data

    async def _lfm_get_user(
        self,
        ctx: Context,
        member: Optional[discord.abc.User] = None,
        *,
        required: bool = True,
    ) -> Optional[tuple[int, Optional[str]]]:
        target = member or ctx.author
        username = await self.bot.pool.fetchval(
            "SELECT username FROM lastfm_users WHERE user_id = $1",
            target.id,
        )
        if username:
            return target.id, username
        if required:
            await ctx.warn(
                f"{target.mention} hasn't set their Last.fm username. Use `{ctx.clean_prefix}lastfm login`."
            )
            return None
        return target.id, None

    async def _lfm_now_playing(self, username: str) -> Optional[dict[str, Any]]:
        data = await self._lfm_call(
            "user.getRecentTracks",
            user=username,
            limit=1,
            extended=1,
        )
        tracks = self._lfm_tracks((data or {}).get("recenttracks", {}).get("track"))
        return tracks[0] if tracks else None

    async def _lfm_track_playcount(
        self,
        username: str,
        artist: str,
        track: str,
    ) -> Optional[int]:
        data = await self._lfm_call(
            "track.getInfo",
            user=username,
            artist=artist,
            track=track,
            autocorrect=1,
        )
        if not data:
            return None
        value = (data.get("track") or {}).get("userplaycount")
        try:
            return int(value)
        except (TypeError, ValueError):
            return None

    def _lfm_track_artist(self, track: dict[str, Any]) -> str:
        artist = track.get("artist")
        if isinstance(artist, dict):
            return str(artist.get("name") or artist.get("#text") or "")
        return str(artist or "")

    def _lfm_track_album(self, track: dict[str, Any]) -> Optional[str]:
        album = track.get("album")
        if isinstance(album, dict):
            name = album.get("name") or album.get("#text")
            return str(name) if name else None
        return str(album) if album else None

    def _lfm_track_name(self, track: dict[str, Any]) -> str:
        return str(track.get("name") or track.get("title") or "Unknown track")

    def _lfm_track_url(self, track: dict[str, Any]) -> str:
        url = track.get("url")
        if url:
            return str(url)
        artist = quote(self._lfm_track_artist(track), safe="")
        name = quote(self._lfm_track_name(track), safe="")
        return f"https://www.last.fm/music/{artist}/_/{name}"

    def _lfm_artist_url(self, artist: str) -> str:
        return f"https://www.last.fm/music/{quote(artist, safe='')}"

    def _lfm_user_url(self, username: str) -> str:
        return f"https://www.last.fm/user/{quote(username, safe='')}"

    def _lfm_album_url(self, artist: str, album: str) -> str:
        return (
            f"https://www.last.fm/music/{quote(artist, safe='')}/"
            f"{quote(album, safe='')}"
        )

    def _lfm_image(self, item: dict[str, Any]) -> Optional[str]:
        images = item.get("image") or []
        if isinstance(images, dict):
            images = [images]
        for image in reversed(images):
            if not isinstance(image, dict):
                continue
            url = image.get("#text")
            if url and "2a96cbd8b46e442fc41c2b86b821562f" not in url:
                return str(url)
        return None

    def _lfm_format_track(self, track: dict[str, Any]) -> str:
        name = escape_markdown(self._lfm_track_name(track))
        artist = escape_markdown(self._lfm_track_artist(track) or "Unknown artist")
        return f"[**{name}**]({self._lfm_track_url(track)}) by **{artist}**"

    def _lfm_tracks(self, value: Any) -> list[dict[str, Any]]:
        if isinstance(value, dict):
            return [value]
        if isinstance(value, list):
            return [track for track in value if isinstance(track, dict)]
        return []

    async def _lfm_update_library(self, user_id: int, username: str) -> Optional[tuple[int, int, int]]:
        tracks_data, artists_data, albums_data = await asyncio.gather(
            self._lfm_call(
                "user.getTopTracks",
                user=username,
                period="overall",
                limit=1000,
                extended=1,
            ),
            self._lfm_call(
                "user.getTopArtists",
                user=username,
                period="overall",
                limit=1000,
            ),
            self._lfm_call(
                "user.getTopAlbums",
                user=username,
                period="overall",
                limit=1000,
            ),
        )
        if not tracks_data or not artists_data or not albums_data:
            return None

        track_rows: list[tuple[int, str, str, Optional[str], int]] = []
        for item in self._lfm_tracks((tracks_data.get("toptracks") or {}).get("track")):
            artist = self._lfm_track_artist(item)
            name = str(item.get("name") or "")
            if not artist or not name:
                continue
            album = self._lfm_track_album(item)
            playcount = int(item.get("playcount") or 0)
            track_rows.append((user_id, artist, name, album, playcount))

        artist_rows: list[tuple[int, str, int]] = []
        for item in self._lfm_tracks((artists_data.get("topartists") or {}).get("artist")):
            name = str(item.get("name") or "")
            if not name:
                continue
            artist_rows.append((user_id, name, int(item.get("playcount") or 0)))

        album_rows: list[tuple[int, str, str, int]] = []
        for item in self._lfm_tracks((albums_data.get("topalbums") or {}).get("album")):
            artist = self._lfm_track_artist(item)
            name = str(item.get("name") or "")
            if not artist or not name:
                continue
            album_rows.append((user_id, artist, name, int(item.get("playcount") or 0)))

        if track_rows:
            await self.bot.pool.executemany(
                """
                INSERT INTO lastfm_scrobbles
                    (user_id, artist, track, album, playcount, updated_at)
                VALUES ($1, $2, $3, $4, $5, NOW())
                ON CONFLICT (user_id, artist, track)
                DO UPDATE SET
                    album = EXCLUDED.album,
                    playcount = EXCLUDED.playcount,
                    updated_at = NOW()
                """,
                track_rows,
            )
        if artist_rows:
            await self.bot.pool.executemany(
                """
                INSERT INTO lastfm_artists (user_id, artist, playcount, updated_at)
                VALUES ($1, $2, $3, NOW())
                ON CONFLICT (user_id, artist)
                DO UPDATE SET
                    playcount = EXCLUDED.playcount,
                    updated_at = NOW()
                """,
                artist_rows,
            )
        if album_rows:
            await self.bot.pool.executemany(
                """
                INSERT INTO lastfm_albums (user_id, artist, album, playcount, updated_at)
                VALUES ($1, $2, $3, $4, NOW())
                ON CONFLICT (user_id, artist, album)
                DO UPDATE SET
                    playcount = EXCLUDED.playcount,
                    updated_at = NOW()
                """,
                album_rows,
            )

        return len(track_rows), len(artist_rows), len(album_rows)

    async def _lfm_crowns(self, guild_id: int, artist: Optional[str] = None) -> list[dict[str, Any]]:
        guild = self.bot.get_guild(guild_id)
        if guild is None or not guild.members:
            return []
        member_ids = [member.id for member in guild.members]
        if artist:
            rows = await self.bot.pool.fetch(
                """
                SELECT DISTINCT ON (LOWER(artist))
                    user_id, artist, playcount
                FROM lastfm_artists
                WHERE user_id = ANY($1::bigint[])
                  AND playcount > 0
                  AND LOWER(artist) = LOWER($2)
                ORDER BY LOWER(artist), playcount DESC
                """,
                member_ids,
                artist,
            )
        else:
            rows = await self.bot.pool.fetch(
                """
                SELECT DISTINCT ON (LOWER(artist))
                    user_id, artist, playcount
                FROM lastfm_artists
                WHERE user_id = ANY($1::bigint[])
                  AND playcount > 0
                ORDER BY LOWER(artist), playcount DESC
                """,
                member_ids,
            )
        return [dict(row) for row in rows]

    def _lfm_parse_period(self, period: Optional[str]) -> str:
        if not period:
            return "overall"
        return _PERIODS.get(period.strip().lower(), "overall")

    def _lfm_is_period(self, value: Optional[str]) -> bool:
        if not value:
            return False
        return value.strip().lower() in _PERIODS

    def _lfm_parse_collage_size(self, size: Optional[str]) -> tuple[int, int]:
        match = _SIZE_RE.match((size or "").strip())
        if not match:
            return 3, 3
        rows = min(10, max(2, int(match.group(1))))
        cols = min(10, max(2, int(match.group(2))))
        return rows, cols

    def _lfm_valid_size(self, size: Optional[str]) -> bool:
        return bool(size and _SIZE_RE.match(size.strip()))

    async def _lfm_member_period(
        self,
        ctx: Context,
        member: Optional[str],
        period: str,
    ) -> tuple[Optional[discord.Member], str]:
        candidate = (member or "").strip()
        if not candidate:
            return ctx.author, self._lfm_parse_period(period)
        if self._lfm_is_period(candidate) and self._lfm_parse_period(period) == "overall":
            return ctx.author, self._lfm_parse_period(candidate)
        try:
            resolved = await commands.MemberConverter().convert(ctx, candidate)
        except commands.MemberNotFound:
            if self._lfm_is_period(candidate):
                return ctx.author, self._lfm_parse_period(candidate)
            return None, self._lfm_parse_period(period)
        return resolved, self._lfm_parse_period(period)

    async def _lfm_member_text(
        self,
        ctx: Context,
        member: Optional[str],
        text: str,
    ) -> tuple[Optional[discord.Member], str]:
        candidate = (member or "").strip()
        if not candidate:
            return ctx.author, text.strip()
        try:
            resolved = await commands.MemberConverter().convert(ctx, candidate)
        except commands.MemberNotFound:
            combined = f"{candidate} {text}".strip()
            return ctx.author, combined
        return resolved, text.strip()

    def _lfm_split_pair(self, value: str) -> tuple[str, str]:
        value = value.strip()
        for separator in (" - ", " | ", " -- "):
            if separator in value:
                first, second = value.split(separator, 1)
                return first.strip(), second.strip()
        parts = value.split(" ", 1)
        if len(parts) == 2:
            return parts[0].strip(), parts[1].strip()
        return value, ""

    async def _lfm_add_reactions(
        self,
        message: Message,
        user_id: int,
        guild_id: Optional[int],
    ) -> None:
        row = await self.bot.pool.fetchrow(
            "SELECT custom_upvote, custom_downvote FROM lastfm_users WHERE user_id = $1",
            user_id,
        )
        upvote = row["custom_upvote"] if row else None
        downvote = row["custom_downvote"] if row else None
        if not upvote or not downvote:
            if guild_id is not None:
                guild_row = await self.bot.pool.fetchrow(
                    "SELECT upvote, downvote FROM lastfm_react WHERE guild_id = $1",
                    guild_id,
                )
                upvote = guild_row["upvote"] if guild_row else None
                downvote = guild_row["downvote"] if guild_row else None
        upvote = upvote or "\N{THUMBS UP SIGN}"
        downvote = downvote or "\N{THUMBS DOWN SIGN}"
        for reaction in (upvote, downvote):
            try:
                await message.add_reaction(reaction)
            except discord.HTTPException:
                logger.warning("Could not add Last.fm reaction {}", reaction)

    async def _lfm_custom_artwork(self, artist: str, album: str) -> Optional[str]:
        return await self.bot.pool.fetchval(
            """
            SELECT url FROM lastfm_custom_artwork
            WHERE LOWER(artist) = LOWER($1)
              AND LOWER(album) = LOWER($2)
              AND votes >= 5
            """,
            artist,
            album,
        )

    def _lfm_render_script(
        self,
        script: str,
        track: dict[str, Any],
        username: str,
        playcount: Optional[int],
        image: Optional[str],
    ) -> str:
        artist = self._lfm_track_artist(track)
        album = self._lfm_track_album(track) or ""
        values = {
            "{track}": self._lfm_track_name(track),
            "{artist}": artist,
            "{album}": album,
            "{track.url}": self._lfm_track_url(track),
            "{artist.url}": self._lfm_artist_url(artist),
            "{album.url}": self._lfm_album_url(artist, album) if album else "",
            "{image}": image or "",
            "{playcount}": f"{playcount:,}" if playcount is not None else "0",
            "{username}": username,
        }
        for placeholder, value in values.items():
            script = script.replace(placeholder, value)
        return script

    async def _lfm_send_nowplaying(
        self,
        ctx: Context,
        target: discord.abc.User,
    ) -> Optional[Message]:
        account = await self._lfm_get_user(ctx, target)
        if account is None:
            return None
        user_id, username = account
        if username is None:
            return None
        track = await self._lfm_now_playing(username)
        if track is None:
            return await ctx.warn(f"**{target.display_name}** isn't playing anything.")

        row = await self.bot.pool.fetchrow(
            """
            SELECT mode, color, custom_upvote, custom_downvote
            FROM lastfm_users WHERE user_id = $1
            """,
            user_id,
        )
        artist = self._lfm_track_artist(track)
        album = self._lfm_track_album(track)
        playcount = await self._lfm_track_playcount(username, artist, self._lfm_track_name(track))
        image = await self._lfm_custom_artwork(artist, album) if album else None
        image = image or self._lfm_image(track)
        attr = track.get("@attr") or {}
        is_playing = str(attr.get("nowplaying", "")).lower() == "true"

        mode = row["mode"] if row else "default"
        message = None
        if isinstance(mode, str) and mode.startswith("{embed}"):
            try:
                script = self._lfm_render_script(mode, track, username, playcount, image)
                processed = EmbedBuilder.embed_replacement(target, script)
                content, embed, view = await EmbedBuilder.to_object(processed)
                if content or embed:
                    message = await ctx.send(
                        content=content,
                        embed=embed,
                        view=view if content or embed else None,
                    )
            except Exception as error:
                logger.warning("Last.fm custom embed failed for {}: {}", user_id, error)

        if message is None:
            embed = Embed(
                color=discord.Color(row["color"] if row else COLORS.neutral),
                title=self._lfm_track_name(track),
                url=self._lfm_track_url(track),
            )
            embed.set_author(
                name="Now playing" if is_playing else "Last played",
                icon_url=target.display_avatar.url,
            )
            album_value = (
                f"[**{escape_markdown(album)}**]({self._lfm_album_url(artist, album)})"
                if album
                else "Unknown album"
            )
            embed.description = (
                f"by [**{escape_markdown(artist or 'Unknown artist')}**]"
                f"({self._lfm_artist_url(artist)})"
            )
            embed.add_field(name="Album", value=album_value, inline=True)
            embed.add_field(
                name="Scrobbles",
                value=f"**{playcount:,}**" if playcount is not None else "Unknown",
                inline=True,
            )
            date = track.get("date") or {}
            if not is_playing and date.get("uts"):
                try:
                    played_at = datetime.fromtimestamp(int(date["uts"]), timezone.utc)
                except (TypeError, ValueError):
                    played_at = None
                if played_at is not None:
                    embed.add_field(
                        name="Last played",
                        value=format_dt(played_at, style="R"),
                        inline=True,
                    )
            if image:
                embed.set_thumbnail(url=image)
            embed.set_footer(text=f"Last.fm • {username}")
            message = await ctx.send(embed=embed)

        await self._lfm_add_reactions(message, user_id, ctx.guild.id if ctx.guild else None)
        return message

    @commands.command(
        name="nowplaying",
        aliases=["np", "now"],
        example="@voby",
        description="Show a member's current Last.fm track",
    )
    async def nowplaying(self, ctx: Context, member: discord.Member = None) -> None:
        """Show a member's current Last.fm track"""
        await self._lfm_send_nowplaying(ctx, member or ctx.author)

    @commands.group(
        name="lastfm",
        aliases=["lf", "lfm", "fm"],
        invoke_without_command=True,
        example="topartists @voby 7d",
        description="Interact with Last.fm",
    )
    async def lastfm(self, ctx: Context) -> None:
        """Interact with Last.fm"""
        await ctx.send_help(ctx.command)

    @lastfm.command(
        name="login",
        aliases=["set", "link", "connect"],
        example="voby",
        description="Link a Last.fm username to your Discord account",
    )
    @cooldown(1, 10, BucketType.user)
    async def lastfm_login(self, ctx: Context, username: str = None) -> None:
        """Link a Last.fm username to your Discord account"""
        if not username:
            await ctx.send(
                embed=Embed(
                    color=COLORS.neutral,
                    description="What is your **Last.fm** username?",
                )
            )
            try:
                response = await self.bot.wait_for(
                    "message",
                    check=lambda message: message.author == ctx.author
                    and message.channel == ctx.channel,
                    timeout=60,
                )
            except asyncio.TimeoutError:
                return await ctx.warn("You took too long to provide a **Last.fm** username.")
            username = response.content.strip()

        data = await self._lfm_call("user.getInfo", user=username)
        profile = (data or {}).get("user")
        if not profile or not profile.get("name"):
            return await ctx.warn(f"**No** Last.fm user was found for `{username}`.")

        canonical = str(profile["name"])
        await self.bot.pool.execute(
            """
            INSERT INTO lastfm_users (user_id, username)
            VALUES ($1, $2)
            ON CONFLICT (user_id) DO UPDATE SET username = EXCLUDED.username
            """,
            ctx.author.id,
            canonical,
        )
        await ctx.approve(
            f"Linked your account to [**{canonical}**]({profile.get('url') or self._lfm_user_url(canonical)})."
        )

    @lastfm.command(
        name="logout",
        aliases=["remove", "unlink", "disconnect", "delete"],
        example="",
        description="Unlink your Last.fm username",
    )
    async def lastfm_logout(self, ctx: Context) -> None:
        """Unlink your Last.fm username"""
        username = await self.bot.pool.fetchval(
            "DELETE FROM lastfm_users WHERE user_id = $1 RETURNING username",
            ctx.author.id,
        )
        if not username:
            return await ctx.warn("You don't have a **Last.fm** username linked.")
        await ctx.approve(f"Unlinked **Last.fm** account `{username}`.")

    @lastfm.command(
        name="update",
        aliases=["index", "refresh"],
        example="",
        description="Refresh your cached Last.fm library",
    )
    @cooldown(1, 300, BucketType.user)
    async def lastfm_update(self, ctx: Context) -> None:
        """Refresh your cached Last.fm library"""
        account = await self._lfm_get_user(ctx)
        if account is None:
            return None
        user_id, username = account
        if username is None:
            return None
        message = await ctx.send(
            embed=Embed(
                color=COLORS.neutral,
                description="Refreshing your **Last.fm** library. This can take a moment.",
            )
        )
        result = await self._lfm_update_library(user_id, username)
        if result is None:
            return await message.edit(
                embed=Embed(
                    color=COLORS.warn,
                    description="Last.fm could not be reached. Try again later.",
                )
            )
        tracks, artists, albums = result
        await message.edit(
            embed=Embed(
                color=COLORS.approve,
                description=(
                    f"Cached **{tracks:,}** tracks, **{artists:,}** artists, "
                    f"and **{albums:,}** albums."
                ),
            )
        )

    @lastfm.command(
        name="mode",
        example="{embed}$v{title:Now Playing}",
        description="Set your now playing display mode",
    )
    @has_permissions(manage_guild=True)
    async def lastfm_mode(self, ctx: Context, *, value: str = None) -> None:
        """Set your now playing display mode"""
        account = await self._lfm_get_user(ctx)
        if account is None:
            return None
        value = (value or "").strip()
        if not value:
            return await ctx.send_help(ctx.command)
        if value.lower() in {"default", "embed"}:
            mode = value.lower()
        elif value.startswith("{embed}"):
            try:
                await EmbedScript().convert(ctx, value)
            except Exception as error:
                return await ctx.warn(f"That embed script is invalid: `{error}`.")
            mode = value
        else:
            return await ctx.warn(
                "Choose `default`, `embed`, or an embed script starting with `{embed}`."
            )
        await self.bot.pool.execute(
            "UPDATE lastfm_users SET mode = $1 WHERE user_id = $2",
            mode,
            ctx.author.id,
        )
        await ctx.approve(f"Set your **Last.fm** now playing mode to `{mode[:80]}`.")

    @lastfm.command(
        name="color",
        aliases=["colour", "embed"],
        example="#ff0000",
        description="Set the color of your now playing embeds",
    )
    async def lastfm_color(self, ctx: Context, color: str) -> None:
        """Set the color of your now playing embeds"""
        account = await self._lfm_get_user(ctx)
        if account is None:
            return None
        try:
            value = int(color.strip().lstrip("#"), 16)
        except ValueError:
            return await ctx.warn("Provide a valid hex color, such as `#ff0000`.")
        if value < 0 or value > 0xFFFFFF:
            return await ctx.warn("Provide a valid hex color, such as `#ff0000`.")
        await self.bot.pool.execute(
            "UPDATE lastfm_users SET color = $1 WHERE user_id = $2",
            value,
            ctx.author.id,
        )
        await ctx.approve(f"Set your **Last.fm** embed color to `#{value:06x}`.")

    @lastfm.command(
        name="customreactions",
        aliases=["customreact", "customreaction", "cr"],
        example="👍 👎",
        description="Set your personal now playing reactions",
    )
    async def lastfm_customreactions(
        self,
        ctx: Context,
        upvote: str,
        downvote: str,
    ) -> None:
        """Set your personal now playing reactions"""
        account = await self._lfm_get_user(ctx)
        if account is None:
            return None
        try:
            for reaction in (upvote, downvote):
                await ctx.message.add_reaction(reaction)
        except discord.HTTPException:
            return await ctx.warn(
                "One of those reactions is invalid or unavailable to this bot."
            )
        await self.bot.pool.execute(
            """
            UPDATE lastfm_users
            SET custom_upvote = $1, custom_downvote = $2
            WHERE user_id = $3
            """,
            upvote,
            downvote,
            ctx.author.id,
        )
        await ctx.approve(f"Set your personal reactions to {upvote} and {downvote}.")

    @lastfm.command(
        name="whois",
        aliases=["profile", "info"],
        example="@voby",
        description="Show a Last.fm profile",
    )
    async def lastfm_whois(self, ctx: Context, member: discord.Member = None) -> None:
        """Show a Last.fm profile"""
        account = await self._lfm_get_user(ctx, member)
        if account is None:
            return None
        _, username = account
        if username is None:
            return None
        data = await self._lfm_call("user.getInfo", user=username)
        profile = (data or {}).get("user")
        if not profile:
            return await ctx.warn(f"**No** Last.fm profile was found for `{username}`.")
        top_artists, top_tracks = await asyncio.gather(
            self._lfm_call("user.getTopArtists", user=username, period="overall", limit=1),
            self._lfm_call("user.getTopTracks", user=username, period="overall", limit=1),
        )
        artists = self._lfm_tracks((top_artists or {}).get("topartists", {}).get("artist"))
        tracks = self._lfm_tracks((top_tracks or {}).get("toptracks", {}).get("track"))
        name = str(profile.get("name") or username)
        url = str(profile.get("url") or self._lfm_user_url(name))
        registered = (profile.get("registered") or {}).get("unixtime")
        embed = Embed(
            color=COLORS.neutral,
            title=name,
            url=url,
            description=f"**{int(profile.get('playcount') or 0):,}** scrobbles",
        )
        if artists:
            top_artist = artists[0]
            embed.add_field(
                name="Top artist",
                value=(
                    f"[**{escape_markdown(str(top_artist.get('name')))}**]"
                    f"({top_artist.get('url') or self._lfm_artist_url(str(top_artist.get('name')))})"
                    f" • **{int(top_artist.get('playcount') or 0):,}** plays"
                ),
                inline=False,
            )
        if tracks:
            embed.add_field(
                name="Top track",
                value=(
                    f"{self._lfm_format_track(tracks[0])}"
                    f" • **{int(tracks[0].get('playcount') or 0):,}** plays"
                ),
                inline=False,
            )
        registered_at = self._lfm_datetime_from_uts(registered)
        if registered_at:
            embed.add_field(
                name="Registered",
                value=format_dt(registered_at, style="D"),
                inline=False,
            )
        image = self._lfm_image(profile)
        if image:
            embed.set_thumbnail(url=image)
        await ctx.send(embed=embed)

    async def _lfm_target_track(
        self,
        ctx: Context,
        member: Optional[discord.abc.User],
    ) -> tuple[Optional[str], Optional[dict[str, Any]]]:
        account = await self._lfm_get_user(ctx, member)
        if account is None:
            return None, None
        _, username = account
        if username is None:
            return None, None
        track = await self._lfm_now_playing(username)
        if track is None:
            target = member or ctx.author
            await ctx.warn(f"**{target.display_name}** isn't playing anything.")
            return None, None
        return username, track

    @lastfm.command(
        name="now",
        aliases=["nowplaying", "np"],
        example="@voby",
        description="Show a member's current Last.fm track",
    )
    async def lastfm_now(self, ctx: Context, member: discord.Member = None) -> None:
        """Show a member's current Last.fm track"""
        await self._lfm_send_nowplaying(ctx, member or ctx.author)

    @lastfm.command(
        name="playing",
        example="",
        description="List members who are playing music on Last.fm",
    )
    async def lastfm_playing(self, ctx: Context) -> None:
        """List members who are playing music on Last.fm"""
        if ctx.guild is None:
            return await ctx.warn("This command can only be used in a server.")
        member_ids = [member.id for member in ctx.guild.members]
        if not member_ids:
            return await ctx.warn("There are no **cached members** in this server.")
        rows = await self.bot.pool.fetch(
            "SELECT user_id, username FROM lastfm_users WHERE user_id = ANY($1::bigint[])",
            member_ids,
        )
        if not rows:
            return await ctx.warn("No members have a **Last.fm** account linked.")
        tracks = await asyncio.gather(
            *(self._lfm_now_playing(row["username"]) for row in rows)
        )
        lines = []
        for row, track in zip(rows, tracks):
            if not track:
                continue
            attr = track.get("@attr") or {}
            if str(attr.get("nowplaying", "")).lower() != "true":
                continue
            member = ctx.guild.get_member(row["user_id"])
            listener = member.mention if member else f"<@{row['user_id']}>"
            lines.append(f"{listener} • {self._lfm_format_track(track)}")
        if not lines:
            return await ctx.warn("No one is currently playing anything on **Last.fm**.")
        await ctx.embed(
            title="Last.fm now playing",
            description="\n".join(lines[:15]),
            footer={"text": f"{len(lines)} listener(s)"},
        )

    @lastfm.command(
        name="lyrics",
        aliases=["lyr"],
        example="@voby",
        description="Fetch lyrics for a member's current track",
    )
    async def lastfm_lyrics(self, ctx: Context, member: discord.Member = None) -> None:
        """Fetch lyrics for a member's current track"""
        username, track = await self._lfm_target_track(ctx, member)
        if not username or not track:
            return None
        title = self._lfm_track_name(track)
        artist = self._lfm_track_artist(track)
        query = f"{artist} {title}".strip()
        data = await self._lfm_get_json(
            "https://some-random-api.com/lyrics",
            params={"title": query},
        )
        lyrics = (data or {}).get("lyrics")
        source = "some-random-api"
        if not lyrics:
            data = await self._lfm_get_json(
                f"https://api.lyrics.ovh/v1/{quote(artist, safe='')}/{quote(title, safe='')}"
            )
            lyrics = (data or {}).get("lyrics")
            source = "lyrics.ovh"
        if not lyrics:
            return await ctx.warn(f"No lyrics were found for **{title}** by **{artist}**.")
        lyrics = html.unescape(str(lyrics)).replace("\r\n", "\n").strip()
        pages = []
        for index in range(0, len(lyrics), 3500):
            embed = Embed(
                color=COLORS.neutral,
                title=f"{title} • {artist}"[:256],
                description=lyrics[index : index + 3500],
            )
            embed.set_footer(text=f"{source} • page {index // 3500 + 1}")
            pages.append(embed)
        await ctx.paginate(pages)

    @lastfm.command(
        name="itunes",
        example="@voby",
        description="Get an iTunes search link for a member's current track",
    )
    async def lastfm_itunes(self, ctx: Context, member: discord.Member = None) -> None:
        """Get an iTunes search link for a member's current track"""
        _, track = await self._lfm_target_track(ctx, member)
        if not track:
            return None
        query = quote_plus(
            f"{self._lfm_track_artist(track)} {self._lfm_track_name(track)}"
        )
        await ctx.send(f"https://itunes.apple.com/search?term={query}")

    @lastfm.command(
        name="spotify",
        example="@voby",
        description="Get a Spotify search link for a member's current track",
    )
    async def lastfm_spotify(self, ctx: Context, member: discord.Member = None) -> None:
        """Get a Spotify search link for a member's current track"""
        _, track = await self._lfm_target_track(ctx, member)
        if not track:
            return None
        query = quote_plus(
            f"{self._lfm_track_artist(track)} {self._lfm_track_name(track)}"
        )
        await ctx.send(f"https://open.spotify.com/search/{query}")

    @lastfm.command(
        name="youtube",
        aliases=["yt"],
        example="@voby",
        description="Get a YouTube search link for a member's current track",
    )
    async def lastfm_youtube(self, ctx: Context, member: discord.Member = None) -> None:
        """Get a YouTube search link for a member's current track"""
        _, track = await self._lfm_target_track(ctx, member)
        if not track:
            return None
        query = quote_plus(
            f"{self._lfm_track_artist(track)} {self._lfm_track_name(track)}"
        )
        await ctx.send(f"https://www.youtube.com/results?search_query={query}")

    @lastfm.command(
        name="soundcloud",
        aliases=["sc"],
        example="@voby",
        description="Get a SoundCloud search link for a member's current track",
    )
    async def lastfm_soundcloud(self, ctx: Context, member: discord.Member = None) -> None:
        """Get a SoundCloud search link for a member's current track"""
        _, track = await self._lfm_target_track(ctx, member)
        if not track:
            return None
        query = quote_plus(
            f"{self._lfm_track_artist(track)} {self._lfm_track_name(track)}"
        )
        await ctx.send(f"https://soundcloud.com/search?q={query}")

    @commands.command(
        name="itunes",
        aliases=["it"],
        example="Lucki Politics",
        description="Search the iTunes API for a track",
    )
    async def itunes(self, ctx: Context, *, query: str = None) -> None:
        """Search the iTunes API for a track"""
        if not query:
            return await ctx.send_help(ctx.command)
        data = await self._lfm_get_json(
            ITUNES_API,
            params={"term": query, "media": "music", "limit": 1},
        )
        results = (data or {}).get("results") or []
        if not results:
            return await ctx.warn(f"No results were found on **iTunes** for `{query}`.")
        result = results[0]
        embed = Embed(
            color=COLORS.neutral,
            title=str(result.get("trackName") or "Unknown track"),
            url=result.get("trackViewUrl"),
            description=(
                f"by **{escape_markdown(str(result.get('artistName') or 'Unknown artist'))}**"
            ),
        )
        embed.add_field(
            name="Album",
            value=str(result.get("collectionName") or "Unknown album"),
            inline=False,
        )
        if result.get("artworkUrl100"):
            embed.set_thumbnail(url=str(result["artworkUrl100"]).replace("100x100", "300x300"))

        attachment = None
        preview_url = str(result.get("previewUrl") or "")
        parsed_preview = urlparse(preview_url)
        if parsed_preview.scheme in {"http", "https"} and parsed_preview.netloc:
            try:
                async with self._lfm_session.get(
                    preview_url,
                    timeout=aiohttp.ClientTimeout(total=20),
                ) as response:
                    audio = (
                        await response.read()
                        if response.status == 200
                        else b""
                    )
            except (aiohttp.ClientError, asyncio.TimeoutError):
                audio = b""

            if audio and len(audio) <= 10_000_000:
                def convert_preview(source: bytes) -> Optional[bytes]:
                    with tempfile.TemporaryDirectory() as directory:
                        source_path = Path(directory) / "preview.m4a"
                        target_path = Path(directory) / "preview.mp3"
                        source_path.write_bytes(source)
                        try:
                            completed = subprocess.run(
                                [
                                    "ffmpeg",
                                    "-y",
                                    "-loglevel",
                                    "error",
                                    "-i",
                                    str(source_path),
                                    "-vn",
                                    "-codec:a",
                                    "libmp3lame",
                                    "-b:a",
                                    "192k",
                                    str(target_path),
                                ],
                                stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL,
                                timeout=60,
                            )
                        except (OSError, subprocess.TimeoutExpired):
                            return None
                        if completed.returncode != 0 or not target_path.exists():
                            return None
                        return target_path.read_bytes()

                mp3 = await asyncio.to_thread(convert_preview, audio)
                name = re.sub(
                    r'[\\/:*?"<>|\r\n]+',
                    "",
                    f"{result.get('artistName') or 'Unknown artist'} - "
                    f"{result.get('trackName') or 'Unknown track'}",
                )[:100] or "itunes-preview"
                if mp3:
                    attachment = discord.File(io.BytesIO(mp3), filename=f"{name}.mp3")
                else:
                    attachment = discord.File(io.BytesIO(audio), filename=f"{name}.m4a")

        await ctx.send(embed=embed, file=attachment)

    @commands.command(
        name="spotifytrack",
        aliases=["sptrack", "spotify", "sp"],
        example="Lucki Geek Monster",
        description="Get a Spotify track search link",
    )
    async def spotifytrack(self, ctx: Context, *, query: str = None) -> None:
        """Get a Spotify track search link"""
        if not query:
            return await ctx.send_help(ctx.command)
        await ctx.send(f"https://open.spotify.com/search/{quote_plus(query)}")

    @commands.command(
        name="spotifyalbum",
        aliases=["spalbum"],
        example="Lucki Freewave 3",
        description="Get a Spotify album search link",
    )
    async def spotifyalbum(self, ctx: Context, *, query: str = None) -> None:
        """Get a Spotify album search link"""
        if not query:
            return await ctx.send_help(ctx.command)
        await ctx.send(f"https://open.spotify.com/search/{quote_plus(query)}")

    def _lfm_datetime_from_uts(self, value: Any) -> Optional[datetime]:
        try:
            return datetime.fromtimestamp(int(value), timezone.utc)
        except (TypeError, ValueError, OSError):
            return None

    @lastfm.command(
        name="topartists",
        aliases=["artists", "artist", "tar", "topartist", "ta"],
        example="@voby 7d",
        description="Show a member's most played artists",
    )
    async def lastfm_topartists(
        self,
        ctx: Context,
        member: str = None,
        *,
        period: str = "overall",
    ) -> None:
        """Show a member's most played artists"""
        target, normalized = await self._lfm_member_period(ctx, member, period)
        if target is None:
            return await ctx.warn("I couldn't find that **member**.")
        account = await self._lfm_get_user(ctx, target)
        if account is None:
            return None
        _, username = account
        if username is None:
            return None
        data = await self._lfm_call(
            "user.getTopArtists",
            user=username,
            period=normalized,
            limit=10,
        )
        items = self._lfm_tracks((data or {}).get("topartists", {}).get("artist"))
        if not items:
            return await ctx.warn(f"**{target.display_name}** has no top artists.")
        lines = []
        for index, item in enumerate(items, 1):
            name = escape_markdown(str(item.get("name") or "Unknown artist"))
            url = item.get("url") or self._lfm_artist_url(name)
            lines.append(
                f"**{index}.** [**{name}**]({url}) • **{int(item.get('playcount') or 0):,}** plays"
            )
        await ctx.embed(
            title=f"Top artists for {target.display_name}",
            description="\n".join(lines),
            footer={"text": f"Last.fm • {_PERIOD_LABELS[normalized]}"},
        )

    @lastfm.command(
        name="toptracks",
        aliases=["track", "tracks", "ttr", "toptrack", "tt"],
        example="@tessier 1m",
        description="Show a member's most played tracks",
    )
    async def lastfm_toptracks(
        self,
        ctx: Context,
        member: str = None,
        *,
        period: str = "overall",
    ) -> None:
        """Show a member's most played tracks"""
        target, normalized = await self._lfm_member_period(ctx, member, period)
        if target is None:
            return await ctx.warn("I couldn't find that **member**.")
        account = await self._lfm_get_user(ctx, target)
        if account is None:
            return None
        _, username = account
        if username is None:
            return None
        data = await self._lfm_call(
            "user.getTopTracks",
            user=username,
            period=normalized,
            limit=10,
            extended=1,
        )
        items = self._lfm_tracks((data or {}).get("toptracks", {}).get("track"))
        if not items:
            return await ctx.warn(f"**{target.display_name}** has no top tracks.")
        lines = [
            f"**{index}.** {self._lfm_format_track(item)} • "
            f"**{int(item.get('playcount') or 0):,}** plays"
            for index, item in enumerate(items, 1)
        ]
        await ctx.embed(
            title=f"Top tracks for {target.display_name}",
            description="\n".join(lines),
            footer={"text": f"Last.fm • {_PERIOD_LABELS[normalized]}"},
        )

    @lastfm.command(
        name="topalbums",
        aliases=["tab", "album", "topalbum", "albums", "tl"],
        example="@ethan all",
        description="Show a member's most played albums",
    )
    async def lastfm_topalbums(
        self,
        ctx: Context,
        member: str = None,
        *,
        period: str = "overall",
    ) -> None:
        """Show a member's most played albums"""
        target, normalized = await self._lfm_member_period(ctx, member, period)
        if target is None:
            return await ctx.warn("I couldn't find that **member**.")
        account = await self._lfm_get_user(ctx, target)
        if account is None:
            return None
        _, username = account
        if username is None:
            return None
        data = await self._lfm_call(
            "user.getTopAlbums",
            user=username,
            period=normalized,
            limit=10,
        )
        items = self._lfm_tracks((data or {}).get("topalbums", {}).get("album"))
        if not items:
            return await ctx.warn(f"**{target.display_name}** has no top albums.")
        lines = []
        for index, item in enumerate(items, 1):
            album = escape_markdown(str(item.get("name") or "Unknown album"))
            artist = escape_markdown(self._lfm_track_artist(item) or "Unknown artist")
            url = item.get("url") or self._lfm_album_url(artist, album)
            lines.append(
                f"**{index}.** [**{album}**]({url}) by **{artist}** • "
                f"**{int(item.get('playcount') or 0):,}** plays"
            )
        await ctx.embed(
            title=f"Top albums for {target.display_name}",
            description="\n".join(lines),
            footer={"text": f"Last.fm • {_PERIOD_LABELS[normalized]}"},
        )

    @lastfm.command(
        name="toptentracks",
        aliases=["ttt"],
        example="@voby Radiohead",
        description="Show a member's top tracks by one artist",
    )
    async def lastfm_toptentracks(
        self,
        ctx: Context,
        member: str = None,
        *,
        artist: str = "",
    ) -> None:
        """Show a member's top tracks by one artist"""
        target, artist = await self._lfm_member_text(ctx, member, artist)
        if not artist:
            return await ctx.warn("Provide an **artist** name.")
        account = await self._lfm_get_user(ctx, target)
        if account is None:
            return None
        _, username = account
        if username is None:
            return None
        data = await self._lfm_call(
            "user.getTopTracks",
            user=username,
            period="overall",
            limit=1000,
            extended=1,
        )
        items = self._lfm_tracks((data or {}).get("toptracks", {}).get("track"))
        filtered = [
            item
            for item in items
            if self._lfm_track_artist(item).lower() == artist.lower()
        ][:10]
        if not filtered:
            return await ctx.warn(
                f"**{target.display_name}** has no top tracks by **{artist}**."
            )
        lines = [
            f"**{index}.** {self._lfm_format_track(item)} • "
            f"**{int(item.get('playcount') or 0):,}** plays"
            for index, item in enumerate(filtered, 1)
        ]
        await ctx.embed(
            title=f"Top {artist} tracks for {target.display_name}",
            description="\n".join(lines),
            footer={"text": "Last.fm • all time"},
        )

    @lastfm.command(
        name="toptenalbums",
        aliases=["tta"],
        example="@voby Radiohead",
        description="Show a member's top albums by one artist",
    )
    async def lastfm_toptenalbums(
        self,
        ctx: Context,
        member: str = None,
        *,
        artist: str = "",
    ) -> None:
        """Show a member's top albums by one artist"""
        target, artist = await self._lfm_member_text(ctx, member, artist)
        if not artist:
            return await ctx.warn("Provide an **artist** name.")
        account = await self._lfm_get_user(ctx, target)
        if account is None:
            return None
        _, username = account
        if username is None:
            return None
        data = await self._lfm_call(
            "user.getTopAlbums",
            user=username,
            period="overall",
            limit=1000,
        )
        items = self._lfm_tracks((data or {}).get("topalbums", {}).get("album"))
        filtered = [
            item
            for item in items
            if self._lfm_track_artist(item).lower() == artist.lower()
        ][:10]
        if not filtered:
            return await ctx.warn(
                f"**{target.display_name}** has no top albums by **{artist}**."
            )
        lines = [
            f"**{index}.** [**{escape_markdown(str(item.get('name')))}**]"
            f"({item.get('url') or self._lfm_album_url(artist, str(item.get('name')))}) • "
            f"**{int(item.get('playcount') or 0):,}** plays"
            for index, item in enumerate(filtered, 1)
        ]
        await ctx.embed(
            title=f"Top {artist} albums for {target.display_name}",
            description="\n".join(lines),
            footer={"text": "Last.fm • all time"},
        )

    @lastfm.command(
        name="recent",
        aliases=["recenttracks", "last", "lp"],
        example="@tessier",
        description="Show a member's recent tracks",
    )
    async def lastfm_recent(self, ctx: Context, member: discord.Member = None) -> None:
        """Show a member's recent tracks"""
        account = await self._lfm_get_user(ctx, member)
        if account is None:
            return None
        _, username = account
        if username is None:
            return None
        data = await self._lfm_call(
            "user.getRecentTracks",
            user=username,
            limit=10,
            extended=1,
        )
        items = self._lfm_tracks((data or {}).get("recenttracks", {}).get("track"))
        if not items:
            return await ctx.warn("No recent tracks were found.")
        lines = []
        for index, item in enumerate(items, 1):
            attr = item.get("@attr") or {}
            played_at = self._lfm_datetime_from_uts((item.get("date") or {}).get("uts"))
            stamp = (
                "Now playing"
                if str(attr.get("nowplaying", "")).lower() == "true"
                else format_dt(played_at, style="R") if played_at else "Unknown time"
            )
            lines.append(f"**{index}.** {self._lfm_format_track(item)} • {stamp}")
        await ctx.embed(
            title=f"Recent tracks for {(member or ctx.author).display_name}",
            description="\n".join(lines),
            footer={"text": "Last.fm"},
        )

    @lastfm.command(
        name="recentfor",
        aliases=["rf"],
        example="Radiohead",
        description="Show recent tracks by one artist",
    )
    async def lastfm_recentfor(
        self,
        ctx: Context,
        member: str = None,
        *,
        artist: str = "",
    ) -> None:
        """Show recent tracks by one artist"""
        target, artist = await self._lfm_member_text(ctx, member, artist)
        if not artist:
            return await ctx.warn("Provide an **artist** name.")
        account = await self._lfm_get_user(ctx, target)
        if account is None:
            return None
        _, username = account
        if username is None:
            return None
        data = await self._lfm_call(
            "user.getRecentTracks",
            user=username,
            limit=100,
            extended=1,
        )
        items = self._lfm_tracks((data or {}).get("recenttracks", {}).get("track"))
        filtered = [
            item
            for item in items
            if self._lfm_track_artist(item).lower() == artist.lower()
        ][:10]
        if not filtered:
            return await ctx.warn(f"No recent **{artist}** tracks were found.")
        lines = [
            f"**{index}.** {self._lfm_format_track(item)}"
            for index, item in enumerate(filtered, 1)
        ]
        await ctx.embed(
            title=f"Recent {artist} tracks for {target.display_name}",
            description="\n".join(lines),
            footer={"text": "Last.fm"},
        )

    @lastfm.command(
        name="plays",
        example="@ethan Radiohead",
        description="Show how many times a member played an artist",
    )
    async def lastfm_plays(
        self,
        ctx: Context,
        member: str = None,
        *,
        artist: str = "",
    ) -> None:
        """Show how many times a member played an artist"""
        target, artist = await self._lfm_member_text(ctx, member, artist)
        if not artist:
            return await ctx.warn("Provide an **artist** name.")
        account = await self._lfm_get_user(ctx, target)
        if account is None:
            return None
        _, username = account
        if username is None:
            return None
        data = await self._lfm_call("artist.getInfo", artist=artist, username=username)
        info = (data or {}).get("artist")
        if not info:
            return await ctx.warn(f"**No** Last.fm artist was found for `{artist}`.")
        raw_count = (info.get("stats") or {}).get("userplaycount")
        if raw_count is None:
            raw_count = info.get("userplaycount")
        count = int(raw_count or 0)
        await ctx.embed(
            title=str(info.get("name") or artist),
            url=info.get("url") or self._lfm_artist_url(artist),
            description=(
                f"**{target.display_name}** has **{count:,}** plays of "
                f"**{info.get('name') or artist}**."
            ),
            color=COLORS.neutral,
        )

    @lastfm.command(
        name="playsalbum",
        aliases=["pa"],
        example="@voby Radiohead In Rainbows",
        description="Show how many times a member played an album",
    )
    async def lastfm_playsalbum(
        self,
        ctx: Context,
        member: str = None,
        *,
        query: str = "",
    ) -> None:
        """Show how many times a member played an album"""
        target, query = await self._lfm_member_text(ctx, member, query)
        artist, album = self._lfm_split_pair(query)
        if not artist or not album:
            return await ctx.warn("Provide an **artist** and **album**.")
        account = await self._lfm_get_user(ctx, target)
        if account is None:
            return None
        _, username = account
        if username is None:
            return None
        data = await self._lfm_call(
            "album.getInfo",
            artist=artist,
            album=album,
            username=username,
        )
        info = (data or {}).get("album")
        if not info:
            return await ctx.warn(f"**No** Last.fm album was found for `{query}`.")
        raw_count = info.get("userplaycount")
        if raw_count is None:
            raw_count = (info.get("stats") or {}).get("userplaycount")
        count = int(raw_count or 0)
        await ctx.embed(
            title=str(info.get("name") or album),
            url=info.get("url") or self._lfm_album_url(artist, album),
            description=(
                f"**{target.display_name}** has **{count:,}** plays of "
                f"**{info.get('name') or album}** by **{artist}**."
            ),
            color=COLORS.neutral,
        )

    @lastfm.command(
        name="playsall",
        aliases=["pall"],
        example="@tessier Radiohead In Rainbows",
        description="Show cached plays for every track on an album",
    )
    async def lastfm_playsall(
        self,
        ctx: Context,
        member: str = None,
        *,
        query: str = "",
    ) -> None:
        """Show cached plays for every track on an album"""
        target, query = await self._lfm_member_text(ctx, member, query)
        artist, album = self._lfm_split_pair(query)
        if not artist or not album:
            return await ctx.warn("Provide an **artist** and **album**.")
        account = await self._lfm_get_user(ctx, target)
        if account is None:
            return None
        user_id, username = account
        if username is None:
            return None
        has_cache = await self.bot.pool.fetchval(
            "SELECT EXISTS(SELECT 1 FROM lastfm_scrobbles WHERE user_id = $1)",
            user_id,
        )
        if not has_cache:
            return await ctx.warn(
                "No cached data. Run `,lastfm update` first."
            )
        data = await self._lfm_call(
            "album.getInfo",
            artist=artist,
            album=album,
            username=username,
        )
        info = (data or {}).get("album")
        if not info:
            return await ctx.warn(f"**No** Last.fm album was found for `{query}`.")
        track_names = [
            str(item.get("name") or "")
            for item in self._lfm_tracks((info.get("tracks") or {}).get("track"))
            if item.get("name")
        ]
        if not track_names:
            return await ctx.warn(f"**No** tracks were found for `{album}`.")
        album_name = str(info.get("name") or album)
        rows = await self.bot.pool.fetch(
            """
            SELECT track, playcount
            FROM lastfm_scrobbles
            WHERE user_id = $1
              AND LOWER(artist) = LOWER($2)
              AND LOWER(track) = ANY($3::text[])
            ORDER BY playcount DESC
            """,
            user_id,
            artist,
            [name.lower() for name in track_names],
        )
        if not rows:
            return await ctx.warn(
                "No cached data. Run `,lastfm update` first."
            )
        await ctx.warn("Uses cached data. Run `,lastfm update` first.")
        total = sum(int(row["playcount"]) for row in rows)
        lines = [
            f"**{index}.** **{escape_markdown(row['track'])}** • "
            f"**{int(row['playcount']):,}** plays"
            for index, row in enumerate(rows[:15], 1)
        ]
        await ctx.embed(
            title=f"{album_name} plays for {target.display_name}",
            url=info.get("url") or self._lfm_album_url(artist, album_name),
            description="\n".join(lines) + f"\n\n**Total:** {total:,} plays",
            footer={"text": "Cached data"},
        )

    @lastfm.command(
        name="playstrack",
        aliases=["pt"],
        example="@ethan Radiohead Creep",
        description="Show how many times a member played a track",
    )
    async def lastfm_playstrack(
        self,
        ctx: Context,
        member: str = None,
        *,
        query: str = "",
    ) -> None:
        """Show how many times a member played a track"""
        target, query = await self._lfm_member_text(ctx, member, query)
        artist, track = self._lfm_split_pair(query)
        if not artist or not track:
            return await ctx.warn("Provide an **artist** and **track**.")
        account = await self._lfm_get_user(ctx, target)
        if account is None:
            return None
        _, username = account
        if username is None:
            return None
        data = await self._lfm_call(
            "track.getInfo",
            artist=artist,
            track=track,
            username=username,
        )
        info = (data or {}).get("track")
        if not info:
            return await ctx.warn(f"**No** Last.fm track was found for `{query}`.")
        raw_count = info.get("userplaycount")
        if raw_count is None:
            raw_count = (info.get("stats") or {}).get("userplaycount")
        count = int(raw_count or 0)
        await ctx.embed(
            title=str(info.get("name") or track),
            url=info.get("url") or self._lfm_artist_url(artist),
            description=(
                f"**{target.display_name}** has **{count:,}** plays of "
                f"**{info.get('name') or track}** by "
                f"**{self._lfm_track_artist(info) or artist}**."
            ),
            color=COLORS.neutral,
        )

    @lastfm.command(
        name="count",
        aliases=["total"],
        example="@voby",
        description="Show a member's total scrobble count",
    )
    async def lastfm_count(self, ctx: Context, member: discord.Member = None) -> None:
        """Show a member's total scrobble count"""
        account = await self._lfm_get_user(ctx, member)
        if account is None:
            return None
        _, username = account
        if username is None:
            return None
        data = await self._lfm_call("user.getInfo", user=username)
        profile = (data or {}).get("user")
        if not profile:
            return await ctx.warn(f"**No** Last.fm profile was found for `{username}`.")
        await ctx.embed(
            title=f"{profile.get('name') or username} scrobbles",
            url=profile.get("url") or f"https://www.last.fm/user/{username}",
            description=f"**{int(profile.get('playcount') or 0):,}** scrobbles.",
            color=COLORS.neutral,
        )

    @lastfm.command(
        name="score",
        aliases=["stats", "statistics"],
        example="@tessier",
        description="Show a cached composite Last.fm score",
    )
    async def lastfm_score(self, ctx: Context, member: discord.Member = None) -> None:
        """Show a cached composite Last.fm score"""
        account = await self._lfm_get_user(ctx, member)
        if account is None:
            return None
        user_id, username = account
        if username is None:
            return None
        row = await self.bot.pool.fetchrow(
            """
            SELECT COALESCE(SUM(playcount), 0) AS plays, COUNT(*) AS artists
            FROM lastfm_artists WHERE user_id = $1
            """,
            user_id,
        )
        plays = int(row["plays"] or 0) if row else 0
        artists = int(row["artists"] or 0) if row else 0
        if not plays or not artists:
            return await ctx.warn("No cached data. Run `,lastfm update` first.")
        score = plays * artists * 0.5
        await ctx.embed(
            title=f"Last.fm score for {(member or ctx.author).display_name}",
            description=(
                f"**{score:,.1f}** points\n"
                f"**{plays:,}** plays × **{artists:,}** artists × **0.5**"
            ),
            footer={"text": "Cached data"},
        )

    @lastfm.command(
        name="overview",
        aliases=["ov"],
        example="@ethan Radiohead",
        description="Show a member's overview for an artist",
    )
    async def lastfm_overview(
        self,
        ctx: Context,
        member: str = None,
        *,
        artist: str = "",
    ) -> None:
        """Show a member's overview for an artist"""
        target, artist = await self._lfm_member_text(ctx, member, artist)
        if not artist:
            return await ctx.warn("Provide an **artist** name.")
        account = await self._lfm_get_user(ctx, target)
        if account is None:
            return None
        _, username = account
        if username is None:
            return None
        info_data, tracks_data = await asyncio.gather(
            self._lfm_call("artist.getInfo", artist=artist, username=username),
            self._lfm_call(
                "user.getTopTracks",
                user=username,
                period="overall",
                limit=100,
                extended=1,
            ),
        )
        info = (info_data or {}).get("artist")
        if not info:
            return await ctx.warn(f"**No** Last.fm artist was found for `{artist}`.")
        playcount = (info.get("stats") or {}).get("userplaycount")
        if playcount is None:
            playcount = info.get("userplaycount")
        tracks = self._lfm_tracks((tracks_data or {}).get("toptracks", {}).get("track"))
        filtered = [
            item
            for item in tracks
            if self._lfm_track_artist(item).lower() == artist.lower()
        ][:5]
        lines = [f"**{int(playcount or 0):,}** plays of **{artist}**."]
        if filtered:
            lines.append("")
            for index, item in enumerate(filtered, 1):
                lines.append(f"**{index}.** {self._lfm_format_track(item)}")
        await ctx.embed(
            title=f"{target.display_name} and {artist}",
            url=info.get("url") or self._lfm_artist_url(artist),
            description="\n".join(lines),
            color=COLORS.neutral,
        )

    @lastfm.command(
        name="streak",
        example="@voby",
        description="Show consecutive cached scrobble days",
    )
    async def lastfm_streak(self, ctx: Context, member: discord.Member = None) -> None:
        """Show consecutive cached scrobble days"""
        account = await self._lfm_get_user(ctx, member)
        if account is None:
            return None
        user_id, username = account
        if username is None:
            return None
        rows = await self.bot.pool.fetch(
            """
            SELECT DISTINCT (updated_at AT TIME ZONE 'UTC')::date AS day
            FROM lastfm_scrobbles
            WHERE user_id = $1
            ORDER BY day DESC
            """,
            user_id,
        )
        if not rows:
            return await ctx.warn("No cached data. Run `,lastfm update` first.")
        days = [row["day"] for row in rows]
        streak = 1
        for previous, current in zip(days, days[1:]):
            if previous - current == timedelta(days=1):
                streak += 1
                continue
            break
        await ctx.embed(
            title=f"Last.fm streak for {(member or ctx.author).display_name}",
            description=(
                f"**{streak}** consecutive cached day(s), ending "
                f"{format_dt(datetime.combine(days[0], datetime.min.time(), timezone.utc), style='D')}."
            ),
            footer={"text": "Based on cached refresh dates"},
        )

    @lastfm.command(
        name="milestone",
        aliases=["ms"],
        example="1000",
        description="Show the track at a scrobble milestone",
    )
    async def lastfm_milestone(self, ctx: Context, milestone: int) -> None:
        """Show the track at a scrobble milestone"""
        if milestone < 1:
            return await ctx.warn("Provide a **milestone** of at least 1.")
        account = await self._lfm_get_user(ctx)
        if account is None:
            return None
        _, username = account
        if username is None:
            return None
        page = (milestone - 1) // 200 + 1
        index = (milestone - 1) % 200
        data = await self._lfm_call(
            "user.getRecentTracks",
            user=username,
            page=page,
            limit=200,
            extended=1,
        )
        tracks = self._lfm_tracks((data or {}).get("recenttracks", {}).get("track"))
        if index >= len(tracks):
            return await ctx.warn(
                f"Scrobble **{milestone:,}** could not be found in the recent history."
            )
        track = tracks[index]
        played_at = self._lfm_datetime_from_uts((track.get("date") or {}).get("uts"))
        description = f"Scrobble **#{milestone:,}**: {self._lfm_format_track(track)}"
        if played_at:
            description += f"\nScrobbled {format_dt(played_at, style='F')}."
        await ctx.embed(
            title="Last.fm milestone",
            description=description,
            color=COLORS.neutral,
        )

    @lastfm.command(
        name="favorites",
        aliases=["favs", "likes", "liked", "loved"],
        example="@tessier",
        description="Show a member's loved tracks",
    )
    async def lastfm_favorites(self, ctx: Context, member: discord.Member = None) -> None:
        """Show a member's loved tracks"""
        account = await self._lfm_get_user(ctx, member)
        if account is None:
            return None
        _, username = account
        if username is None:
            return None
        data = await self._lfm_call(
            "user.getLovedTracks",
            user=username,
            limit=10,
        )
        items = self._lfm_tracks((data or {}).get("lovedtracks", {}).get("track"))
        if not items:
            return await ctx.warn("No loved tracks were found.")
        lines = []
        for index, item in enumerate(items, 1):
            played_at = self._lfm_datetime_from_uts((item.get("date") or {}).get("uts"))
            stamp = f" • {format_dt(played_at, style='R')}" if played_at else ""
            lines.append(f"**{index}.** {self._lfm_format_track(item)}{stamp}")
        await ctx.embed(
            title=f"Loved tracks for {(member or ctx.author).display_name}",
            description="\n".join(lines),
            footer={"text": "Last.fm • loved tracks"},
        )

    @lastfm.command(
        name="crowns",
        example="@ethan",
        description="Show a member's artist crowns in this server",
    )
    async def lastfm_crowns(self, ctx: Context, member: str = None) -> None:
        """Show a member's artist crowns in this server"""
        if ctx.guild is None:
            return await ctx.warn("This command can only be used in a server.")
        target = ctx.author
        if member:
            try:
                target = await commands.MemberConverter().convert(ctx, member)
            except commands.MemberNotFound:
                return await ctx.warn("I couldn't find that **member**.")
        crowns = await self._lfm_crowns(ctx.guild.id)
        owned = [row for row in crowns if row["user_id"] == target.id]
        if not owned:
            return await ctx.warn(f"**{target.display_name}** has no **crowns**.")
        owned.sort(key=lambda row: int(row["playcount"]), reverse=True)
        lines = [
            f"**{index}.** **{escape_markdown(row['artist'])}** • "
            f"**{int(row['playcount']):,}** plays"
            for index, row in enumerate(owned[:15], 1)
        ]
        await ctx.embed(
            title=f"Crowns for {target.display_name}",
            description="\n".join(lines),
            footer={"text": "Cached server crowns"},
        )

    @lastfm.command(
        name="mostcrowns",
        aliases=["allcrowns", "crownsall", "crownslb"],
        example="",
        description="Show the server crown leaderboard",
    )
    async def lastfm_mostcrowns(self, ctx: Context) -> None:
        """Show the server crown leaderboard"""
        if ctx.guild is None:
            return await ctx.warn("This command can only be used in a server.")
        crowns = await self._lfm_crowns(ctx.guild.id)
        if not crowns:
            return await ctx.warn("No cached data. Run `,lastfm update` first.")
        counts: dict[int, int] = {}
        for row in crowns:
            counts[row["user_id"]] = counts.get(row["user_id"], 0) + 1
        ranked = sorted(counts.items(), key=lambda item: item[1], reverse=True)[:10]
        lines = []
        for index, (user_id, count) in enumerate(ranked, 1):
            member = ctx.guild.get_member(user_id)
            mention = member.mention if member else f"<@{user_id}>"
            lines.append(f"**{index}.** {mention} • **{count:,}** crowns")
        await ctx.embed(
            title=f"Crown leaderboard for {ctx.guild.name}",
            description="\n".join(lines),
            footer={"text": "Cached server crowns"},
        )

    @lastfm.command(
        name="recommendation",
        aliases=["recommend", "rec"],
        example="@voby",
        description="Recommend a random artist from a member's top artists",
    )
    async def lastfm_recommendation(
        self,
        ctx: Context,
        member: discord.Member = None,
    ) -> None:
        """Recommend a random artist from a member's top artists"""
        account = await self._lfm_get_user(ctx, member)
        if account is None:
            return None
        user_id, username = account
        if username is None:
            return None
        rows = await self.bot.pool.fetch(
            """
            SELECT artist, playcount FROM lastfm_artists
            WHERE user_id = $1 ORDER BY playcount DESC LIMIT 100
            """,
            user_id,
        )
        if not rows:
            return await ctx.warn("No cached data. Run `,lastfm update` first.")
        choice = random.choice(rows)
        artist = str(choice["artist"])
        await ctx.embed(
            title="Last.fm recommendation",
            description=(
                f"Try [**{escape_markdown(artist)}**]({self._lfm_artist_url(artist)}). "
                f"They have **{int(choice['playcount']):,}** cached plays."
            ),
            color=COLORS.neutral,
        )

    @lastfm.command(
        name="taste",
        example="@tessier 1m",
        description="Compare your music taste with another member",
    )
    async def lastfm_taste(
        self,
        ctx: Context,
        target: discord.Member = None,
        *,
        period: str = "overall",
    ) -> None:
        """Compare your music taste with another member"""
        if target is None:
            return await ctx.warn("Mention a **member** to compare with.")
        if target.id == ctx.author.id:
            return await ctx.warn("Mention another **member** to compare with.")
        normalized = self._lfm_parse_period(period)
        mine = await self._lfm_get_user(ctx)
        theirs = await self._lfm_get_user(ctx, target)
        if mine is None or theirs is None:
            return None
        _, my_username = mine
        _, their_username = theirs
        if my_username is None or their_username is None:
            return None
        my_data, their_data = await asyncio.gather(
            self._lfm_call(
                "user.getTopArtists",
                user=my_username,
                period=normalized,
                limit=100,
            ),
            self._lfm_call(
                "user.getTopArtists",
                user=their_username,
                period=normalized,
                limit=100,
            ),
        )
        my_artists = self._lfm_tracks((my_data or {}).get("topartists", {}).get("artist"))
        their_artists = self._lfm_tracks(
            (their_data or {}).get("topartists", {}).get("artist")
        )
        if not my_artists or not their_artists:
            return await ctx.warn("One of you has no top artists for that period.")
        my_map = {str(item.get("name") or "").lower(): item for item in my_artists}
        their_map = {str(item.get("name") or "").lower(): item for item in their_artists}
        shared = sorted(set(my_map) & set(their_map))
        union = set(my_map) | set(their_map)
        similarity = len(shared) / len(union) * 100 if union else 0
        lines = [f"**{similarity:.1f}%** artist overlap with {target.mention}."]
        if shared:
            lines.append("")
            for name in sorted(shared, key=lambda key: str(my_map[key].get("name")))[:10]:
                item = my_map[name]
                artist = str(item.get("name") or name)
                lines.append(
                    f"• [**{escape_markdown(artist)}**]"
                    f"({item.get('url') or self._lfm_artist_url(artist)})"
                )
        await ctx.embed(
            title=f"Taste comparison: {ctx.author.display_name} and {target.display_name}",
            description="\n".join(lines),
            footer={"text": f"Last.fm • {_PERIOD_LABELS[normalized]}"},
        )

    def _lfm_guild_member_ids(self, ctx: Context) -> Optional[list[int]]:
        if ctx.guild is None:
            return None
        return [member.id for member in ctx.guild.members]

    def _lfm_mention(self, ctx: Context, user_id: int) -> str:
        member = ctx.guild.get_member(user_id) if ctx.guild else None
        return member.mention if member else f"<@{user_id}>"

    @lastfm.command(
        name="whoknows",
        aliases=["wk"],
        example="Radiohead",
        description="Show the server's top listeners for an artist",
    )
    async def lastfm_whoknows(self, ctx: Context, *, artist: str) -> None:
        """Show the server's top listeners for an artist"""
        member_ids = self._lfm_guild_member_ids(ctx)
        if member_ids is None:
            return await ctx.warn("This command can only be used in a server.")
        rows = await self.bot.pool.fetch(
            """
            SELECT a.user_id, a.playcount
            FROM lastfm_artists a
            WHERE LOWER(a.artist) = LOWER($1)
              AND a.user_id = ANY($2::bigint[])
              AND NOT EXISTS (
                  SELECT 1 FROM lastfm_hides h
                  WHERE h.guild_id = $3 AND h.user_id = a.user_id
              )
            ORDER BY a.playcount DESC
            LIMIT 10
            """,
            artist,
            member_ids,
            ctx.guild.id,
        )
        if not rows:
            return await ctx.warn("No cached data. Run `,lastfm update` first.")
        lines = [
            f"**{index}.** {self._lfm_mention(ctx, row['user_id'])} • "
            f"**{int(row['playcount']):,}** plays"
            for index, row in enumerate(rows, 1)
        ]
        await ctx.embed(
            title=f"Who knows {artist}?",
            description="\n".join(lines),
            footer={"text": "Cached server data"},
        )

    @lastfm.command(
        name="wktrack",
        aliases=["wkt", "whoknowstrack"],
        example="Radiohead Creep",
        description="Show the server's top listeners for a track",
    )
    async def lastfm_wktrack(self, ctx: Context, *, query: str) -> None:
        """Show the server's top listeners for a track"""
        member_ids = self._lfm_guild_member_ids(ctx)
        if member_ids is None:
            return await ctx.warn("This command can only be used in a server.")
        artist, track = self._lfm_split_pair(query)
        if not artist or not track:
            return await ctx.warn("Provide an **artist** and **track**.")
        rows = await self.bot.pool.fetch(
            """
            SELECT s.user_id, s.playcount
            FROM lastfm_scrobbles s
            WHERE LOWER(s.artist) = LOWER($1)
              AND LOWER(s.track) = LOWER($2)
              AND s.user_id = ANY($3::bigint[])
              AND NOT EXISTS (
                  SELECT 1 FROM lastfm_hides h
                  WHERE h.guild_id = $4 AND h.user_id = s.user_id
              )
            ORDER BY s.playcount DESC
            LIMIT 10
            """,
            artist,
            track,
            member_ids,
            ctx.guild.id,
        )
        if not rows:
            return await ctx.warn("No cached data. Run `,lastfm update` first.")
        lines = [
            f"**{index}.** {self._lfm_mention(ctx, row['user_id'])} • "
            f"**{int(row['playcount']):,}** plays"
            for index, row in enumerate(rows, 1)
        ]
        await ctx.embed(
            title=f"Who knows {track} by {artist}?",
            description="\n".join(lines),
            footer={"text": "Cached server data"},
        )

    @lastfm.command(
        name="wkalbum",
        aliases=["wka", "whoknowsalbum"],
        example="Radiohead In Rainbows",
        description="Show the server's top listeners for an album",
    )
    async def lastfm_wkalbum(self, ctx: Context, *, query: str) -> None:
        """Show the server's top listeners for an album"""
        member_ids = self._lfm_guild_member_ids(ctx)
        if member_ids is None:
            return await ctx.warn("This command can only be used in a server.")
        artist, album = self._lfm_split_pair(query)
        if not artist or not album:
            return await ctx.warn("Provide an **artist** and **album**.")
        rows = await self.bot.pool.fetch(
            """
            SELECT a.user_id, a.playcount
            FROM lastfm_albums a
            WHERE LOWER(a.artist) = LOWER($1)
              AND LOWER(a.album) = LOWER($2)
              AND a.user_id = ANY($3::bigint[])
              AND a.playcount > 0
              AND NOT EXISTS (
                  SELECT 1 FROM lastfm_hides h
                  WHERE h.guild_id = $4 AND h.user_id = a.user_id
              )
            ORDER BY a.playcount DESC
            LIMIT 10
            """,
            artist,
            album,
            member_ids,
            ctx.guild.id,
        )
        if not rows:
            return await ctx.warn("No cached data. Run `,lastfm update` first.")
        lines = [
            f"**{index}.** {self._lfm_mention(ctx, row['user_id'])} • "
            f"**{int(row['playcount']):,}** plays"
            for index, row in enumerate(rows, 1)
        ]
        await ctx.embed(
            title=f"Who knows {album} by {artist}?",
            description="\n".join(lines),
            footer={"text": "Cached server data"},
        )

    async def _lfm_global_lookup(
        self,
        ctx: Context,
        kind: str,
        artist: str,
        target: Optional[str] = None,
    ) -> list[tuple[int, int]]:
        # Bot-wide cache instead of the API. In a DM guild_id is NULL so hides do not apply.
        guild_id = ctx.guild.id if ctx.guild else None
        if kind == "artist":
            sql = """
                SELECT a.user_id, a.playcount
                FROM lastfm_artists a
                WHERE LOWER(a.artist) = LOWER($1)
                  AND NOT EXISTS (
                      SELECT 1 FROM lastfm_hides h
                      WHERE h.guild_id = $2 AND h.user_id = a.user_id
                  )
                ORDER BY a.playcount DESC
                LIMIT 10
            """
            args: tuple[Any, ...] = (artist, guild_id)
        elif kind == "track":
            sql = """
                SELECT s.user_id, s.playcount
                FROM lastfm_scrobbles s
                WHERE LOWER(s.artist) = LOWER($1)
                  AND LOWER(s.track) = LOWER($2)
                  AND NOT EXISTS (
                      SELECT 1 FROM lastfm_hides h
                      WHERE h.guild_id = $3 AND h.user_id = s.user_id
                  )
                ORDER BY s.playcount DESC
                LIMIT 10
            """
            args = (artist, target, guild_id)
        else:
            sql = """
                SELECT a.user_id, a.playcount
                FROM lastfm_albums a
                WHERE LOWER(a.artist) = LOWER($1)
                  AND LOWER(a.album) = LOWER($2)
                  AND a.playcount > 0
                  AND NOT EXISTS (
                      SELECT 1 FROM lastfm_hides h
                      WHERE h.guild_id = $3 AND h.user_id = a.user_id
                  )
                ORDER BY a.playcount DESC
                LIMIT 10
            """
            args = (artist, target, guild_id)
        rows = await self.bot.pool.fetch(sql, *args)
        return [(row["user_id"], int(row["playcount"])) for row in rows]

    @lastfm.command(
        name="globalwhoknows",
        aliases=["globalwk", "gwk"],
        example="Radiohead",
        description="Show bot-known listeners for an artist (not Last.fm global data)",
    )
    async def lastfm_globalwhoknows(self, ctx: Context, *, artist: str) -> None:
        """Show bot-known listeners for an artist (not Last.fm global data)"""
        rows = await self._lfm_global_lookup(ctx, "artist", artist)
        if not rows:
            return await ctx.warn(
                f"No bot-known accounts have **{artist}** in their top artists."
            )
        lines = [
            f"**{index}.** {self._lfm_mention(ctx, user_id)} • "
            f"**{playcount:,}** plays"
            for index, (user_id, playcount) in enumerate(rows, 1)
        ]
        await ctx.embed(
            title=f"Bot-known listeners for {artist}",
            description="\n".join(lines),
            footer={"text": "Cached bot-wide data, not Last.fm global data"},
        )

    @lastfm.command(
        name="globalwktrack",
        aliases=["globalwkt", "gwkt"],
        example="Radiohead Creep",
        description="Show bot-known listeners for a track (not Last.fm global data)",
    )
    async def lastfm_globalwktrack(self, ctx: Context, *, query: str) -> None:
        """Show bot-known listeners for a track (not Last.fm global data)"""
        artist, track = self._lfm_split_pair(query)
        if not artist or not track:
            return await ctx.warn("Provide an **artist** and **track**.")
        rows = await self._lfm_global_lookup(ctx, "track", artist, track)
        if not rows:
            return await ctx.warn(
                f"No bot-known accounts have **{track}** by **{artist}** in their top tracks."
            )
        lines = [
            f"**{index}.** {self._lfm_mention(ctx, user_id)} • "
            f"**{playcount:,}** plays"
            for index, (user_id, playcount) in enumerate(rows, 1)
        ]
        await ctx.embed(
            title=f"Bot-known listeners for {track} by {artist}",
            description="\n".join(lines),
            footer={"text": "Cached bot-wide data, not Last.fm global data"},
        )

    @lastfm.command(
        name="globalwkalbum",
        aliases=["globalwka", "gwka"],
        example="Radiohead In Rainbows",
        description="Show bot-known listeners for an album (not Last.fm global data)",
    )
    async def lastfm_globalwkalbum(self, ctx: Context, *, query: str) -> None:
        """Show bot-known listeners for an album (not Last.fm global data)"""
        artist, album = self._lfm_split_pair(query)
        if not artist or not album:
            return await ctx.warn("Provide an **artist** and **album**.")
        rows = await self._lfm_global_lookup(ctx, "album", artist, album)
        if not rows:
            return await ctx.warn(
                f"No bot-known accounts have **{album}** by **{artist}** in their top albums."
            )
        lines = [
            f"**{index}.** {self._lfm_mention(ctx, user_id)} • "
            f"**{playcount:,}** plays"
            for index, (user_id, playcount) in enumerate(rows, 1)
        ]
        await ctx.embed(
            title=f"Bot-known listeners for {album} by {artist}",
            description="\n".join(lines),
            footer={"text": "Cached bot-wide data, not Last.fm global data"},
        )

    @lastfm.command(
        name="scoreboard",
        aliases=["leaderboard", "sb", "serverboard"],
        example="",
        description="Show the server's cached Last.fm scoreboard",
    )
    async def lastfm_scoreboard(self, ctx: Context) -> None:
        """Show the server's cached Last.fm scoreboard"""
        member_ids = self._lfm_guild_member_ids(ctx)
        if member_ids is None:
            return await ctx.warn("This command can only be used in a server.")
        rows = await self.bot.pool.fetch(
            """
            SELECT a.user_id, SUM(a.playcount) AS plays
            FROM lastfm_artists a
            WHERE a.user_id = ANY($1::bigint[])
              AND NOT EXISTS (
                  SELECT 1 FROM lastfm_hides h
                  WHERE h.guild_id = $2 AND h.user_id = a.user_id
              )
            GROUP BY a.user_id
            ORDER BY plays DESC
            LIMIT 10
            """,
            member_ids,
            ctx.guild.id,
        )
        if not rows:
            return await ctx.warn("No cached data. Run `,lastfm update` first.")
        lines = [
            f"**{index}.** {self._lfm_mention(ctx, row['user_id'])} • "
            f"**{int(row['plays']):,}** plays"
            for index, row in enumerate(rows, 1)
        ]
        await ctx.embed(
            title=f"Last.fm scoreboard for {ctx.guild.name}",
            description="\n".join(lines),
            footer={"text": "Cached server data"},
        )

    @lastfm.command(
        name="globalboard",
        aliases=["gboard", "gb"],
        example="",
        description="Show the bot-wide cached Last.fm scoreboard",
    )
    async def lastfm_globalboard(self, ctx: Context) -> None:
        """Show the bot-wide cached Last.fm scoreboard"""
        rows = await self.bot.pool.fetch(
            """
            SELECT user_id, SUM(playcount) AS plays
            FROM lastfm_artists
            GROUP BY user_id
            ORDER BY plays DESC
            LIMIT 10
            """
        )
        if not rows:
            return await ctx.warn("No cached data. Run `,lastfm update` first.")
        lines = [
            f"**{index}.** {self._lfm_mention(ctx, row['user_id'])} • "
            f"**{int(row['plays']):,}** plays"
            for index, row in enumerate(rows, 1)
        ]
        await ctx.embed(
            title="Global Last.fm scoreboard",
            description="\n".join(lines),
            footer={"text": "Cached bot-wide data"},
        )

    @lastfm.group(
        name="hide",
        aliases=["bl"],
        invoke_without_command=True,
        example="@voby",
        description="Hide a member from server Last.fm leaderboards",
    )
    @has_permissions(manage_guild=True)
    async def lastfm_hide(self, ctx: Context, member: discord.Member = None) -> None:
        """Hide a member from server Last.fm leaderboards"""
        if ctx.guild is None:
            return await ctx.warn("This command can only be used in a server.")
        if member is None:
            return await ctx.send_help(ctx.command)
        await self.bot.pool.execute(
            """
            INSERT INTO lastfm_hides (guild_id, user_id)
            VALUES ($1, $2)
            ON CONFLICT (guild_id, user_id) DO NOTHING
            """,
            ctx.guild.id,
            member.id,
        )
        await ctx.approve(f"{member.mention} is now **hidden** from server leaderboards.")

    @lastfm_hide.command(
        name="list",
        aliases=["view"],
        example="",
        description="List members hidden from server leaderboards",
    )
    @has_permissions(manage_guild=True)
    async def lastfm_hide_list(self, ctx: Context) -> None:
        """List members hidden from server leaderboards"""
        if ctx.guild is None:
            return await ctx.warn("This command can only be used in a server.")
        rows = await self.bot.pool.fetch(
            "SELECT user_id FROM lastfm_hides WHERE guild_id = $1 ORDER BY user_id",
            ctx.guild.id,
        )
        if not rows:
            return await ctx.warn("No members are **hidden** from leaderboards.")
        lines = [self._lfm_mention(ctx, row["user_id"]) for row in rows]
        pages = [
            Embed(
                color=COLORS.neutral,
                title="Hidden members",
                description="\n".join(lines[index : index + 20]),
            )
            for index in range(0, len(lines), 20)
        ]
        await ctx.paginate(pages)

    @staticmethod
    def _lfm_prepare_cover(data: bytes) -> Optional[Image.Image]:
        from PIL import Image, UnidentifiedImageError

        try:
            image = Image.open(io.BytesIO(data)).convert("RGB")
        except (UnidentifiedImageError, OSError):
            return None
        width, height = image.size
        side = min(width, height)
        left = (width - side) // 2
        top = (height - side) // 2
        return image.crop((left, top, left + side, top + side)).resize(
            (_COVER_SIZE, _COVER_SIZE),
            Image.Resampling.LANCZOS,
        )

    async def _lfm_fetch_cover(
        self,
        artist: str,
        album: str,
        image_url: Optional[str],
    ) -> Optional[Image.Image]:
        custom = await self.bot.pool.fetchval(
            """
            SELECT url FROM lastfm_custom_artwork
            WHERE LOWER(artist) = LOWER($1) AND LOWER(album) = LOWER($2)
            """,
            artist,
            album,
        )
        url = custom or image_url
        if not url:
            return None
        try:
            async with self._lfm_session.get(
                str(url),
                timeout=aiohttp.ClientTimeout(total=20),
            ) as response:
                if response.status != 200:
                    return None
                data = await response.read()
        except (aiohttp.ClientError, asyncio.TimeoutError):
            return None
        return await asyncio.to_thread(self._lfm_prepare_cover, data)

    @staticmethod
    def _lfm_build_collage(
        covers: list[Optional[Image.Image]],
        rows: int,
        cols: int,
    ) -> Image.Image:
        from PIL import Image

        canvas = Image.new(
            "RGB",
            (cols * _COVER_SIZE, rows * _COVER_SIZE),
            (47, 49, 54),
        )
        for index, cover in enumerate(covers):
            if cover is None:
                continue
            x = (index % cols) * _COVER_SIZE
            y = (index // cols) * _COVER_SIZE
            canvas.paste(cover, (x, y))
        return canvas

    @lastfm.command(
        name="collage",
        aliases=["col", "chart", "art"],
        example="@voby 3x3 7d",
        description="Build a collage from a member's top albums",
    )
    async def lastfm_collage(
        self,
        ctx: Context,
        member: str = None,
        size: str = None,
        *,
        period: str = "7day",
    ) -> None:
        """Build a collage from a member's top albums"""
        if member and self._lfm_valid_size(member):
            if size is None:
                size = member
                member = None
            elif self._lfm_is_period(size):
                period = size
                size = member
                member = None
        if member and self._lfm_is_period(member) and size is None:
            period = member
            member = None
        if size and self._lfm_is_period(size) and self._lfm_parse_period(period) == "7day":
            period = size
            size = None
        if member:
            try:
                target = await commands.MemberConverter().convert(ctx, member)
            except commands.MemberNotFound:
                return await ctx.warn("I couldn't find that **member**.")
        else:
            target = ctx.author
        if size and not self._lfm_valid_size(size):
            return await ctx.warn("Collage size must look like `3x3`, between `2x2` and `10x10`.")
        rows, cols = self._lfm_parse_collage_size(size)
        size_text = f"{rows}x{cols}"
        normalized = self._lfm_parse_period(period)
        account = await self._lfm_get_user(ctx, target)
        if account is None:
            return None
        _, username = account
        if username is None:
            return None

        cached = await self.bot.pool.fetchrow(
            """
            SELECT url FROM lastfm_collages
            WHERE user_id = $1 AND period = $2 AND size = $3
              AND created_at > NOW() - INTERVAL '24 hours'
            """,
            target.id,
            normalized,
            size_text,
        )
        if cached:
            cached_path = Path(str(cached["url"]))
            if cached_path.exists():
                return await self._lfm_send_collage(
                    ctx,
                    cached_path,
                    target,
                    size_text,
                    normalized,
                )

        data = await self._lfm_call(
            "user.getTopAlbums",
            user=username,
            period=normalized,
            limit=rows * cols,
        )
        items = self._lfm_tracks((data or {}).get("topalbums", {}).get("album"))
        if not items:
            return await ctx.warn("No top albums were found for that period.")
        await ctx.send(
            embed=Embed(
                color=COLORS.neutral,
                description="Building your **Last.fm** collage...",
            )
        )
        download_sem = asyncio.Semaphore(5)

        async def load_cover(item: dict[str, Any]) -> Optional[Image.Image]:
            artist = self._lfm_track_artist(item)
            album = str(item.get("name") or "")
            if not artist or not album:
                return None
            async with download_sem:
                return await self._lfm_fetch_cover(
                    artist,
                    album,
                    self._lfm_image(item),
                )

        covers = await asyncio.gather(*(load_cover(item) for item in items[: rows * cols]))
        if not any(covers):
            return await ctx.warn("No album artwork could be downloaded.")
        canvas = await asyncio.to_thread(self._lfm_build_collage, list(covers), rows, cols)
        self._lfm_collage_dir.mkdir(parents=True, exist_ok=True)
        path = self._lfm_collage_dir / f"{target.id}_{normalized}_{size_text}.png"
        await asyncio.to_thread(canvas.save, path, "PNG")
        await self.bot.pool.execute(
            """
            INSERT INTO lastfm_collages (user_id, period, size, url, created_at)
            VALUES ($1, $2, $3, $4, NOW())
            ON CONFLICT (user_id, period, size)
            DO UPDATE SET url = EXCLUDED.url, created_at = NOW()
            """,
            target.id,
            normalized,
            size_text,
            str(path),
        )
        await self._lfm_send_collage(ctx, path, target, size_text, normalized)

    async def _lfm_send_collage(
        self,
        ctx: Context,
        path: Path,
        target: discord.abc.User,
        size: str,
        period: str,
    ) -> None:
        file = discord.File(str(path), filename=path.name)
        embed = Embed(
            color=COLORS.neutral,
            title=f"{size} collage for {target.display_name}",
            description=f"Top albums from {_PERIOD_LABELS[period]}.",
        )
        embed.set_image(url=f"attachment://{path.name}")
        embed.set_footer(text="Last.fm")
        await ctx.send(embed=embed, file=file)

    @lastfm.command(
        name="url",
        aliases=["changeartwork"],
        example="Radiohead - In Rainbows https://example.com/cover.png",
        description="Submit custom album artwork",
    )
    async def lastfm_url(self, ctx: Context, *, value: str) -> None:
        """Submit custom album artwork"""
        parts = value.split()
        if len(parts) < 3:
            return await ctx.warn(
                "Provide an **artist**, **album**, and image **URL**."
            )
        url = parts[-1]
        artist, album = self._lfm_split_pair(" ".join(parts[:-1]))
        if not artist or not album:
            return await ctx.warn("Provide an **artist** and **album**.")
        parsed = urlparse(url)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            return await ctx.warn("Provide a valid **http** or **https** image URL.")
        await self.bot.pool.execute(
            """
            INSERT INTO lastfm_custom_artwork
                (artist, album, url, submitter_id, votes)
            VALUES ($1, $2, $3, $4, 0)
            ON CONFLICT (artist, album)
            DO UPDATE SET
                url = EXCLUDED.url,
                submitter_id = EXCLUDED.submitter_id,
                votes = 0
            """,
            artist,
            album,
            url,
            ctx.author.id,
        )
        await ctx.approve(
            f"Artwork submitted. Use `{ctx.clean_prefix}lastfm vote {artist} - {album}` to vote for it."
        )

    @lastfm.command(
        name="vote",
        example="Radiohead - In Rainbows",
        description="Vote for custom album artwork",
    )
    async def lastfm_vote(self, ctx: Context, *, query: str) -> None:
        """Vote for custom album artwork"""
        artist, album = self._lfm_split_pair(query)
        if not artist or not album:
            return await ctx.warn("Provide an **artist** and **album**.")
        votes = await self.bot.pool.fetchval(
            """
            UPDATE lastfm_custom_artwork
            SET votes = votes + 1
            WHERE LOWER(artist) = LOWER($1) AND LOWER(album) = LOWER($2)
            RETURNING votes
            """,
            artist,
            album,
        )
        if votes is None:
            return await ctx.warn("No custom artwork has been submitted for that album.")
        if votes >= 5:
            return await ctx.approve(
                f"That artwork now has **{votes:,}** votes and is the **default**."
            )
        await ctx.approve(f"That artwork now has **{votes:,}** votes.")

    @lastfm.command(
        name="react",
        aliases=["reaction", "reactions"],
        example="👍 👎",
        description="Set the server's now playing reactions",
    )
    @has_permissions(manage_guild=True)
    async def lastfm_react(self, ctx: Context, upvote: str, downvote: str) -> None:
        """Set the server's now playing reactions"""
        if ctx.guild is None:
            return await ctx.warn("This command can only be used in a server.")
        try:
            for reaction in (upvote, downvote):
                await ctx.message.add_reaction(reaction)
        except discord.HTTPException:
            return await ctx.warn(
                "One of those reactions is invalid or unavailable to this bot."
            )
        await self.bot.pool.execute(
            """
            INSERT INTO lastfm_react (guild_id, upvote, downvote)
            VALUES ($1, $2, $3)
            ON CONFLICT (guild_id)
            DO UPDATE SET upvote = EXCLUDED.upvote, downvote = EXCLUDED.downvote
            """,
            ctx.guild.id,
            upvote,
            downvote,
        )
        await ctx.approve(f"Set server reactions to {upvote} and {downvote}.")

    @lastfm.group(
        name="customcommand",
        aliases=["cc"],
        invoke_without_command=True,
        example="add npp",
        description="Manage personal now playing aliases",
    )
    async def lastfm_customcommand(self, ctx: Context) -> None:
        """Manage personal now playing aliases"""
        await ctx.send_help(ctx.command)

    def _lfm_static_name_taken(self, name: str) -> bool:
        dynamic_ids = {id(command) for command in self._lfm_custom_commands.values()}
        for command in self.bot.walk_commands():
            if id(command) in dynamic_ids:
                continue
            if command.name.lower() == name:
                return True
            if any(alias.lower() == name for alias in command.aliases):
                return True
        return False

    async def _lfm_install_custom_command(self, name: str) -> None:
        name = name.lower()
        if name in self._lfm_custom_commands:
            return
        if not _TRACK_RE.match(name) or self._lfm_static_name_taken(name):
            logger.warning("Skipped Last.fm custom command that collides: {}", name)
            return
        command = Command(
            self._lfm_custom_command_callback,
            name=name,
            description="Show a personal Last.fm now playing alias",
            extras={"example": "[member]"},
        )
        command.cog = self
        self.bot.add_command(command)
        self._lfm_custom_commands[name] = command

    async def _lfm_sync_custom_commands(self) -> None:
        rows = await self.bot.pool.fetch(
            "SELECT DISTINCT LOWER(command) AS command FROM lastfm_custom_commands"
        )
        names = {str(row["command"]) for row in rows if row["command"]}
        for name in sorted(names - set(self._lfm_custom_commands)):
            await self._lfm_install_custom_command(name)
        for name in set(self._lfm_custom_commands) - names:
            command = self._lfm_custom_commands.pop(name, None)
            if command is not None:
                self.bot.remove_command(name)

    async def _lfm_custom_command_callback(
        self,
        ctx: Context,
        member: discord.Member = None,
    ) -> None:
        if not await self._lfm_require_key(ctx):
            return None
        if ctx.guild is None:
            return await ctx.warn("This command can only be used in a server.")
        rows = await self.bot.pool.fetch(
            """
            SELECT user_id, public FROM lastfm_custom_commands
            WHERE guild_id = $1 AND LOWER(command) = LOWER($2)
            ORDER BY (user_id = $3) DESC, public DESC
            """,
            ctx.guild.id,
            ctx.command.name,
            ctx.author.id,
        )
        if not rows:
            return await ctx.warn("That custom command does not exist in this server.")
        row = rows[0]
        if not row["public"] and row["user_id"] != ctx.author.id:
            return await ctx.warn("That custom command is **private**.")
        owner = ctx.guild.get_member(row["user_id"])
        if owner is None:
            return await ctx.warn("The owner of that custom command is no longer in this server.")
        await self._lfm_send_nowplaying(ctx, member or owner)

    @lastfm_customcommand.command(
        name="add",
        aliases=["set", "create"],
        example="npp",
        description="Create a personal now playing alias",
    )
    async def lastfm_customcommand_add(self, ctx: Context, command: str) -> None:
        """Create a personal now playing alias"""
        if ctx.guild is None:
            return await ctx.warn("This command can only be used in a server.")
        name = command.lower()
        if not _TRACK_RE.match(name):
            return await ctx.warn("Use up to 32 letters, numbers, underscores, or hyphens.")
        blacklisted = await self.bot.pool.fetchval(
            """
            SELECT EXISTS(
                SELECT 1 FROM lastfm_custom_command_blacklist
                WHERE guild_id = $1 AND user_id = $2
            )
            """,
            ctx.guild.id,
            ctx.author.id,
        )
        if blacklisted:
            return await ctx.warn("You are **blacklisted** from creating custom commands.")
        if self._lfm_static_name_taken(name):
            return await ctx.warn("That name is already a **built-in** command.")
        taken = await self.bot.pool.fetchval(
            """
            SELECT EXISTS(
                SELECT 1 FROM lastfm_custom_commands
                WHERE guild_id = $1 AND LOWER(command) = $2 AND user_id <> $3
            )
            """,
            ctx.guild.id,
            name,
            ctx.author.id,
        )
        if taken:
            return await ctx.warn("That custom command name is already **in use**.")
        await self.bot.pool.execute(
            """
            INSERT INTO lastfm_custom_commands (guild_id, user_id, command, public)
            VALUES ($1, $2, $3, FALSE)
            ON CONFLICT (guild_id, user_id)
            DO UPDATE SET command = EXCLUDED.command
            """,
            ctx.guild.id,
            ctx.author.id,
            name,
        )
        await self._lfm_sync_custom_commands()
        await ctx.approve(
            f"Created custom command `{ctx.clean_prefix}{name}`. Mention a member to use theirs."
        )

    @lastfm_customcommand.command(
        name="list",
        aliases=["ls"],
        example="",
        description="List custom commands in this server",
    )
    @has_permissions(manage_guild=True)
    async def lastfm_customcommand_list(self, ctx: Context) -> None:
        """List custom commands in this server"""
        if ctx.guild is None:
            return await ctx.warn("This command can only be used in a server.")
        rows = await self.bot.pool.fetch(
            """
            SELECT user_id, command, public FROM lastfm_custom_commands
            WHERE guild_id = $1 ORDER BY command
            """,
            ctx.guild.id,
        )
        if not rows:
            return await ctx.warn("No custom commands exist in this server.")
        lines = [
            f"{self._lfm_mention(ctx, row['user_id'])} • "
            f"`{ctx.clean_prefix}{row['command']}` • "
            f"{'public' if row['public'] else 'private'}"
            for row in rows
        ]
        pages = [
            Embed(
                color=COLORS.neutral,
                title="Custom commands",
                description="\n".join(lines[index : index + 20]),
            )
            for index in range(0, len(lines), 20)
        ]
        await ctx.paginate(pages)

    @lastfm_customcommand.command(
        name="reset",
        example="",
        description="Delete every custom command in this server",
    )
    @has_permissions(manage_guild=True)
    async def lastfm_customcommand_reset(self, ctx: Context) -> None:
        """Delete every custom command in this server"""
        if ctx.guild is None:
            return await ctx.warn("This command can only be used in a server.")
        deleted = await self.bot.pool.fetchval(
            """
            WITH deleted AS (
                DELETE FROM lastfm_custom_commands
                WHERE guild_id = $1 RETURNING 1
            )
            SELECT COUNT(*) FROM deleted
            """,
            ctx.guild.id,
        )
        await self._lfm_sync_custom_commands()
        await ctx.approve(f"Deleted **{int(deleted or 0):,}** custom command(s).")

    @lastfm_customcommand.command(
        name="cleanup",
        example="",
        description="Delete custom commands owned by departed members",
    )
    @has_permissions(administrator=True)
    async def lastfm_customcommand_cleanup(self, ctx: Context) -> None:
        """Delete custom commands owned by departed members"""
        if ctx.guild is None:
            return await ctx.warn("This command can only be used in a server.")
        member_ids = [member.id for member in ctx.guild.members]
        deleted = await self.bot.pool.fetchval(
            """
            WITH deleted AS (
                DELETE FROM lastfm_custom_commands
                WHERE guild_id = $1
                  AND NOT (user_id = ANY($2::bigint[]))
                RETURNING 1
            )
            SELECT COUNT(*) FROM deleted
            """,
            ctx.guild.id,
            member_ids,
        )
        await self._lfm_sync_custom_commands()
        await ctx.approve(f"Cleaned up **{int(deleted or 0):,}** custom command(s).")

    @lastfm_customcommand.command(
        name="remove",
        example="@voby",
        description="Remove a member's custom command",
    )
    @has_permissions(manage_guild=True)
    async def lastfm_customcommand_remove(
        self,
        ctx: Context,
        member: discord.Member,
    ) -> None:
        """Remove a member's custom command"""
        if ctx.guild is None:
            return await ctx.warn("This command can only be used in a server.")
        deleted = await self.bot.pool.fetchval(
            """
            DELETE FROM lastfm_custom_commands
            WHERE guild_id = $1 AND user_id = $2
            RETURNING command
            """,
            ctx.guild.id,
            member.id,
        )
        if not deleted:
            return await ctx.warn(f"**{member.display_name}** has no custom command.")
        await self._lfm_sync_custom_commands()
        await ctx.approve(f"Removed `{ctx.clean_prefix}{deleted}` from {member.mention}.")

    @lastfm_customcommand.command(
        name="public",
        example="npp",
        description="Toggle whether a custom command is public",
    )
    @has_permissions(manage_guild=True)
    async def lastfm_customcommand_public(self, ctx: Context, command: str) -> None:
        """Toggle whether a custom command is public"""
        if ctx.guild is None:
            return await ctx.warn("This command can only be used in a server.")
        rows = await self.bot.pool.fetch(
            """
            UPDATE lastfm_custom_commands
            SET public = NOT public
            WHERE guild_id = $1 AND LOWER(command) = LOWER($2)
            RETURNING user_id, public
            """,
            ctx.guild.id,
            command,
        )
        if not rows:
            return await ctx.warn("That custom command does not exist in this server.")
        states = ", ".join(
            f"{self._lfm_mention(ctx, row['user_id'])} "
            f"{'public' if row['public'] else 'private'}"
            for row in rows
        )
        await ctx.approve(f"Toggled `{command}`: {states}.")

    @lastfm_customcommand.group(
        name="blacklist",
        aliases=["bl"],
        invoke_without_command=True,
        example="@ethan",
        description="Prevent a member from creating custom commands",
    )
    @has_permissions(manage_guild=True)
    async def lastfm_customcommand_blacklist(
        self,
        ctx: Context,
        member: discord.Member = None,
    ) -> None:
        """Prevent a member from creating custom commands"""
        if ctx.guild is None:
            return await ctx.warn("This command can only be used in a server.")
        if member is None:
            return await ctx.send_help(ctx.command)
        await self.bot.pool.execute(
            """
            INSERT INTO lastfm_custom_command_blacklist (guild_id, user_id)
            VALUES ($1, $2)
            ON CONFLICT (guild_id, user_id) DO NOTHING
            """,
            ctx.guild.id,
            member.id,
        )
        await self.bot.pool.execute(
            """
            DELETE FROM lastfm_custom_commands
            WHERE guild_id = $1 AND user_id = $2
            """,
            ctx.guild.id,
            member.id,
        )
        await self._lfm_sync_custom_commands()
        await ctx.approve(f"{member.mention} is **blacklisted** from custom commands.")

    @lastfm_customcommand_blacklist.command(
        name="list",
        aliases=["view"],
        example="",
        description="List members blacklisted from custom commands",
    )
    @has_permissions(manage_guild=True)
    async def lastfm_customcommand_blacklist_list(self, ctx: Context) -> None:
        """List members blacklisted from custom commands"""
        if ctx.guild is None:
            return await ctx.warn("This command can only be used in a server.")
        rows = await self.bot.pool.fetch(
            """
            SELECT user_id FROM lastfm_custom_command_blacklist
            WHERE guild_id = $1 ORDER BY user_id
            """,
            ctx.guild.id,
        )
        if not rows:
            return await ctx.warn("No members are blacklisted from custom commands.")
        lines = [self._lfm_mention(ctx, row["user_id"]) for row in rows]
        pages = [
            Embed(
                color=COLORS.neutral,
                title="Custom command blacklist",
                description="\n".join(lines[index : index + 20]),
            )
            for index in range(0, len(lines), 20)
        ]
        await ctx.paginate(pages)


Lastfm.__cog_name__ = "Last.fm"


async def setup(bot) -> None:
    await bot.add_cog(Lastfm(bot))
