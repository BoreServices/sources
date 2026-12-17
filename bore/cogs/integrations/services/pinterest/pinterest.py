from __future__ import annotations

from typing import Optional

import discord
from discord.ext import commands
from discord.ext.commands import BucketType, cooldown
from loguru import logger

from base.config import COLORS
from base.context import Context
from base.managers.pinterest import PinterestScraper


class PinterestService:
    """Pinterest command mixin. The owning Integration cog supplies self.bot."""

    _pinterest: PinterestScraper | None = None
    _pinterest_session = None

    async def cog_load(self) -> None:
        # Discord's shared session uses a DummyCookieJar (drops all cookies),
        # so Pinterest's CSRF flow ("No CSRF cookie") can never succeed on it.
        # Use a dedicated session with a real jar instead.
        import aiohttp
        self._pinterest_session = aiohttp.ClientSession()
        self._pinterest = PinterestScraper(self._pinterest_session)
        await super().cog_load()

    async def cog_unload(self) -> None:
        await super().cog_unload()
        session = getattr(self, "_pinterest_session", None)
        if session is not None and not session.closed:
            await session.close()
        self._pinterest_session = None
        self._pinterest = None

    def _scraper(self) -> Optional[PinterestScraper]:
        if self._pinterest is None:
            logger.warning("Pinterest scraper not initialised")
            return None
        return self._pinterest

    def _pin_embeds(self, pins: list[dict], footer_prefix: Optional[str] = None) -> list[discord.Embed]:
        embeds: list[discord.Embed] = []
        for pin in pins[:15]:
            title = (pin.get("title") or "(untitled)")[:256]
            url = pin.get("link") or f"https://www.pinterest.com/pin/{pin['id']}/"
            desc = pin.get("description") or ""
            if len(desc) > 300:
                desc = desc[:297] + "..."
            embed = discord.Embed(
                title=title,
                url=url,
                description=desc or None,
                color=COLORS.neutral,
            )
            embed.set_image(url=pin["image_url"])
            footer = f"pin {pin['id']}"
            if pin.get("pinner_username"):
                footer += f" · by {pin['pinner_username']}"
            if footer_prefix:
                footer = f"{footer_prefix} · {footer}"
            embed.set_footer(text=footer)
            embeds.append(embed)
        return embeds

    @commands.group(
        name="pinterest",
        aliases=["pint"],
        invoke_without_command=True,
        example="user nasa",
        description="Look up Pinterest users, boards, and pins",
    )
    async def pinterest(self, ctx: Context) -> None:
        """Look up Pinterest users, boards, and pins"""
        await ctx.send_help(ctx.command)

    @pinterest.command(
        name="user",
        aliases=["profile"],
        example="nasa",
        description="View a Pinterest user's profile",
    )
    @cooldown(1, 5, BucketType.user)
    async def pinterest_user(self, ctx: Context, *, username: str) -> None:
        """View a Pinterest user's profile"""
        username = username.strip().lstrip("@")
        try:
            scraper = self._scraper()
            if scraper is None:
                return await ctx.warn("Pinterest is not responding. Try again later.")
            profile = await scraper.resolve_user(username)
            if not profile:
                return await ctx.warn(f"No Pinterest user found for `{username}`.")
            fields = [
                {"name": "Followers", "value": str(profile.get("follower_count", 0)), "inline": True},
                {"name": "Following", "value": str(profile.get("following_count", 0)), "inline": True},
                {"name": "Pins", "value": str(profile.get("pin_count", 0)), "inline": True},
            ]
            if profile.get("website_url"):
                fields.append({"name": "Website", "value": f"[{profile['website_url']}]({profile['website_url']})", "inline": True})
            await ctx.embed(
                title=profile.get("full_name") or profile.get("username"),
                url=f"https://www.pinterest.com/{profile.get('username', username)}/",
                description=profile.get("about"),
                thumbnail=profile.get("avatar_url"),
                fields=fields,
                color=COLORS.neutral,
                footer={"text": f"pinterest.com/{profile.get('username', username)}"},
            )
        except Exception:
            logger.exception("pinterest user failed for {!r}", username)
            await ctx.warn("Pinterest is not responding. Try again later.")

    @pinterest.command(
        name="pins",
        example="nasa",
        description="Browse a user's recent pins",
    )
    @cooldown(1, 5, BucketType.user)
    async def pinterest_pins(self, ctx: Context, username: str, page: int = 1) -> None:
        """Browse a user's recent pins"""
        username = username.strip().lstrip("@")
        try:
            scraper = self._scraper()
            if scraper is None:
                return await ctx.warn("Pinterest is not responding. Try again later.")
            pins, _ = await scraper.user_pins(username, count=25)
            if not pins:
                return await ctx.warn(f"No pins found for `{username}`.")
            await ctx.paginate(self._pin_embeds(pins))
        except Exception:
            logger.exception("pinterest pins failed for {!r}", username)
            await ctx.warn("Pinterest is not responding. Try again later.")

    @pinterest.command(
        name="boards",
        example="nasa",
        description="List a user's boards",
    )
    @cooldown(1, 5, BucketType.user)
    async def pinterest_boards(self, ctx: Context, *, username: str) -> None:
        """List a user's boards"""
        username = username.strip().lstrip("@")
        try:
            scraper = self._scraper()
            if scraper is None:
                return await ctx.warn("Pinterest is not responding. Try again later.")
            boards = await scraper.user_boards(username)
            if not boards:
                return await ctx.warn(f"No boards found for `{username}`.")
            total = len(boards)
            fields = []
            for board in boards[:25]:
                desc = board.get("description") or ""
                value = f"[{board.get('pin_count', 0)} pins]({board['url']})"
                if desc:
                    value += f"\n{desc[:500]}"
                fields.append({"name": board["name"][:256], "value": value[:1024], "inline": False})
            description = None
            if total > 25:
                description = f"Showing first 25 of {total}."
            await ctx.embed(
                title=f"Boards for {username}",
                url=f"https://www.pinterest.com/{username}/boards/",
                description=description,
                fields=fields,
                color=COLORS.neutral,
                footer={"text": f"{len(boards)} boards"},
            )
        except Exception:
            logger.exception("pinterest boards failed for {!r}", username)
            await ctx.warn("Pinterest is not responding. Try again later.")

    @pinterest.command(
        name="board",
        example="nasa/space-station",
        description="Browse a board's pins",
    )
    @cooldown(1, 5, BucketType.user)
    async def pinterest_board(self, ctx: Context, *, board: str) -> None:
        """Browse a board's pins"""
        try:
            scraper = self._scraper()
            if scraper is None:
                return await ctx.warn("Pinterest is not responding. Try again later.")
            pins, _ = await scraper.board_pins(board, count=25)
            if not pins:
                return await ctx.warn("No pins found for that board.")
            await ctx.paginate(self._pin_embeds(pins))
        except Exception:
            logger.exception("pinterest board failed for {!r}", board)
            await ctx.warn("Pinterest is not responding. Try again later.")

    @pinterest.command(
        name="search",
        example="space photography",
        description="Search Pinterest for pins",
    )
    @cooldown(1, 5, BucketType.user)
    async def pinterest_search(self, ctx: Context, *, query: str) -> None:
        """Search Pinterest for pins"""
        try:
            scraper = self._scraper()
            if scraper is None:
                return await ctx.warn("Pinterest is not responding. Try again later.")
            pins, _ = await scraper.search_pins(query, count=25)
            if not pins:
                return await ctx.warn(f"No pins found for `{query}`.")
            await ctx.paginate(self._pin_embeds(pins, footer_prefix=f"search: {query}"))
        except Exception:
            logger.exception("pinterest search failed for {!r}", query)
            await ctx.warn("Pinterest is not responding. Try again later.")
