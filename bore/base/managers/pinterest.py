from __future__ import annotations

import asyncio
import json
import re
import time
from typing import Any, Optional
from urllib.parse import urlparse

import aiohttp
from loguru import logger

USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"
)

_HEADERS = {
    "User-Agent": USER_AGENT,
    "X-Requested-With": "XMLHttpRequest",
    "X-Pinterest-AppState": "active",
    "Accept": "application/json, text/javascript, */*; q=0.01",
    "Referer": "https://www.pinterest.com/",
}

_COOLDOWN_UNTIL = 0.0

_IMAGE_ORDER = ("orig", "736x", "564x", "474x", "236x", "170x")


def _resolve_image_url(raw: dict) -> Optional[str]:
    images = raw.get("images")
    if not isinstance(images, dict):
        return None
    for size in _IMAGE_ORDER:
        entry = images.get(size)
        if isinstance(entry, dict):
            url = entry.get("url")
            if isinstance(url, str) and url:
                return url
        elif isinstance(entry, str) and entry:
            return entry
    return None


def _get_nested_str(container: Any, *keys: str) -> Optional[str]:
    cur = container
    for key in keys:
        if not isinstance(cur, dict):
            return None
        cur = cur.get(key)
    return cur if isinstance(cur, str) and cur else None


def _coerce_int(value: Any) -> int:
    if isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return value
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


