from __future__ import annotations

import asyncio
import os
from typing import Any, Optional

import aiohttp
from loguru import logger

from base.config import CONFIG

_BASE = "https://api.tikwmapi.com"


def _api_key() -> str:
    return (os.environ.get("TIKWM_API_KEY") or CONFIG.TIKWM.API_KEY or "").strip()


def _coerce_int(value: Any) -> int:
    if isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return value
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


class TikTokScraper:
    """TikWM API client (api.tikwmapi.com). Never raises; None/[] on failure."""

    def __init__(self, session: aiohttp.ClientSession) -> None:
        # Shared bot session; never closed by this class.
        self._session = session
        self._sem = asyncio.Semaphore(1)

    # -- low level ----------------------------------------------------
    async def _get(self, path: str, params: dict) -> Any:
        """Return the `data` payload, or None on any failure.

        Transient upstream errors (HTTP 5xx, e.g. /feed/list's flaky 531)
        are retried up to 3 attempts; deterministic ones (4xx, code != 0
        on a 200, e.g. invalid username) return immediately.
        """
        key = _api_key()
        if not key:
            logger.warning("tiktok: no TikWM API key configured")
            return None
        async with self._sem:
            for attempt in range(3):
                try:
                    async with self._session.get(
                        f"{_BASE}{path}",
                        params=params,
                        headers={"x-tikwmapi-key": key, "Accept": "application/json"},
                        timeout=aiohttp.ClientTimeout(total=20),
                    ) as response:
                        if response.status == 429:
                            logger.warning("tiktok: rate limited (429) on {}", path)
                            return None
                        if response.status >= 500:
                            logger.warning("tiktok: HTTP {} on {} (attempt {})", response.status, path, attempt + 1)
                            if attempt < 2:
                                await asyncio.sleep(1.5)
                                continue
                            return None
                        if response.status != 200:
                            logger.warning("tiktok: HTTP {} on {}", response.status, path)
                            return None
                        try:
                            payload = await response.json(content_type=None)
                        except ValueError:
                            logger.warning("tiktok: non-JSON response on {}", path)
                            return None
                except Exception as exc:
                    logger.warning("tiktok: request failed for {} {} (attempt {}): {}", path, params, attempt + 1, exc)
                    if attempt < 2:
                        await asyncio.sleep(1.5)
                        continue
                    return None
                break
        try:
            if not isinstance(payload, dict):
                logger.warning("tiktok: non-dict response on {}", path)
                return None
            if payload.get("code") != 0:
                logger.warning("tiktok: API error on {}: code={} msg={}", path, payload.get("code"), payload.get("msg"))
                return None
            logger.debug("tiktok: fetched {} {}", path, params)
            return payload.get("data")
        except Exception as exc:
            logger.warning("tiktok: request failed for {} {}: {}", path, params, exc)
            return None

    # -- normalisation -------------------------------------------------
    @staticmethod
    def _normalise_video(raw: Any) -> Optional[dict]:
        # Returns None if no id or no cover_url.
        # Photo posts have duration 0 and `play` is an audio URL — play_url
        # is None for those; video_detail (hdplay) covers reposting.
        if not isinstance(raw, dict):
            return None
        video_id = raw.get("id") or raw.get("video_id")
        if video_id is None:
            return None
        video_id = str(video_id)
        cover_url = raw.get("cover") or raw.get("origin_cover")
        if not isinstance(cover_url, str) or not cover_url:
            return None
        author = raw.get("author") if isinstance(raw.get("author"), dict) else {}
        author_username = author.get("unique_id") or author.get("uniqueId") or ""
        author_nickname = author.get("nickname") or author_username
        music_info = raw.get("music_info") if isinstance(raw.get("music_info"), dict) else {}
        duration = _coerce_int(raw.get("duration", 0))
        play_url = raw.get("hdplay") or raw.get("play") or None
        if duration <= 0 or not isinstance(play_url, str) or not play_url:
            play_url = None
        return {
            "id": video_id,
            "url": f"https://www.tiktok.com/@{author_username}/video/{video_id}" if author_username else f"https://www.tiktok.com/video/{video_id}",
            "description": raw.get("title") if isinstance(raw.get("title"), str) else "",
            "author_username": author_username,
            "author_nickname": author_nickname,
            "cover_url": cover_url,
            "play_url": play_url,
            "duration_seconds": duration,
            "created_at": _coerce_int(raw.get("create_time", 0)),
            "stats": {
                "plays": _coerce_int(raw.get("play_count", 0)),
                "likes": _coerce_int(raw.get("digg_count", 0)),
                "comments": _coerce_int(raw.get("comment_count", 0)),
                "shares": _coerce_int(raw.get("share_count", 0)),
            },
            "music_title": music_info.get("title") if isinstance(music_info.get("title"), str) else None,
        }

    @staticmethod
    def _normalise_user(user: Any, stats: Any, fallback_username: str) -> Optional[dict]:
        if not isinstance(user, dict) or user.get("id") is None:
            return None
        if not isinstance(stats, dict):
            stats = {}
        return {
            "id": str(user["id"]),
            "username": user.get("uniqueId") or user.get("unique_id") or fallback_username,
            "nickname": user.get("nickname") or "",
            "signature": user.get("signature") or "",
            "avatar_url": user.get("avatarLarger") or user.get("avatarMedium") or user.get("avatarThumb") or user.get("avatar") or None,
            "verified": bool(user.get("verified", False)),
            "follower_count": _coerce_int(stats.get("followerCount", 0)),
            "following_count": _coerce_int(stats.get("followingCount", 0)),
            "heart_count": _coerce_int(stats.get("heartCount", stats.get("heart", 0))),
            "video_count": _coerce_int(stats.get("videoCount", 0)),
        }

    @staticmethod
    def _normalise_comment(raw: Any) -> Optional[dict]:
        if not isinstance(raw, dict) or raw.get("id") is None:
            return None
        user = raw.get("user") if isinstance(raw.get("user"), dict) else {}
        return {
            "id": str(raw["id"]),
            "author_username": str(user.get("unique_id") or user.get("uniqueId") or user.get("nickname") or ""),
            "text": raw.get("text") if isinstance(raw.get("text"), str) else "",
            "likes": _coerce_int(raw.get("digg_count", 0)),
            "created_at": _coerce_int(raw.get("create_time", 0)),
        }

    def _normalise_list(self, raw_list: Any, count: int) -> list[dict]:
        if not isinstance(raw_list, list):
            if raw_list is not None:
                logger.warning("tiktok: unexpected video list shape: {}", type(raw_list).__name__)
            return []
        videos: list[dict] = []
        for item in raw_list[:count]:
            video = self._normalise_video(item)
            if video:
                videos.append(video)
        return videos

    # -- public API (never raises) -------------------------------------
    async def resolve_user(self, username: str) -> Optional[dict]:
        try:
            username = (username or "").strip().lstrip("@")
            if not username:
                return None
            data = await self._get("/user/info", {"unique_id": username})
            if not isinstance(data, dict):
                return None
            result = self._normalise_user(data.get("user"), data.get("stats"), username)
            if result is None:
                logger.warning("tiktok resolve_user: unexpected shape for {}", username)
            else:
                logger.debug("tiktok resolve_user success for {}", username)
            return result
        except Exception as exc:
            logger.warning("tiktok resolve_user failed for {}: {}", username, exc)
            return None

    async def user_posts(self, username: str, count: int = 20) -> list[dict]:
        try:
            username = (username or "").strip().lstrip("@")
            if not username:
                return []
            data = await self._get("/user/posts", {"unique_id": username, "count": count, "cursor": 0})
            videos = self._normalise_list(data.get("videos") if isinstance(data, dict) else None, count)
            logger.debug("tiktok user_posts fetched {} videos for {}", len(videos), username)
            return videos
        except Exception as exc:
            logger.warning("tiktok user_posts failed for {}: {}", username, exc)
            return []

    async def video_detail(self, url: str) -> Optional[dict]:
        try:
            url = (url or "").strip()
            if not url:
                return None
            # The API accepts canonical URLs, vm./vt. short links, and bare IDs.
            data = await self._get("/", {"url": url, "hd": 1})
            video = self._normalise_video(data)
            if video is None:
                logger.warning("tiktok video_detail: missing video for {}", url)
            else:
                logger.debug("tiktok video_detail success for {}", url)
            return video
        except Exception as exc:
            logger.warning("tiktok video_detail failed for {}: {}", url, exc)
            return None

    async def search_users(self, query: str) -> list[dict]:
        try:
            query = (query or "").strip()
            if not query:
                return []
            data = await self._get("/user/search", {"keywords": query, "count": 10, "cursor": 0})
            users: list[dict] = []
            if isinstance(data, dict):
                for entry in data.get("user_list") or []:
                    if isinstance(entry, dict):
                        user = self._normalise_user(entry.get("user"), entry.get("stats"), query)
                        if user:
                            users.append(user)
            logger.debug("tiktok search_users fetched {} for {}", len(users), query)
            return users
        except Exception as exc:
            logger.warning("tiktok search_users failed for {}: {}", query, exc)
            return []

    async def search_videos(self, query: str) -> list[dict]:
        try:
            query = (query or "").strip()
            if not query:
                return []
            data = await self._get("/feed/search", {"keywords": query, "count": 10, "cursor": 0})
            videos = self._normalise_list(data.get("videos") if isinstance(data, dict) else None, 10)
            logger.debug("tiktok search_videos fetched {} for {}", len(videos), query)
            return videos
        except Exception as exc:
            logger.warning("tiktok search_videos failed for {}: {}", query, exc)
            return []

    async def hashtag_videos(self, tag: str, count: int = 20) -> list[dict]:
        try:
            tag = (tag or "").strip().lstrip("#")
            if not tag:
                return []
            data = await self._get("/challenge/search", {"keywords": tag, "count": 1, "cursor": 0})
            challenges = data.get("challenge_list") if isinstance(data, dict) else None
            if not challenges:
                logger.debug("tiktok hashtag_videos: no challenge for {}", tag)
                return []
            challenge_id = challenges[0].get("id") if isinstance(challenges[0], dict) else None
            if challenge_id is None:
                return []
            posts = await self._get("/challenge/posts", {"challenge_id": challenge_id, "count": count, "cursor": 0})
            videos = self._normalise_list(posts.get("videos") if isinstance(posts, dict) else None, count)
            logger.debug("tiktok hashtag_videos fetched {} videos for {}", len(videos), tag)
            return videos
        except Exception as exc:
            logger.warning("tiktok hashtag_videos failed for {}: {}", tag, exc)
            return []

    async def trending(self) -> list[dict]:
        try:
            # /feed/list returns the videos list directly as `data`.
            data = await self._get("/feed/list", {"region": "US", "count": 20})
            videos = self._normalise_list(data, 20)
            logger.debug("tiktok trending fetched {} videos", len(videos))
            return videos
        except Exception as exc:
            logger.warning("tiktok trending failed: {}", exc)
            return []

    async def comments(self, url: str) -> list[dict]:
        try:
            url = (url or "").strip()
            if not url:
                return []
            data = await self._get("/comment/list", {"url": url, "count": 20, "cursor": 0})
            comments: list[dict] = []
            if isinstance(data, dict):
                for raw in (data.get("comments") or [])[:20]:
                    comment = self._normalise_comment(raw)
                    if comment:
                        comments.append(comment)
            logger.debug("tiktok comments fetched {} for {}", len(comments), url)
            return comments
        except Exception as exc:
            logger.warning("tiktok comments failed for {}: {}", url, exc)
            return []
