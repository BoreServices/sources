from __future__ import annotations

import asyncio
import io
import os
import random
import re
import time
from typing import Any
from urllib.parse import quote

import aiohttp
import discord
from discord.ext import commands
from loguru import logger

from base.config import COLORS, CONFIG
from base.context import Context


FN_API = "https://fortnite-api.com"
FN_PLATFORMS = ("epic", "psn", "xbl")
FN_WINDOWS = ("lifetime", "season")
FN_SERIES = (
    "Marvel",
    "DC",
    "Star Wars",
    "Icon",
    "Gaming Legends",
    "Frozen",
    "Lava",
    "Shadow",
    "Slurp",
    "Dark",
)
FN_RARITY_COLORS = {
    "common": 0x808080,
    "uncommon": 0x1FE91F,
    "rare": 0x4DADFF,
    "epic": 0xB04DFF,
    "legendary": 0xFF8C1A,
    "mythic": 0xFFD700,
    "marvel": 0xED1D24,
    "dc": 0x0078F0,
    "starwars": 0x00B3FF,
    "icon": 0x00B3FF,
    "gaminglegends": 0x8B5CF6,
    "frozen": 0x9EE8F7,
    "lava": 0xFF4500,
    "shadow": 0x3B0E5E,
    "slurp": 0xB3E5FC,
    "dark": 0x1A1A1A,
}

FN_SCHEMA = """
CREATE TABLE IF NOT EXISTS fortnite_links (
    user_id BIGINT PRIMARY KEY,
    epic_name TEXT NOT NULL,
    epic_account_id TEXT,
    platform TEXT NOT NULL DEFAULT 'epic'
        CHECK (platform IN ('epic', 'psn', 'xbl')),
    linked_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS fortnite_links_name ON fortnite_links(LOWER(epic_name));
"""