class PinterestScraper:
    """Stateless Pinterest scraper. Caches successful results briefly to
    avoid spamming the API (per-instance in-memory TTL cache)."""

    _CACHE_TTL = 300
    _CACHE_NEG_TTL = 30
    _CACHE_MAX = 500

    def __init__(self, session: aiohttp.ClientSession) -> None:
        self._session = session
        self._sem = asyncio.Semaphore(1)
        self._last_request = 0.0
        self._seeded = False
        self._csrf_token: Optional[str] = None
        # key -> (expires_monotonic, value)
        self._cache: dict[str, tuple[float, Any]] = {}

    # -- cache ------------------------------------------------------
    def _cache_get(self, key: str) -> Any:
        entry = self._cache.get(key)
        if entry is None:
            return None
        expires, value = entry
        if time.monotonic() >= expires:
            self._cache.pop(key, None)
            return None
        logger.debug("pinterest cache hit: {}", key)
        return value

    def _cache_set(self, key: str, value: Any, ttl: float) -> None:
        if len(self._cache) >= self._CACHE_MAX:
            # Evict the oldest entry (dict order ~ insertion).
            self._cache.pop(next(iter(self._cache)), None)
        self._cache[key] = (time.monotonic() + ttl, value)

    # -- low level ----------------------------------------------------
    async def _ensure_seeded(self, force: bool = False) -> None:
        if self._seeded and not force:
            return
        self._seeded = True
        try:
            async with self._sem:
                await self._respect_spacing()
                async with self._session.get(
                    "https://www.pinterest.com/",
                    headers={"User-Agent": USER_AGENT},
                    timeout=aiohttp.ClientTimeout(total=15),
                ) as response:
                    logger.debug("pinterest seed fetched HTTP {}", response.status)
                    # Preferred: Set-Cookie header (works on any jar/session).
                    for raw in response.headers.getall("Set-Cookie", []):
                        m = re.search(r"csrftoken=([^;]+)", raw)
                        if m:
                            self._csrf_token = m.group(1)
                            break
                    if not self._csrf_token:
                        try:
                            for cookie in self._session.cookie_jar:
                                if cookie.key == "csrftoken":
                                    self._csrf_token = cookie.value
                                    break
                        except (AttributeError, TypeError):
                            pass
        except Exception as exc:
            logger.warning("pinterest seed failed: {}", exc)

    async def _respect_spacing(self) -> None:
        global _COOLDOWN_UNTIL
        now = time.monotonic()
        if now < _COOLDOWN_UNTIL:
            await asyncio.sleep(_COOLDOWN_UNTIL - now)
            now = time.monotonic()
        elapsed = now - self._last_request
        if elapsed < 1.5:
            await asyncio.sleep(1.5 - elapsed)
        self._last_request = time.monotonic()

    async def _fetch(self, url: str, params: Optional[dict] = None, as_json: bool = True) -> Any:
        failures = 0
        csrf_retry = False
        while failures < 3:
            await self._ensure_seeded()
            try:
                async with self._sem:
                    await self._respect_spacing()
                    if as_json:
                        # Resource endpoints require POST + csrftoken (GET returns 403).
                        headers = dict(_HEADERS)
                        data_json = params.get("data") if isinstance(params, dict) else None
                        form: dict[str, str] = {}
                        if data_json is not None:
                            form["data"] = data_json
                        if self._csrf_token:
                            form["csrfmiddlewaretoken"] = self._csrf_token
                            headers["X-CSRFToken"] = self._csrf_token
                        ctx = self._session.post(url, data=form, headers=headers, timeout=aiohttp.ClientTimeout(total=15))
                    else:
                        ctx = self._session.get(url, params=params, headers=_HEADERS, timeout=aiohttp.ClientTimeout(total=15))
                    async with ctx as response:
                        if response.status == 429:
                            failures += 1
                            logger.warning("pinterest rate limited (429) for {}", url)
                            if failures == 1:
                                await asyncio.sleep(30)
                                continue
                            global _COOLDOWN_UNTIL
                            _COOLDOWN_UNTIL = time.monotonic() + 300
                            return None
                        if response.status == 403 and as_json and not csrf_retry:
                            csrf_retry = True
                            await response.read()
                            # Reseed on next iteration (outside the semaphore).
                            self._seeded = False
                            self._csrf_token = None
                            continue
                        if response.status != 200:
                            logger.warning("pinterest returned HTTP {} for {}", response.status, url)
                            return None
                        if as_json:
                            data = await response.json(content_type=None)
                            if not isinstance(data, dict):
                                logger.warning("pinterest returned non-dict JSON for {}", url)
                                return None
                            logger.debug("pinterest fetched {}", url)
                            return data
                        text = await response.text()
                        logger.debug("pinterest fetched (text) {}", url)
                        return text
            except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
                failures += 1
                logger.warning("pinterest request failed for {}: {}", url, exc)
                if failures >= 3:
                    break
        return None

    async def _request(self, url: str, params: Optional[dict] = None) -> Optional[dict]:
        try:
            result = await self._fetch(url, params=params, as_json=True)
            return result if isinstance(result, dict) else None
        except Exception as exc:
            logger.warning("pinterest _request failed for {}: {}", url, exc)
            return None

    async def _request_text(self, url: str, params: Optional[dict] = None) -> Optional[str]:
        try:
            result = await self._fetch(url, params=params, as_json=False)
            return result if isinstance(result, str) else None
        except Exception as exc:
            logger.warning("pinterest _request_text failed for {}: {}", url, exc)
            return None

    # -- normalisation -------------------------------------------------
    def _normalise_pin(self, raw: Any) -> Optional[dict]:
        if not isinstance(raw, dict):
            return None
        pin_id = raw.get("id")
        if pin_id is None:
            return None
        pin_id = str(pin_id)
        image_url = _resolve_image_url(raw)
        if not image_url:
            return None
        link = raw.get("link") if isinstance(raw.get("link"), str) else None
        domain = raw.get("domain") if isinstance(raw.get("domain"), str) else None
        if not domain and link:
            try:
                domain = urlparse(link).netloc or None
            except ValueError:
                domain = None
        board_name = _get_nested_str(raw, "board", "name") or raw.get("board_name")
        if not isinstance(board_name, str):
            board_name = None
        pinner_username = (
            _get_nested_str(raw, "pinner", "username")
            or _get_nested_str(raw, "pinner", "display_name")
            or raw.get("pinner_username")
        )
        if not isinstance(pinner_username, str):
            pinner_username = None
        title = raw.get("title") if isinstance(raw.get("title"), str) else None
        description = raw.get("description") if isinstance(raw.get("description"), str) else None
        return {
            "id": pin_id,
            "title": title,
            "description": description,
            "link": link,
            "image_url": image_url,
            "board_name": board_name,
            "pinner_username": pinner_username,
            "domain": domain,
        }

    def _extract_pins_from_results(self, results_list: Any, cap: int = 25) -> list[dict]:
        pins: list[dict] = []
        seen: set[str] = set()

        def visit(node: Any) -> None:
            if len(pins) >= cap:
                return
            if isinstance(node, list):
                for item in node:
                    visit(item)
                    if len(pins) >= cap:
                        return
                return
            if not isinstance(node, dict):
                return
            if "images" in node and "id" in node:
                pin = self._normalise_pin(node)
                if pin and pin["id"] not in seen:
                    seen.add(pin["id"])
                    pins.append(pin)
                    return
            if "items" in node:
                visit(node.get("items"))
                return
            if "results" in node:
                visit(node.get("results"))
            # ignore other dict shapes

        visit(results_list)
        return pins

    @staticmethod
    def _unwrap_data(payload: Any) -> Optional[dict]:
        if not isinstance(payload, dict):
            logger.debug("pinterest response keys (non-dict): {}", type(payload).__name__ if payload is not None else None)
            return None
        rr = payload.get("resource_response")
        data = rr.get("data") if isinstance(rr, dict) else None
        if not isinstance(data, dict):
            logger.debug("pinterest response top-level keys: {}", list(payload.keys()))
            if isinstance(rr, dict):
                logger.debug("pinterest resource_response keys: {}", list(rr.keys()))
            return None
        return data

    def _normalise_board(self, raw: Any, username: str) -> Optional[dict]:
        if not isinstance(raw, dict):
            return None
        name = raw.get("name")
        if not isinstance(name, str) or not name:
            return None
        slug = raw.get("slug") if isinstance(raw.get("slug"), str) else name.lower().replace(" ", "-")
        board_id = str(raw.get("id")) if raw.get("id") is not None else None
        cover = _resolve_image_url(raw)
        if not cover:
            cover = _get_nested_str(raw, "cover", "image_url") or _get_nested_str(raw, "cover", "url")
        pin_count = _coerce_int(raw.get("pin_count", raw.get("pins", 0)))
        description = raw.get("description") if isinstance(raw.get("description"), str) else None
        return {
            "id": board_id,
            "name": name,
            "slug": slug,
            "url": f"https://www.pinterest.com/{username}/{slug}/",
            "pin_count": pin_count,
            "cover_url": cover,
            "description": description,
        }

    # -- public API (never raises) -------------------------------------
    async def resolve_user(self, username: str) -> Optional[dict]:
        try:
            username = (username or "").strip().lstrip("@")
            if not username:
                return None
            cache_key = f"user:{username.lower()}"
            cached = self._cache_get(cache_key)
            if isinstance(cached, dict):
                return dict(cached)
            html = await self._request_text(f"https://www.pinterest.com/{username}/")
            if not html:
                return None
            match = re.search(r'"user":\{"id":"(\d+)"', html)
            if not match:
                match = re.search(r'"id":"(\d+)","username":"' + re.escape(username) + r'"', html)
            user_id: Optional[str] = match.group(1) if match else None
            if user_id is None:
                # Current Pinterest HTML embeds users as owner objects:
                # "owner":{...,"username":"nasa",...,"id":"142567..."}
                # Search a window around each username occurrence.
                for um in re.finditer(r'"username"\s*:\s*"' + re.escape(username) + r'"', html):
                    window = html[max(0, um.start() - 600):um.start() + 600]
                    im = re.search(r'"id"\s*:\s*"(\d+)"', window)
                    if im:
                        user_id = im.group(1)
                        break
            if user_id is None:
                logger.warning("pinterest resolve_user: could not parse user id for {}", username)
                return None
            data_json = json.dumps({"options": {"username": username, "field_set_key": "profile"}, "context": {}})
            payload = await self._request(
                "https://www.pinterest.com/resource/UserResource/get/",
                params={"source_url": f"/{username}/", "data": data_json},
            )
            profile_data = self._unwrap_data(payload) if payload is not None else None
            result: dict[str, Any] = {
                "id": user_id,
                "username": username,
                "full_name": None,
                "about": None,
                "follower_count": 0,
                "following_count": 0,
                "pin_count": 0,
                "avatar_url": None,
                "website_url": None,
            }
            if profile_data is None:
                # Fallback: scrape visible counts/name/avatar from profile HTML.
                fm = re.search(r'"username"\s*:\s*"' + re.escape(username) + r'".*?"full_name"\s*:\s*"([^"]*)"', html, re.DOTALL)
                if fm:
                    result["full_name"] = fm.group(1) or None
                else:
                    fm2 = re.search(r'"full_name"\s*:\s*"([^"]*)".*?"username"\s*:\s*"' + re.escape(username) + r'"', html, re.DOTALL)
                    if fm2:
                        result["full_name"] = fm2.group(1) or None
                # Take the first following_count in the page (profile block).
                fol = re.search(r'"following_count"\s*:\s*(\d+)', html)
                if fol:
                    result["following_count"] = _coerce_int(fol.group(1))
                # The profile user object appears before boards; its
                # follower_count is the first occurrence after the username.
                um2 = re.search(r'"username"\s*:\s*"' + re.escape(username) + r'"', html, re.DOTALL)
                if um2 is not None:
                    wins = re.findall(r'"follower_count"\s*:\s*(\d+)', html[um2.start():um2.start() + 2000])
                    if wins:
                        result["follower_count"] = _coerce_int(wins[0])
                av = re.search(r'"image_(?:xlarge|large)_url"\s*:\s*"(https://[^"]+)"', html)
                if av:
                    result["avatar_url"] = av.group(1)
                self._cache_set(cache_key, dict(result), self._CACHE_TTL if result.get("follower_count") else self._CACHE_NEG_TTL)
                return result
            result["full_name"] = profile_data.get("full_name") or profile_data.get("display_name")
            result["username"] = profile_data.get("username") or username
            result["about"] = profile_data.get("about")
            result["follower_count"] = _coerce_int(profile_data.get("follower_count"))
            result["following_count"] = _coerce_int(profile_data.get("following_count"))
            result["pin_count"] = _coerce_int(profile_data.get("pin_count"))
            result["avatar_url"] = profile_data.get("image_xlarge_url") or profile_data.get("image_large_url")
            result["website_url"] = profile_data.get("website_url")
            logger.debug("pinterest resolve_user success for {}", username)
            self._cache_set(cache_key, dict(result), self._CACHE_TTL)
            return result
        except Exception as exc:
            logger.warning("pinterest resolve_user failed for {}: {}", username, exc)
            return None

    async def user_pins(self, username: str, count: int = 25, bookmark: Optional[str] = None) -> tuple[list[dict], Optional[str]]:
        cache_key = None
        try:
            if bookmark is None:
                cache_key = f"userpins:{username.lower()}:{count}"
                cached = self._cache_get(cache_key)
                if cached is not None:
                    return ([dict(p) for p in cached[0]], cached[1])
            user = await self.resolve_user(username)
            if not user or not user.get("id"):
                return ([], None)
            data_json = json.dumps({"options": {"user_id": user["id"], "field_set_key": "profile_activity", "is_own_profile_pages": True}, "context": {}})
            payload = await self._request(
                "https://www.pinterest.com/resource/UserActivityResource/get/",
                params={"source_url": f"/{username}/pins/", "data": data_json},
            )
            if payload is None:
                return ([], None)
            data = self._unwrap_data(payload)
            if data is None:
                return ([], None)
            results = data.get("results", data)
            pins = self._extract_pins_from_results(results, cap=count)
            bm = data.get("bookmark") if isinstance(data.get("bookmark"), str) else None
            logger.debug("pinterest user_pins fetched {} pins for {}", len(pins), username)
            if cache_key:
                self._cache_set(cache_key, ([dict(p) for p in pins], bm), self._CACHE_TTL if pins else self._CACHE_NEG_TTL)
            return (pins, bm)
        except Exception as exc:
            logger.warning("pinterest user_pins failed for {}: {}", username, exc)
            return ([], None)

    async def user_boards(self, username: str) -> list[dict]:
        cache_key = None
        try:
            username = (username or "").strip().lstrip("@")
            if not username:
                return []
            cache_key = f"boards:{username.lower()}"
            cached = self._cache_get(cache_key)
            if isinstance(cached, list):
                return [dict(b) for b in cached]
            user = await self.resolve_user(username)
            if not user or not user.get("id"):
                return []
            data_json = json.dumps({"options": {"username": username, "field_set_key": "profile_boards", "is_own_profile_pages": True}, "context": {}})
            payload = await self._request(
                "https://www.pinterest.com/resource/UserBoardsResource/get/",
                params={"source_url": f"/{username}/boards/", "data": data_json},
            )
            if payload is None:
                return []
            data = self._unwrap_data(payload)
            if data is None:
                return []
            raw_list = data.get("results") if isinstance(data.get("results"), list) else data
            if isinstance(raw_list, dict):
                raw_list = raw_list.get("results") or raw_list.get("items") or [raw_list]
            if not isinstance(raw_list, list):
                logger.debug("pinterest user_boards unexpected shape, data keys: {}", list(data.keys()))
                return []
            boards = []
            for item in raw_list:
                board = self._normalise_board(item, username)
                if board:
                    boards.append(board)
            logger.debug("pinterest user_boards fetched {} boards for {}", len(boards), username)
            if cache_key:
                self._cache_set(cache_key, [dict(b) for b in boards], self._CACHE_TTL if boards else self._CACHE_NEG_TTL)
            return boards
        except Exception as exc:
            logger.warning("pinterest user_boards failed for {}: {}", username, exc)
            return []

    async def board_pins(self, board_url_or_slug: str, count: int = 25, bookmark: Optional[str] = None) -> tuple[list[dict], Optional[str]]:
        cache_key = None
        try:
            raw = (board_url_or_slug or "").strip()
            if not raw:
                return ([], None)
            if bookmark is None:
                cache_key = f"boardpins:{raw.lower()}:{count}"
                cached = self._cache_get(cache_key)
                if cached is not None:
                    return ([dict(p) for p in cached[0]], cached[1])
            if raw.startswith("http"):
                path = urlparse(raw).path.strip("/")
                parts = [p for p in path.split("/") if p]
            else:
                parts = [p for p in raw.strip("/").split("/") if p]
            if len(parts) < 2:
                logger.warning("pinterest board_pins: invalid board reference {}", raw)
                return ([], None)
            username, slug = parts[0], parts[1]
            data_json = json.dumps({"options": {"slug": slug, "username": username, "field_set_key": "board"}, "context": {}})
            payload = await self._request(
                "https://www.pinterest.com/resource/BoardResource/get/",
                params={"source_url": f"/{username}/{slug}/", "data": data_json},
            )
            if payload is None:
                return ([], None)
            data = self._unwrap_data(payload)
            if data is None:
                return ([], None)
            board_id = data.get("id")
            if board_id is None:
                logger.debug("pinterest board_pins: missing board id for {}", raw)
                return ([], None)
            feed_options: dict[str, Any] = {"board_id": str(board_id), "field_set_key": "board_feed", "page_size": count}
            if bookmark:
                feed_options["bookmarks"] = [bookmark]
            feed_json = json.dumps({"options": feed_options, "context": {}})
            feed_payload = await self._request(
                "https://www.pinterest.com/resource/BoardFeedResource/get/",
                params={"source_url": f"/{username}/{slug}/", "data": feed_json},
            )
            if feed_payload is None:
                return ([], None)
            feed_data = self._unwrap_data(feed_payload)
            if feed_data is None:
                return ([], None)
            results = feed_data.get("results", feed_data)
            pins = self._extract_pins_from_results(results, cap=count)
            bm = feed_data.get("bookmark") if isinstance(feed_data.get("bookmark"), str) else None
            logger.debug("pinterest board_pins fetched {} pins for {}", len(pins), raw)
            if cache_key:
                self._cache_set(cache_key, ([dict(p) for p in pins], bm), self._CACHE_TTL if pins else self._CACHE_NEG_TTL)
            return (pins, bm)
        except Exception as exc:
            logger.warning("pinterest board_pins failed for {}: {}", board_url_or_slug, exc)
            return ([], None)

    async def search_pins(self, query: str, count: int = 25, bookmark: Optional[str] = None) -> tuple[list[dict], Optional[str]]:
        cache_key = None
        try:
            query = (query or "").strip()
            if not query:
                return ([], None)
            if bookmark is None:
                cache_key = f"search:{query.lower()}:{count}"
                cached = self._cache_get(cache_key)
                if cached is not None:
                    return ([dict(p) for p in cached[0]], cached[1])
            options: dict[str, Any] = {"query": query, "scope": "pins", "page_size": count, "bookmarks": [bookmark] if bookmark else []}
            data_json = json.dumps({"options": options, "context": {}})
            payload = await self._request(
                "https://www.pinterest.com/resource/BaseSearchResource/get/",
                params={"source_url": f"/search/pins/?q={query}", "data": data_json},
            )
            if payload is None:
                return ([], None)
            data = self._unwrap_data(payload)
            if data is None:
                return ([], None)
            results = data.get("results")
            if results is None:
                logger.debug("pinterest search_pins: no results key, data keys: {}", list(data.keys()))
                return ([], None)
            pins = self._extract_pins_from_results(results, cap=count)
            bm = data.get("bookmark") if isinstance(data.get("bookmark"), str) else None
            logger.debug("pinterest search_pins fetched {} pins for query {}", len(pins), query)
            if cache_key:
                self._cache_set(cache_key, ([dict(p) for p in pins], bm), self._CACHE_TTL if pins else self._CACHE_NEG_TTL)
            return (pins, bm)
        except Exception as exc:
            logger.warning("pinterest search_pins failed for {}: {}", query, exc)
            return ([], None)