class FortniteService:
    """Fortnite command mixin. The owning Integration cog supplies self.bot."""

    _fn_http: aiohttp.ClientSession | None = None
    _fn_sem: asyncio.Semaphore | None = None
    _fn_cache: dict[str, tuple[float, dict[str, Any]]] = {}

    async def _fn_ensure_schema(self) -> None:
        await self.bot.pool.execute(FN_SCHEMA)

    async def _fn_close(self) -> None:
        if self._fn_http and not self._fn_http.closed:
            await self._fn_http.close()

    def _fn_session(self) -> aiohttp.ClientSession:
        if self._fn_http is None or self._fn_http.closed:
            self._fn_http = aiohttp.ClientSession(
                headers={"User-Agent": "Borebot/1.0 (Fortnite integration)"}
            )
        return self._fn_http

    def _fn_guard(self) -> asyncio.Semaphore:
        if self._fn_sem is None:
            self._fn_sem = asyncio.Semaphore(3)
        return self._fn_sem

    def _fn_key(self) -> str:
        key = os.environ.get("FORTNITE_API_KEY") or CONFIG.FORTNITE.API_KEY
        return key.strip() if key else ""

    async def _fn_require_key(self, ctx: Context) -> bool:
        if self._fn_key():
            return True
        await ctx.warn("Fortnite **stats** require an **API key**, and none is configured.")
        return False

    async def _fn_api(
        self,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        auth: bool = False,
    ) -> dict[str, Any] | None:
        key = self._fn_key()
        if auth and not key:
            return None
        headers = {"Authorization": key} if auth else {}
        url = f"{FN_API}{path}"
        async with self._fn_guard():
            await asyncio.sleep(0.15)
            try:
                async with self._fn_session().get(
                    url,
                    params=params,
                    headers=headers,
                    timeout=aiohttp.ClientTimeout(total=20),
                ) as response:
                    if response.status == 404:
                        return None
                    if response.status in (401, 403):
                        logger.warning(
                            "Fortnite API rejected the request for {} (HTTP {})",
                            path,
                            response.status,
                        )
                        return None
                    if response.status == 429:
                        logger.warning("Fortnite API rate limited {}", path)
                        return None
                    if response.status >= 400:
                        body = await response.text()
                        logger.warning(
                            "Fortnite API returned HTTP {} for {}: {}",
                            response.status,
                            path,
                            body[:200],
                        )
                        return None
                    payload = await response.json(content_type=None)
            except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
                logger.warning("Fortnite API request failed for {}: {}", path, exc)
                return None
        if not isinstance(payload, dict):
            logger.warning("Fortnite API returned an unexpected payload for {}", path)
            return None
        if payload.get("status") != 200:
            logger.warning("Fortnite API error for {}: {}", path, payload.get("error"))
            return None
        return payload

    async def _fn_cached(
        self,
        path: str,
        ttl: float,
        params: dict[str, Any] | None = None,
        *,
        stale: bool = True,
    ) -> dict[str, Any] | None:
        cache_key = path
        if params:
            cache_key += "?" + "&".join(f"{name}={params[name]}" for name in sorted(params))
        cached = self._fn_cache.get(cache_key)
        now = time.monotonic()
        if cached and now - cached[0] < ttl:
            return cached[1]
        payload = await self._fn_api(path, params=params)
        if payload is not None:
            self._fn_cache[cache_key] = (now, payload)
            return payload
        if stale and cached:
            return cached[1]
        return None

    async def _fn_shop(self) -> dict[str, Any] | None:
        payload = await self._fn_cached("/v2/shop", 300, {"language": "en"})
        data = (payload or {}).get("data")
        return data if isinstance(data, dict) else None

    async def _fn_news(self) -> dict[str, Any] | None:
        payload = await self._fn_cached("/v2/news", 600, {"language": "en"})
        data = (payload or {}).get("data")
        return data if isinstance(data, dict) else None

    async def _fn_map(self) -> dict[str, Any] | None:
        payload = await self._fn_cached("/v1/map", 600, {"language": "en"})
        data = (payload or {}).get("data")
        return data if isinstance(data, dict) else None

    async def _fn_aes(self) -> dict[str, Any] | None:
        payload = await self._fn_cached("/v2/aes", 60)
        data = (payload or {}).get("data")
        return data if isinstance(data, dict) else None

    async def _fn_banners(self) -> list[dict[str, Any]]:
        payload = await self._fn_cached("/v1/banners", 600, {"language": "en"})
        data = (payload or {}).get("data")
        return data if isinstance(data, list) else []

    async def _fn_banner_colors(self) -> list[dict[str, Any]]:
        payload = await self._fn_cached("/v1/banners/colors", 600, {"language": "en"})
        data = (payload or {}).get("data")
        return data if isinstance(data, list) else []

    async def _fn_playlists(self) -> list[dict[str, Any]]:
        payload = await self._fn_cached("/v1/playlists", 600, {"language": "en"})
        data = (payload or {}).get("data")
        return data if isinstance(data, list) else []

    async def _fn_new_cosmetics(self) -> list[dict[str, Any]]:
        payload = await self._fn_cached("/v2/cosmetics/new", 600, {"language": "en"})
        data = (payload or {}).get("data") or {}
        items = (data.get("items") or {}).get("br") or []
        return items if isinstance(items, list) else []

    async def _fn_search_cosmetics(
        self, value: str, field: str = "name"
    ) -> list[dict[str, Any]]:
        payload = await self._fn_api(
            "/v2/cosmetics/br/search/all",
            params={field: value, "matchMethod": "contains", "language": "en"},
        )
        data = (payload or {}).get("data")
        return data if isinstance(data, list) else []

    async def _fn_cosmetic(self, cosmetic_id: str) -> dict[str, Any] | None:
        payload = await self._fn_api(
            f"/v2/cosmetics/br/{quote(cosmetic_id, safe='')}",
            params={"language": "en"},
        )
        data = (payload or {}).get("data")
        return data if isinstance(data, dict) else None

    async def _fn_stats_data(
        self,
        player: str,
        platform: str,
        window: str,
        image: str | None = None,
    ) -> dict[str, Any] | None:
        params = {"name": player, "accountType": platform, "timeWindow": window}
        if image:
            params["image"] = image
        payload = await self._fn_api("/v2/stats/br/v2", params=params, auth=True)
        data = (payload or {}).get("data")
        return data if isinstance(data, dict) else None

    async def _fn_download(self, url: str, limit: int = 8 * 1024 * 1024) -> bytes | None:
        try:
            async with self._fn_session().get(
                url, timeout=aiohttp.ClientTimeout(total=20)
            ) as response:
                if response.status != 200:
                    logger.warning(
                        "Fortnite image download returned HTTP {}", response.status
                    )
                    return None
                length = int(response.headers.get("Content-Length") or 0)
                if length > limit:
                    logger.warning("Fortnite image exceeds the {} byte limit", limit)
                    return None
                buffer = bytearray()
                async for chunk in response.content.iter_chunked(64 * 1024):
                    buffer.extend(chunk)
                    if len(buffer) > limit:
                        logger.warning("Fortnite image exceeds the {} byte limit", limit)
                        return None
                return bytes(buffer)
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
            logger.warning("Fortnite image download failed for {}: {}", url, exc)
            return None

    def _fn_fmt(self, value: Any, digits: int = 0) -> str:
        if value is None:
            return "N/A"
        try:
            number = float(value)
        except (TypeError, ValueError):
            return "N/A"
        if digits:
            return f"{number:,.{digits}f}"
        return f"{int(round(number)):,}"

    def _fn_compare_value(
        self, left: Any, right: Any, digits: int = 0, suffix: str = ""
    ) -> tuple[str, str]:
        left_text = self._fn_fmt(left, digits) + suffix
        right_text = self._fn_fmt(right, digits) + suffix
        try:
            left_number = float(left)
            right_number = float(right)
        except (TypeError, ValueError):
            return left_text, right_text
        if left_number > right_number:
            left_text = f"**{left_text}**"
        elif right_number > left_number:
            right_text = f"**{right_text}**"
        return left_text, right_text

    def _fn_truncate(self, text: Any, limit: int) -> str:
        text = str(text)
        if len(text) <= limit:
            return text
        return text[: limit - 3] + "..."

    def _fn_rarity_color(self, rarity: Any) -> int:
        if not isinstance(rarity, dict):
            return COLORS.neutral
        value = str(rarity.get("value") or "").lower()
        return FN_RARITY_COLORS.get(value, COLORS.neutral)

    def _fn_banner_color(self, value: Any) -> str:
        text = str(value or "")
        match = re.search(r"([0-9A-Fa-f]{8})$", text)
        if match:
            return f"#{match.group(1)[:6].upper()}"
        match = re.search(r"([0-9A-Fa-f]{6})$", text)
        if match:
            return f"#{match.group(1).upper()}"
        return text or "Unknown"

    async def _fn_platform(self, ctx: Context, value: str | None) -> str | None:
        platform = (value or "epic").strip().lower()
        if platform not in FN_PLATFORMS:
            await ctx.warn("Platform must be `epic`, `psn`, or `xbl`.")
            return None
        return platform

    async def _fn_window(self, ctx: Context, value: str | None) -> str | None:
        window = (value or "lifetime").strip().lower()
        if window not in FN_WINDOWS:
            await ctx.warn("Time window must be `lifetime` or `season`.")
            return None
        return window

    async def _fn_resolve_target(
        self, ctx: Context, member: discord.Member | None
    ) -> dict[str, Any] | None:
        target = member or ctx.author
        row = await self.bot.pool.fetchrow(
            """SELECT user_id, epic_name, epic_account_id, platform
               FROM fortnite_links WHERE user_id=$1""",
            target.id,
        )
        if not row:
            await ctx.warn(
                f"{target.mention} hasn't linked an **Epic account**. "
                f"Use `,fortnite link <name>`."
            )
            return None
        return dict(row)

    async def _fn_link_for_name(self, name: str) -> dict[str, Any] | None:
        row = await self.bot.pool.fetchrow(
            """SELECT user_id, epic_name, platform FROM fortnite_links
               WHERE LOWER(epic_name)=LOWER($1) LIMIT 1""",
            name,
        )
        return dict(row) if row else None

    async def _fn_resolve_player(
        self, ctx: Context, raw: str, platform: str | None
    ) -> tuple[str, str] | None:
        raw = raw.strip()
        mention = re.fullmatch(r"<@!?(\d+)>", raw)
        if mention:
            user_id = int(mention.group(1))
            member = ctx.guild.get_member(user_id) if ctx.guild else None
            if member is None and ctx.author.id == user_id:
                member = ctx.author
            if member is None:
                await ctx.warn(
                    "Mention a member in this server, or provide an **Epic name**."
                )
                return None
            link = await self._fn_resolve_target(ctx, member)
            if not link:
                return None
            chosen = await self._fn_platform(ctx, platform or link["platform"])
            if not chosen:
                return None
            return link["epic_name"], chosen
        if not raw:
            await ctx.warn("Provide an **Epic name** or mention a linked member.")
            return None
        chosen = await self._fn_platform(ctx, platform)
        if not chosen:
            return None
        return raw, chosen

    async def _fn_player_target(
        self, ctx: Context, player: str | None, platform: str | None
    ) -> tuple[str, str] | None:
        if player:
            return await self._fn_resolve_player(ctx, player, platform)
        link = await self._fn_resolve_target(ctx, None)
        if not link:
            return None
        chosen = await self._fn_platform(ctx, platform or link["platform"])
        if not chosen:
            return None
        return link["epic_name"], chosen

    async def _fn_stats_or_warn(
        self,
        ctx: Context,
        player: str,
        platform: str,
        window: str,
        image: str | None = None,
    ) -> dict[str, Any] | None:
        data = await self._fn_stats_data(player, platform, window, image)
        if data is None:
            await ctx.warn(
                f"**{player}** was not found on **{platform}**. "
                f"Check the spelling, or try another platform."
            )
        return data

    def _fn_overall(self, data: dict[str, Any]) -> dict[str, Any]:
        overall = ((data.get("stats") or {}).get("all") or {}).get("overall") or {}
        battle_pass = data.get("battlePass") or {}
        account = data.get("account") or {}
        return {
            "name": account.get("name") or "Unknown",
            "id": account.get("id"),
            "level": battle_pass.get("level", 0),
            "progress": battle_pass.get("progress", 0),
            "wins": overall.get("wins", 0),
            "kills": overall.get("kills", 0),
            "kd": overall.get("kd", 0),
            "matches": overall.get("matches", 0),
            "win_rate": overall.get("winRate", 0),
            "top25": overall.get("top25", 0),
        }

    def _fn_stats_embed(
        self, data: dict[str, Any], platform: str, window: str
    ) -> discord.Embed:
        stats = self._fn_overall(data)
        level = self._fn_fmt(stats["level"])
        if stats["progress"]:
            level += f" ({self._fn_fmt(stats['progress'], 1)}% to next)"
        embed = discord.Embed(
            title=self._fn_truncate(
                f"{stats['name']} • {platform.upper()} • {window.capitalize()}", 256
            ),
            description=(
                f"Platform: **{platform.upper()}**\n"
                f"Window: **{window.capitalize()}**"
            ),
            color=COLORS.neutral,
        )
        if data.get("image"):
            embed.set_image(url=data["image"])
        for field in (
            {"name": "Level", "value": level, "inline": True},
            {"name": "Wins", "value": self._fn_fmt(stats["wins"]), "inline": True},
            {"name": "Kills", "value": self._fn_fmt(stats["kills"]), "inline": True},
            {"name": "K/D", "value": self._fn_fmt(stats["kd"], 2), "inline": True},
            {"name": "Matches", "value": self._fn_fmt(stats["matches"]), "inline": True},
            {
                "name": "Win Rate",
                "value": f"{self._fn_fmt(stats['win_rate'], 1)}%",
                "inline": True,
            },
            {"name": "Top 25", "value": self._fn_fmt(stats["top25"]), "inline": True},
        ):
            embed.add_field(**field)
        embed.set_footer(text="Fortnite-API.com")
        return embed

    def _fn_cosmetic_embed(self, cosmetic: dict[str, Any]) -> discord.Embed:
        images = cosmetic.get("images") or {}
        cosmetic_type = cosmetic.get("type") or {}
        rarity = cosmetic.get("rarity") or {}
        series = cosmetic.get("series") or {}
        cosmetic_set = cosmetic.get("set") or {}
        introduction = cosmetic.get("introduction") or {}
        embed = discord.Embed(
            title=self._fn_truncate(cosmetic.get("name") or "Unknown cosmetic", 256),
            description=self._fn_truncate(cosmetic.get("description") or "", 4096)
            or None,
            color=self._fn_rarity_color(rarity),
        )
        thumbnail = images.get("smallIcon") or images.get("icon")
        if thumbnail:
            embed.set_thumbnail(url=thumbnail)
        image = images.get("featured") or images.get("icon")
        if image:
            embed.set_image(url=image)
        for field in (
            {
                "name": "Type",
                "value": self._fn_truncate(
                    cosmetic_type.get("displayValue") or "Unknown", 1024
                ),
                "inline": True,
            },
            {
                "name": "Rarity",
                "value": self._fn_truncate(
                    rarity.get("displayValue") or "Unknown", 1024
                ),
                "inline": True,
            },
            {
                "name": "Series",
                "value": self._fn_truncate(
                    series.get("name") or series.get("value") or "None", 1024
                ),
                "inline": True,
            },
            {
                "name": "Set",
                "value": self._fn_truncate(
                    cosmetic_set.get("name")
                    or cosmetic_set.get("value")
                    or "None",
                    1024,
                ),
                "inline": True,
            },
            {
                "name": "Introduced",
                "value": self._fn_truncate(
                    introduction.get("text") or "Unknown", 1024
                ),
                "inline": True,
            },
            {
                "name": "ID",
                "value": f"`{cosmetic.get('id') or 'Unknown'}`",
                "inline": False,
            },
        ):
            embed.add_field(**field)
        embed.set_footer(text="Fortnite-API.com")
        return embed

    def _fn_entry_items(self, entry: dict[str, Any]) -> list[dict[str, Any]]:
        for key in ("brItems", "items", "cars", "instruments", "tracks"):
            value = entry.get(key)
            if isinstance(value, list) and value:
                return value
        return []

    def _fn_entry_item_names(self, entry: dict[str, Any]) -> list[str]:
        names = []
        for item in self._fn_entry_items(entry):
            name = item.get("name") or item.get("title")
            if name:
                names.append(name)
        return names

    def _fn_entry_name(self, entry: dict[str, Any]) -> str:
        bundle = entry.get("bundle") or {}
        if bundle.get("name"):
            return bundle["name"]
        names = self._fn_entry_item_names(entry)
        if names:
            return ", ".join(names)
        layout = entry.get("layout") or {}
        return layout.get("name") or entry.get("devName") or "Unknown"

    def _fn_entry_section(self, entry: dict[str, Any]) -> str:
        layout = entry.get("layout") or {}
        return layout.get("name") or layout.get("category") or "Featured"

    def _fn_entry_image(self, entry: dict[str, Any]) -> str | None:
        bundle = entry.get("bundle") or {}
        if bundle.get("image"):
            return bundle["image"]
        for item in self._fn_entry_items(entry):
            images = item.get("images") or {}
            for key in ("featured", "icon", "smallIcon"):
                if images.get(key):
                    return images[key]
            if item.get("albumArt"):
                return item["albumArt"]
            if item.get("image"):
                return item["image"]
        renders = (entry.get("newDisplayAsset") or {}).get("renderImages") or []
        if renders and renders[0].get("image"):
            return renders[0]["image"]
        return None

    def _fn_entry_description(self, entry: dict[str, Any]) -> str | None:
        bundle = entry.get("bundle") or {}
        if bundle.get("info"):
            return bundle["info"]
        for item in self._fn_entry_items(entry):
            if item.get("description"):
                return item["description"]
        return None

    def _fn_entry_price_text(self, entry: dict[str, Any]) -> str:
        final_price = entry.get("finalPrice")
        regular_price = entry.get("regularPrice")
        if final_price is None:
            return "N/A"
        if final_price == 0:
            return "Free"
        if regular_price and regular_price > final_price:
            return f"~~{regular_price:,}~~ **{final_price:,}** V-Bucks"
        return f"**{final_price:,}** V-Bucks"

    def _fn_shop_entry_embed(self, entry: dict[str, Any]) -> discord.Embed:
        items = self._fn_entry_items(entry)
        names = self._fn_entry_item_names(entry)
        rarities = [item.get("rarity") for item in items if item.get("rarity")]
        description = self._fn_entry_description(entry)
        price = self._fn_entry_price_text(entry)
        body = "\n".join(part for part in (description, price) if part)
        embed = discord.Embed(
            title=self._fn_truncate(self._fn_entry_name(entry), 256),
            description=self._fn_truncate(body, 4096) or None,
            color=self._fn_rarity_color(rarities[0]) if rarities else COLORS.neutral,
        )
        image = self._fn_entry_image(entry)
        if image:
            embed.set_image(url=image)
        for field in (
            {"name": "Price", "value": price, "inline": True},
            {
                "name": "Items",
                "value": self._fn_truncate(", ".join(names) or "N/A", 1024),
                "inline": True,
            },
            {
                "name": "Section",
                "value": self._fn_truncate(self._fn_entry_section(entry), 1024),
                "inline": True,
            },
        ):
            embed.add_field(**field)
        embed.set_footer(text="Fortnite-API.com")
        return embed

    def _fn_grid_pages(
        self, title: str, items: list[dict[str, Any]], per_page: int = 12
    ) -> list[discord.Embed]:
        pages = []
        total = -(-len(items) // per_page)
        for index in range(0, len(items), per_page):
            lines = []
            for item in items[index : index + per_page]:
                name = item.get("name") or item.get("title") or item.get("id") or "Unknown"
                images = item.get("images") or {}
                icon = (
                    images.get("smallIcon")
                    or images.get("icon")
                    or item.get("albumArt")
                )
                lines.append(f"[**{name}**]({icon})" if icon else f"**{name}**")
            embed = discord.Embed(
                title=self._fn_truncate(title, 256),
                description=self._fn_truncate("\n".join(lines), 4096),
                color=COLORS.neutral,
            )
            embed.set_footer(text=f"Page {index // per_page + 1}/{total}")
            pages.append(embed)
        return pages

    def _fn_cosmetic_search_pages(
        self, title: str, items: list[dict[str, Any]], per_page: int = 10
    ) -> list[discord.Embed]:
        pages = []
        total = -(-len(items) // per_page)
        for index in range(0, len(items), per_page):
            embed = discord.Embed(
                title=self._fn_truncate(title, 256), color=COLORS.neutral
            )
            for item in items[index : index + per_page]:
                cosmetic_type = (item.get("type") or {}).get("displayValue") or "Unknown"
                rarity = (item.get("rarity") or {}).get("displayValue") or "Unknown"
                embed.add_field(
                    name=self._fn_truncate(
                        item.get("name") or item.get("id") or "Unknown", 256
                    ),
                    value=self._fn_truncate(
                        f"{cosmetic_type} • {rarity}\n`{item.get('id') or 'Unknown'}`",
                        1024,
                    ),
                    inline=True,
                )
            embed.set_footer(text=f"Page {index // per_page + 1}/{total}")
            pages.append(embed)
        return pages

    def _fn_text_pages(
        self, title: str, lines: list[str], per_page: int = 20
    ) -> list[discord.Embed]:
        pages = []
        total = -(-len(lines) // per_page)
        for index in range(0, len(lines), per_page):
            embed = discord.Embed(
                title=self._fn_truncate(title, 256),
                description=self._fn_truncate(
                    "\n".join(lines[index : index + per_page]), 4096
                ),
                color=COLORS.neutral,
            )
            embed.set_footer(text=f"Page {index // per_page + 1}/{total}")
            pages.append(embed)
        return pages

    def _fn_shop_pages(
        self, sections: dict[str, list[dict[str, Any]]], total_entries: int
    ) -> list[discord.Embed]:
        pages = []
        for section in sorted(sections):
            entries = sections[section]
            for index in range(0, len(entries), 20):
                embed = discord.Embed(
                    title=self._fn_truncate(f"Item Shop • {section}", 256),
                    color=COLORS.neutral,
                )
                for entry in entries[index : index + 20]:
                    embed.add_field(
                        name=self._fn_truncate(self._fn_entry_name(entry), 256),
                        value=self._fn_truncate(self._fn_entry_price_text(entry), 1024),
                        inline=True,
                    )
                pages.append(embed)
        total_pages = len(pages)
        summary = f"{len(sections)} sections, {total_entries} entries"
        for number, page in enumerate(pages, 1):
            page.set_footer(text=f"{summary} • Page {number}/{total_pages}")
        return pages

    def _fn_section_pages(
        self, section: str, entries: list[dict[str, Any]]
    ) -> list[discord.Embed]:
        pages = []
        for index in range(0, len(entries), 20):
            embed = discord.Embed(
                title=self._fn_truncate(f"Item Shop • {section}", 256),
                color=COLORS.neutral,
            )
            for entry in entries[index : index + 20]:
                embed.add_field(
                    name=self._fn_truncate(self._fn_entry_name(entry), 256),
                    value=self._fn_truncate(self._fn_entry_price_text(entry), 1024),
                    inline=True,
                )
            pages.append(embed)
        total = len(pages)
        for number, page in enumerate(pages, 1):
            page.set_footer(
                text=f"{len(entries)} entries • Page {number}/{total}"
            )
        return pages

    @commands.group(
        name="fortnite",
        aliases=["fort"],
        invoke_without_command=True,
        description="Look up Fortnite stats, cosmetics, the shop, and game data.",
        example="stats Ninja",
    )
    async def fortnite(self, ctx: Context) -> None:
        """Look up Fortnite stats and game data."""
        await ctx.send_help(ctx.command)

    @fortnite.command(
        name="stats",
        description="Show battle royale stats for an Epic account.",
        example="Ninja psn season",
    )
    async def fortnite_stats(
        self,
        ctx: Context,
        player: str,
        platform: str | None = None,
        window: str | None = None,
    ) -> None:
        """Show overall, solo, duo, and squad stats."""
        if not await self._fn_require_key(ctx):
            return
        target = await self._fn_player_target(ctx, player, platform)
        if not target:
            return
        name, chosen = target
        time_window = await self._fn_window(ctx, window)
        if not time_window:
            return
        data = await self._fn_stats_or_warn(
            ctx, name, chosen, time_window, image="all"
        )
        if not data:
            return
        await ctx.send(embed=self._fn_stats_embed(data, chosen, time_window))

    @fortnite.command(
        name="profile",
        description="Show a member's linked Fortnite profile.",
        example="@member",
    )
    async def fortnite_profile(
        self,
        ctx: Context,
        player: str | None = None,
        platform: str | None = None,
    ) -> None:
        """Show a player's lifetime stats and linked account."""
        if not await self._fn_require_key(ctx):
            return
        target = await self._fn_player_target(ctx, player, platform)
        if not target:
            return
        name, chosen = target
        data = await self._fn_stats_or_warn(ctx, name, chosen, "lifetime", image="all")
        if not data:
            return
        stats = self._fn_overall(data)
        embed = self._fn_stats_embed(data, chosen, "lifetime")
        link = await self._fn_link_for_name(stats["name"])
        if link:
            member = ctx.guild.get_member(link["user_id"]) if ctx.guild else None
            value = member.mention if member else f"<@{link['user_id']}>"
            embed.add_field(name="Linked", value=value, inline=True)
        await ctx.send(embed=embed)

    @fortnite.command(
        name="level",
        description="Show a player's battle pass level and progress.",
        example="Ninja",
    )
    async def fortnite_level(
        self,
        ctx: Context,
        player: str | None = None,
        platform: str | None = None,
    ) -> None:
        """Show battle pass level and progress."""
        if not await self._fn_require_key(ctx):
            return
        target = await self._fn_player_target(ctx, player, platform)
        if not target:
            return
        name, chosen = target
        data = await self._fn_stats_or_warn(ctx, name, chosen, "lifetime")
        if not data:
            return
        stats = self._fn_overall(data)
        await ctx.embed(
            title=self._fn_truncate(f"Level for {stats['name']}", 256),
            description=(
                f"Level: **{self._fn_fmt(stats['level'])}**\n"
                f"Progress: **{self._fn_fmt(stats['progress'], 1)}%** "
                f"to the next level."
            ),
            thumbnail=data.get("image"),
            color=COLORS.neutral,
        )

    @fortnite.command(
        name="image",
        description="Render a player's stats card as an image.",
        example="Ninja psn",
    )
    async def fortnite_image(
        self,
        ctx: Context,
        player: str | None = None,
        platform: str | None = None,
        window: str | None = None,
    ) -> None:
        """Upload the generated stats card for a player."""
        if not await self._fn_require_key(ctx):
            return
        target = await self._fn_player_target(ctx, player, platform)
        if not target:
            return
        name, chosen = target
        time_window = await self._fn_window(ctx, window)
        if not time_window:
            return
        data = await self._fn_stats_or_warn(
            ctx, name, chosen, time_window, image="all"
        )
        if not data:
            return
        url = data.get("image")
        if not url:
            return await ctx.warn(f"No **stats image** is available for **{name}**.")
        raw = await self._fn_download(url)
        if not raw:
            return await ctx.warn("Could not download the **stats image**.")
        safe_name = re.sub(r"[^A-Za-z0-9_-]", "_", name) or "player"
        filename = f"{safe_name}_{time_window}.png"
        embed = discord.Embed(
            title=self._fn_truncate(f"Stats image for {name}", 256),
            color=COLORS.neutral,
        )
        embed.set_image(url=f"attachment://{filename}")
        await ctx.send(
            embed=embed,
            file=discord.File(io.BytesIO(raw), filename=filename),
        )

    @fortnite.command(
        name="compare",
        description="Compare battle royale stats between two players.",
        example="Ninja Tfue",
    )
    async def fortnite_compare(
        self,
        ctx: Context,
        player1: str,
        player2: str,
        platform: str | None = None,
    ) -> None:
        """Compare lifetime stats between two players."""
        if not await self._fn_require_key(ctx):
            return
        first = await self._fn_resolve_player(ctx, player1, platform)
        if not first:
            return
        second = await self._fn_resolve_player(ctx, player2, first[1])
        if not second:
            return
        left_name, chosen = first
        right_name = second[0]
        left_data = await self._fn_stats_or_warn(ctx, left_name, chosen, "lifetime")
        if not left_data:
            return
        right_data = await self._fn_stats_or_warn(ctx, right_name, chosen, "lifetime")
        if not right_data:
            return
        left = self._fn_overall(left_data)
        right = self._fn_overall(right_data)
        fields = [
            {
                "name": "Players",
                "value": self._fn_truncate(
                    f"**{left['name']}**\n{right['name']}", 1024
                ),
                "inline": True,
            }
        ]
        for label, key, digits, suffix in (
            ("Level", "level", 0, ""),
            ("Wins", "wins", 0, ""),
            ("Kills", "kills", 0, ""),
            ("K/D", "kd", 2, ""),
            ("Matches", "matches", 0, ""),
            ("Win Rate", "win_rate", 1, "%"),
        ):
            left_value, right_value = self._fn_compare_value(
                left[key], right[key], digits, suffix
            )
            fields.append(
                {
                    "name": label,
                    "value": f"{left_value}\n{right_value}",
                    "inline": True,
                }
            )
        await ctx.embed(
            title=self._fn_truncate(f"{left['name']} vs {right['name']}", 256),
            description=f"Platform: **{chosen.upper()}**\nWindow: **Lifetime**",
            fields=fields,
            color=COLORS.neutral,
        )

    @fortnite.command(
        name="rank",
        description="Show a player's ranked information.",
        example="Ninja",
    )
    async def fortnite_rank(
        self,
        ctx: Context,
        player: str | None = None,
        platform: str | None = None,
    ) -> None:
        """Show ranked information when the API exposes it."""
        if not await self._fn_require_key(ctx):
            return
        target = await self._fn_player_target(ctx, player, platform)
        if not target:
            return
        name, chosen = target
        data = await self._fn_stats_or_warn(ctx, name, chosen, "lifetime")
        if not data:
            return
        inputs = ((data.get("stats") or {}).get("all") or {}).get("input") or {}
        fields = []
        if isinstance(inputs, dict):
            for mode, block in inputs.items():
                ranked = block.get("ranked") if isinstance(block, dict) else None
                if not isinstance(ranked, dict) or not ranked:
                    continue
                summary = ", ".join(
                    f"{key}: {value}"
                    for key, value in ranked.items()
                    if not isinstance(value, (dict, list))
                )
                fields.append(
                    {
                        "name": mode.replace("_", " ").title(),
                        "value": self._fn_truncate(summary or "Available", 1024),
                        "inline": True,
                    }
                )
        if not fields:
            return await ctx.warn(
                "Ranked data isn't available for this player right now."
            )
        await ctx.embed(
            title=self._fn_truncate(f"Ranked for {name}", 256),
            fields=fields,
            color=COLORS.neutral,
            thumbnail=data.get("image"),
        )

    @fortnite.command(
        name="link",
        description="Link your Discord account to an Epic Games account.",
        example="Ninja psn",
    )
    async def fortnite_link(self, ctx: Context, *, target: str) -> None:
        """Link an Epic account to the invoker."""
        parts = target.split()
        platform = None
        if len(parts) > 1 and parts[-1].lower() in FN_PLATFORMS:
            platform = parts.pop().lower()
        name = " ".join(parts).strip()
        if not name:
            return await ctx.warn("Provide an **Epic name**.")
        chosen = await self._fn_platform(ctx, platform)
        if not chosen:
            return
        verified = bool(self._fn_key())
        account_id = None
        canonical = name
        if verified:
            data = await self._fn_stats_data(name, chosen, "lifetime")
            if data is None:
                return await ctx.warn(
                    f"**{name}** was not found on **{chosen}**. "
                    f"Check the spelling, or try another platform."
                )
            account = data.get("account") or {}
            canonical = account.get("name") or name
            account_id = account.get("id")
        previous = await self.bot.pool.fetchrow(
            "SELECT epic_name FROM fortnite_links WHERE user_id=$1", ctx.author.id
        )
        await self.bot.pool.execute(
            """INSERT INTO fortnite_links
                   (user_id, epic_name, epic_account_id, platform)
               VALUES ($1, $2, $3, $4)
               ON CONFLICT (user_id) DO UPDATE
               SET epic_name=EXCLUDED.epic_name,
                   epic_account_id=EXCLUDED.epic_account_id,
                   platform=EXCLUDED.platform,
                   linked_at=NOW()""",
            ctx.author.id,
            canonical,
            account_id,
            chosen,
        )
        message = f"Linked to **{canonical}** on **{chosen}**."
        if account_id:
            message += f" (`{account_id}`)"
        if previous:
            message += f" Replaced **{previous['epic_name']}**."
        if not verified:
            message += " Stats verification needs an **API key**."
        await ctx.approve(message)

    @fortnite.command(
        name="unlink",
        aliases=["remove", "disconnect", "del"],
        description="Remove your Epic Games account link.",
        example="",
    )
    async def fortnite_unlink(self, ctx: Context) -> None:
        """Remove the invoker's Epic account link."""
        result = await self.bot.pool.execute(
            "DELETE FROM fortnite_links WHERE user_id=$1", ctx.author.id
        )
        if result.endswith("0"):
            return await ctx.warn("You do not have an **Epic account** linked.")
        await ctx.approve("Your **Epic account** link was removed.")

    @fortnite.group(
        name="cosmetic",
        aliases=["cos"],
        invoke_without_command=True,
        description="Search Fortnite cosmetics by name.",
        example="Peely",
    )
    async def fortnite_cosmetic(self, ctx: Context, *, name: str | None = None) -> None:
        """Search cosmetics by name."""
        name = name.strip() if name else None
        if not name:
            return await ctx.send_help(ctx.command)
        items = await self._fn_search_cosmetics(name)
        if not items:
            return await ctx.warn(f"No cosmetic matched `{name}`.")
        if len(items) == 1:
            return await ctx.send(embed=self._fn_cosmetic_embed(items[0]))
        await ctx.paginate(
            self._fn_cosmetic_search_pages(f"Cosmetics matching {name}", items)
        )

    @fortnite_cosmetic.command(
        name="id",
        description="Look up a cosmetic by its ID.",
        example="CID_028_Athena_Commando_F",
    )
    async def fortnite_cosmetic_id(self, ctx: Context, *, cosmetic_id: str) -> None:
        """Look up a cosmetic by its exact ID."""
        cosmetic_id = cosmetic_id.strip()
        if not cosmetic_id:
            return await ctx.warn("Provide a **cosmetic ID**.")
        cosmetic = await self._fn_cosmetic(cosmetic_id)
        if not cosmetic:
            return await ctx.warn(f"No cosmetic found for `{cosmetic_id}`.")
        await ctx.send(embed=self._fn_cosmetic_embed(cosmetic))

    @fortnite.command(
        name="new",
        description="Show cosmetics added in the latest update.",
        example="",
    )
    async def fortnite_new(self, ctx: Context) -> None:
        """Show the newest battle royale cosmetics by type."""
        items = await self._fn_new_cosmetics()
        if not items:
            return await ctx.warn("No **new cosmetics** are available right now.")
        groups: dict[str, list[dict[str, Any]]] = {}
        for item in items:
            type_name = (item.get("type") or {}).get("displayValue") or "Other"
            groups.setdefault(type_name, []).append(item)
        pages = []
        for type_name in sorted(groups):
            pages.extend(self._fn_grid_pages(f"New {type_name}", groups[type_name]))
        for number, page in enumerate(pages, 1):
            page.set_footer(text=f"Page {number}/{len(pages)}")
        await ctx.paginate(pages)

    @fortnite.command(
        name="series",
        description="List cosmetics in a series.",
        example="Marvel",
    )
    async def fortnite_series(self, ctx: Context, *, name: str) -> None:
        """List every cosmetic in a series."""
        name = name.strip()
        if not name:
            return await ctx.warn("Provide a **series name**.")
        items = await self._fn_search_cosmetics(name, "series")
        if not items:
            valid = ", ".join(f"`{series}`" for series in FN_SERIES)
            return await ctx.warn(
                f"No **cosmetics** matched `{name}`. Try one of {valid}."
            )
        await ctx.paginate(self._fn_grid_pages(f"{name} series", items))

    @fortnite.command(
        name="set",
        description="List cosmetics in a set.",
        example="Chapter 2 Season 1",
    )
    async def fortnite_set(self, ctx: Context, *, name: str) -> None:
        """List every cosmetic in a set."""
        name = name.strip()
        if not name:
            return await ctx.warn("Provide a **set name**.")
        items = await self._fn_search_cosmetics(name, "set")
        if not items:
            return await ctx.warn(f"No **cosmetics** matched set `{name}`.")
        await ctx.paginate(self._fn_grid_pages(f"{name} set", items))

    @fortnite.command(
        name="random",
        description="Show a random new cosmetic.",
        example="",
    )
    async def fortnite_random(self, ctx: Context) -> None:
        """Show one random cosmetic from the latest update."""
        items = await self._fn_new_cosmetics()
        if not items:
            return await ctx.warn("No **new cosmetics** are available right now.")
        await ctx.send(embed=self._fn_cosmetic_embed(random.choice(items)))

    @fortnite.group(
        name="shop",
        invoke_without_command=True,
        description="Browse today's Fortnite item shop.",
        example="",
    )
    async def fortnite_shop(self, ctx: Context) -> None:
        """Show today's shop grouped by section."""
        shop = await self._fn_shop()
        entries = (shop or {}).get("entries") or []
        entries = [entry for entry in entries if isinstance(entry, dict)]
        if not entries:
            return await ctx.warn("Today's **shop** is unavailable right now.")
        sections: dict[str, list[dict[str, Any]]] = {}
        for entry in entries:
            sections.setdefault(self._fn_entry_section(entry), []).append(entry)
        await ctx.paginate(self._fn_shop_pages(sections, len(entries)))

    @fortnite_shop.command(
        name="search",
        description="Search today's item shop by name.",
        example="Peely",
    )
    async def fortnite_shop_search(self, ctx: Context, *, query: str) -> None:
        """Search shop entries by bundle or item name."""
        query = query.strip().lower()
        if not query:
            return await ctx.warn("Provide a **search term**.")
        shop = await self._fn_shop()
        entries = (shop or {}).get("entries") or []
        matches = []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            names = [self._fn_entry_name(entry)]
            names.extend(self._fn_entry_item_names(entry))
            if any(query in name.lower() for name in names):
                matches.append(entry)
        if not matches:
            return await ctx.warn("No matching items in today's **shop**.")
        await ctx.paginate([self._fn_shop_entry_embed(entry) for entry in matches])

    @fortnite_shop.command(
        name="bundle",
        description="Search today's bundles by name.",
        example="Predator",
    )
    async def fortnite_shop_bundle(self, ctx: Context, *, query: str) -> None:
        """Search shop bundles by name."""
        query = query.strip().lower()
        if not query:
            return await ctx.warn("Provide a **bundle name**.")
        shop = await self._fn_shop()
        entries = (shop or {}).get("entries") or []
        matches = [
            entry
            for entry in entries
            if isinstance(entry, dict)
            and entry.get("bundle")
            and query in self._fn_entry_name(entry).lower()
        ]
        if not matches:
            return await ctx.warn(f"No **bundle** matched `{query}`.")
        await ctx.paginate([self._fn_shop_entry_embed(entry) for entry in matches])

    @fortnite_shop.command(
        name="item",
        description="Search today's individual items by name.",
        example="Peely",
    )
    async def fortnite_shop_item(self, ctx: Context, *, query: str) -> None:
        """Search shop entries that are not bundles."""
        query = query.strip().lower()
        if not query:
            return await ctx.warn("Provide an **item name**.")
        shop = await self._fn_shop()
        entries = (shop or {}).get("entries") or []
        matches = []
        for entry in entries:
            if not isinstance(entry, dict) or entry.get("bundle"):
                continue
            names = self._fn_entry_item_names(entry)
            if any(query in name.lower() for name in names):
                matches.append(entry)
        if not matches:
            return await ctx.warn(f"`{query}` is not in today's **shop**.")
        await ctx.paginate([self._fn_shop_entry_embed(entry) for entry in matches])

    @fortnite_shop.command(
        name="section",
        description="Show a section of today's item shop.",
        example="Jam Tracks",
    )
    async def fortnite_shop_section(self, ctx: Context, *, section: str) -> None:
        """Show every entry in a shop section."""
        section = section.strip()
        if not section:
            return await ctx.warn("Provide a **section name**.")
        shop = await self._fn_shop()
        entries = (shop or {}).get("entries") or []
        matches = [
            entry
            for entry in entries
            if isinstance(entry, dict)
            and self._fn_entry_section(entry).lower() == section.lower()
        ]
        if not matches:
            sections = sorted(
                {
                    self._fn_entry_section(entry)
                    for entry in entries
                    if isinstance(entry, dict)
                }
            )
            listing = self._fn_truncate(", ".join(sections), 1500)
            return await ctx.warn(
                f"No shop section called `{section}`. Sections: {listing}."
            )
        await ctx.paginate(self._fn_section_pages(section, matches))

    @fortnite.command(
        name="map",
        description="Show the current battle royale map.",
        example="",
    )
    async def fortnite_map(self, ctx: Context) -> None:
        """Show the current map image."""
        data = await self._fn_map()
        if not data:
            return await ctx.warn("The Fortnite **map** is unavailable right now.")
        images = data.get("images") or {}
        pois = data.get("pois") or []
        await ctx.embed(
            title="Fortnite map",
            description=(
                f"{len(pois)} named locations in the current map." if pois else None
            ),
            image=images.get("pois"),
            thumbnail=images.get("blank"),
            color=COLORS.neutral,
        )

    @fortnite.command(
        name="pois",
        description="List named locations on the current map.",
        example="",
    )
    async def fortnite_pois(self, ctx: Context) -> None:
        """List the current map's points of interest."""
        data = await self._fn_map()
        if not data:
            return await ctx.warn("The Fortnite **map** is unavailable right now.")
        names = [
            poi.get("name")
            for poi in data.get("pois") or []
            if isinstance(poi, dict) and poi.get("name")
        ]
        if not names:
            return await ctx.warn("No **named locations** are available right now.")
        await ctx.paginate(self._fn_text_pages("Map locations", names, 30))

    @fortnite.command(
        name="news",
        description="Show the latest Fortnite news.",
        example="",
    )
    async def fortnite_news(self, ctx: Context) -> None:
        """Show battle royale and save the world messages."""
        data = await self._fn_news()
        if not data:
            return await ctx.warn("No **news** is available right now.")
        motds = []
        for mode, key in (("Battle Royale", "br"), ("Save the World", "stw")):
            block = data.get(key) or {}
            items = block.get("motds") or block.get("messages") or []
            for item in items:
                if not isinstance(item, dict) or item.get("hidden"):
                    continue
                motds.append((mode, item))
        if not motds:
            return await ctx.warn("No **news** is available right now.")
        pages = []
        for number, (mode, item) in enumerate(motds, 1):
            embed = discord.Embed(
                title=self._fn_truncate(
                    f"{item.get('title') or 'Fortnite news'}", 256
                ),
                description=self._fn_truncate(item.get("body") or "", 4096) or None,
                color=COLORS.neutral,
            )
            if item.get("image"):
                embed.set_image(url=item["image"])
            embed.set_footer(
                text=f"{mode} • Page {number}/{len(motds)} • Fortnite-API.com"
            )
            pages.append(embed)
        await ctx.paginate(pages)

    @fortnite.command(
        name="aes",
        description="Show current AES keys and build version.",
        example="",
    )
    async def fortnite_aes(self, ctx: Context) -> None:
        """Show the current build AES keys."""
        data = await self._fn_aes()
        if not data:
            return await ctx.warn("The Fortnite **AES keys** are unavailable right now.")
        dynamic_keys = data.get("dynamicKeys") or []
        lines = []
        for key in dynamic_keys[:5]:
            if isinstance(key, dict):
                label = key.get("pakFilename") or key.get("pakGuid") or "Dynamic key"
                lines.append(
                    f"`{label}`: `{key.get('key') or 'Unknown'}`"
                )
            else:
                lines.append(f"`{key}`")
        if len(dynamic_keys) > 5:
            lines.append(f"and {len(dynamic_keys) - 5} more")
        embed = discord.Embed(title="Fortnite AES keys", color=COLORS.neutral)
        for field in (
            {
                "name": "Build",
                "value": self._fn_truncate(data.get("build") or "Unknown", 1024),
                "inline": False,
            },
            {
                "name": "Main Key",
                "value": f"`{data.get('mainKey') or 'Unknown'}`",
                "inline": False,
            },
            {
                "name": "Dynamic Keys",
                "value": self._fn_truncate("\n".join(lines) or "None", 1024),
                "inline": False,
            },
        ):
            embed.add_field(**field)
        embed.set_footer(text="For datamining only • Fortnite-API.com")
        await ctx.send(embed=embed)

    @fortnite.command(
        name="creator",
        description="Look up a Fortnite creator code.",
        example="ninja",
    )
    async def fortnite_creator(self, ctx: Context, *, code: str) -> None:
        """Look up a creator code's status."""
        code = code.strip()
        if not code:
            return await ctx.warn("Provide a **creator code**.")
        payload = await self._fn_api(
            "/v2/creatorcode/search", params={"name": code}
        )
        data = (payload or {}).get("data")
        if isinstance(data, list):
            data = data[0] if data else None
        if not isinstance(data, dict):
            return await ctx.warn(f"No **creator code** found for `{code}`.")
        account = data.get("account") or {}
        status = str(data.get("status") or "Unknown")
        verified = bool(data.get("verified"))
        embed = discord.Embed(
            title=self._fn_truncate(
                f"Creator code {data.get('code') or code}", 256
            ),
            color=COLORS.approve if status.upper() == "ACTIVE" else COLORS.warn,
        )
        for field in (
            {
                "name": "Code",
                "value": f"`{data.get('code') or code}`",
                "inline": True,
            },
            {
                "name": "Account",
                "value": self._fn_truncate(account.get("name") or "Unknown", 1024),
                "inline": True,
            },
            {
                "name": "Account ID",
                "value": f"`{account.get('id') or 'Unknown'}`",
                "inline": False,
            },
            {"name": "Status", "value": status, "inline": True},
            {
                "name": "Verified",
                "value": "Yes" if verified else "No",
                "inline": True,
            },
        ):
            embed.add_field(**field)
        embed.set_footer(text="Fortnite-API.com")
        await ctx.send(embed=embed)

    @fortnite.group(
        name="banners",
        aliases=["banner"],
        invoke_without_command=True,
        description="List Fortnite banners.",
        example="",
    )
    async def fortnite_banners(self, ctx: Context) -> None:
        """List every banner icon."""
        banners = await self._fn_banners()
        if not banners:
            return await ctx.warn("No **banners** are available right now.")
        lines = []
        for banner in banners:
            if not isinstance(banner, dict):
                continue
            name = banner.get("name") or banner.get("devName") or banner.get("id")
            images = banner.get("images") or {}
            icon = images.get("icon") or images.get("smallIcon")
            lines.append(f"[**{name}**]({icon})" if icon else f"**{name}**")
        if not lines:
            return await ctx.warn("No **banners** are available right now.")
        await ctx.paginate(self._fn_text_pages("Fortnite banners", lines, 20))

    @fortnite_banners.command(
        name="colors",
        description="List Fortnite banner colors.",
        example="",
    )
    async def fortnite_banner_colors(self, ctx: Context) -> None:
        """List banner color names with parsed hex values."""
        colors = await self._fn_banner_colors()
        if not colors:
            return await ctx.warn("No **banner colors** are available right now.")
        lines = []
        for color in colors:
            if not isinstance(color, dict):
                continue
            name = color.get("id") or "Unknown"
            parsed = self._fn_banner_color(color.get("color"))
            lines.append(f"**{name}** • `{parsed}`")
        if not lines:
            return await ctx.warn("No **banner colors** are available right now.")
        await ctx.paginate(self._fn_text_pages("Banner colors", lines, 20))

    @fortnite.command(
        name="playlists",
        description="List Fortnite playlists.",
        example="",
    )
    async def fortnite_playlists(self, ctx: Context) -> None:
        """List known playlists with player counts and game types."""
        playlists = await self._fn_playlists()
        if not playlists:
            return await ctx.warn("No **playlists** are available right now.")
        pages = []
        per_page = 10
        total = -(-len(playlists) // per_page)
        for index in range(0, len(playlists), per_page):
            embed = discord.Embed(title="Fortnite playlists", color=COLORS.neutral)
            for playlist in playlists[index : index + per_page]:
                if not isinstance(playlist, dict):
                    continue
                name = playlist.get("name") or playlist.get("id") or "Unknown"
                sub_name = playlist.get("subName")
                title = name
                if sub_name and sub_name.lower() != name.lower():
                    title = f"{name} ({sub_name})"
                game_type = str(playlist.get("gameType") or "Unknown")
                if game_type.startswith("EFortGameType::"):
                    game_type = game_type.split("::", 1)[1]
                value = (
                    f"`{playlist.get('id') or 'Unknown'}`\n"
                    f"Players: {playlist.get('minPlayers', '?')}-"
                    f"{playlist.get('maxPlayers', '?')} • Type: {game_type}"
                )
                embed.add_field(
                    name=self._fn_truncate(title, 256),
                    value=self._fn_truncate(value, 1024),
                    inline=False,
                )
            embed.set_footer(
                text=f"Page {index // per_page + 1}/{total}"
            )
            pages.append(embed)
        await ctx.paginate(pages)

    @fortnite.command(
        name="status",
        description="Show the Fortnite-API status.",
        example="",
    )
    async def fortnite_status(self, ctx: Context) -> None:
        """Show Fortnite-API availability, not Epic game server status."""
        payload = await self._fn_cached("/v2/aes", 60, stale=False)
        data = (payload or {}).get("data")
        online = isinstance(data, dict) and bool(data)
        fields = [
            {
                "name": "Status",
                "value": "Operational" if online else "Unavailable",
                "inline": True,
            }
        ]
        if data and data.get("build"):
            fields.append(
                {
                    "name": "Version",
                    "value": self._fn_truncate(data["build"], 1024),
                    "inline": True,
                }
            )
        embed = discord.Embed(
            title="Fortnite-API status",
            description=(
                "This reports **Fortnite-API.com** availability, "
                "not Epic Games game servers."
            ),
            color=COLORS.approve if online else COLORS.deny,
        )
        for field in fields:
            embed.add_field(**field)
        embed.set_footer(text="Fortnite-API.com status")
        await ctx.send(embed=embed)
