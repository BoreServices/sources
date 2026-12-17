"""
Fun cog.

Everything here is free and keyless: no API tokens, no premium checks, and
nothing CPU heavy (no image/video processing, no local ML models).

Skipped on purpose (resource heavy): quote, tone, ocr, ocrtr, lego, makegif,
transparent, tts channel.
"""

import ast
import asyncio
import io
import math
import operator
import random
import re
from collections import Counter
from datetime import timezone
from html import unescape
from typing import Any, Dict, List, Optional, Union
from urllib.parse import quote, quote_plus

import aiohttp
import discord
from discord import Embed, Member, User
from discord.ext.commands import Author, command, group
from discord.utils import escape_mentions
from loguru import logger

from base.config import COLORS
from base.context import Context
from base.managers.predicates import has_permissions, is_bot_owner
from base.managers.types import CogMeta

# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #

UA = {"User-Agent": "bore-bot/1.0 (discord bot)"}
HTML_TAG = re.compile(r"<[^>]+>")
CUSTOM_EMOJI = re.compile(r"<(a?):(\w{2,32}):(\d{15,25})>")


def trunc(text: Optional[str], limit: int) -> str:
    text = (text or "").strip()
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def strip_html(text: Optional[str]) -> str:
    return unescape(HTML_TAG.sub("", text or "")).strip()


def chunk_lines(text: str, limit: int = 1800) -> List[str]:
    pages, current = [], ""
    for line in text.splitlines():
        if len(current) + len(line) + 1 > limit and current:
            pages.append(current.rstrip())
            current = ""
        current += line[:limit] + "\n"
    if current.strip():
        pages.append(current.rstrip())
    return pages or [text[:limit]]


def number(value: Any) -> str:
    try:
        return f"{int(value):,}"
    except (TypeError, ValueError):
        return "N/A"


def add_page_footers(embeds: List[Embed], source: str) -> List[Embed]:
    for index, embed in enumerate(embeds, start=1):
        embed.set_footer(text=f"Page {index}/{len(embeds)} · {source}")
    return embeds


def is_nsfw(ctx: Context) -> bool:
    check = getattr(ctx.channel, "is_nsfw", None)
    return bool(check and check())


def find_image(ctx: Context, url: Optional[str]) -> Optional[str]:
    if url:
        return url if url.startswith(("http://", "https://")) else None
    reference = getattr(ctx.message.reference, "resolved", None)
    for message in (ctx.message, reference):
        if isinstance(message, discord.Message) and message.attachments:
            return message.attachments[0].url
    return None


def jpg(item: dict, key: str) -> Optional[str]:
    return ((item.get("images") or {}).get("jpg") or {}).get(key)


# --- safe math for `wolfram` (no eval, no sympy) --------------------------- #

_BIN = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
    ast.Pow: operator.pow,
}
_UNARY = {ast.UAdd: operator.pos, ast.USub: operator.neg}
_FUNCS = {
    "sqrt": math.sqrt,
    "sin": math.sin,
    "cos": math.cos,
    "tan": math.tan,
    "log": math.log10,
    "ln": math.log,
    "abs": abs,
    "round": round,
    "floor": math.floor,
    "ceil": math.ceil,
}
_CONSTS = {"pi": math.pi, "e": math.e}


def safe_eval(expression: str) -> float:
    if len(expression) > 100:
        raise ValueError("too long")

    def walk(node: ast.AST):
        if isinstance(node, ast.Expression):
            return walk(node.body)
        if (
            isinstance(node, ast.Constant)
            and isinstance(node.value, (int, float))
            and not isinstance(node.value, bool)
        ):
            return node.value
        if isinstance(node, ast.BinOp) and type(node.op) in _BIN:
            left, right = walk(node.left), walk(node.right)
            if isinstance(node.op, ast.Pow) and (abs(right) > 64 or abs(left) > 1e9):
                raise ValueError("exponent too large")
            result = _BIN[type(node.op)](left, right)
            if isinstance(result, complex):
                raise ValueError("complex result")
            return result
        if isinstance(node, ast.UnaryOp) and type(node.op) in _UNARY:
            return _UNARY[type(node.op)](walk(node.operand))
        if isinstance(node, ast.Name) and node.id in _CONSTS:
            return _CONSTS[node.id]
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id in _FUNCS
            and len(node.args) == 1
            and not node.keywords
        ):
            return _FUNCS[node.func.id](walk(node.args[0]))
        raise ValueError("unsupported expression")

    return walk(ast.parse(expression, mode="eval"))


def format_number(value: float) -> str:
    if isinstance(value, float):
        if value.is_integer() and abs(value) < 1e15:
            return f"{int(value):,}"
        return f"{value:.10g}"
    return f"{value:,}"


# --- tic tac toe ------------------------------------------------------------ #

WIN_LINES = (
    (0, 1, 2),
    (3, 4, 5),
    (6, 7, 8),
    (0, 3, 6),
    (1, 4, 7),
    (2, 5, 8),
    (0, 4, 8),
    (2, 4, 6),
)


def ttt_winner(board: List[str]) -> Optional[str]:
    for a, b, c in WIN_LINES:
        if board[a] and board[a] == board[b] == board[c]:
            return board[a]
    return None


class TTTCell(discord.ui.Button):
    def __init__(self, index: int):
        super().__init__(
            style=discord.ButtonStyle.secondary, label="\u200b", row=index // 3
        )
        self.index = index

    async def callback(self, interaction: discord.Interaction):
        await self.view.play(interaction, self)


class TicTacToeGame(discord.ui.View):
    def __init__(self, cog: "Fun", x: Member, o: Member):
        super().__init__(timeout=120)
        self.cog = cog
        self.players = {"X": x, "O": o}
        self.turn = "X"
        self.board: List[str] = [""] * 9
        self.message: Optional[discord.Message] = None
        for index in range(9):
            self.add_item(TTTCell(index))

    def embed(self, footer: Optional[str] = None) -> Embed:
        x, o = self.players["X"], self.players["O"]
        description = f"❌ {x.mention}  vs  ⭕ {o.mention}\n\n"
        description += footer or f"{self.players[self.turn].mention}'s turn"
        return Embed(color=COLORS.neutral, description=description)

    def release(self):
        for player in self.players.values():
            self.cog.ttt_active.discard(player.id)

    async def play(self, interaction: discord.Interaction, cell: TTTCell):
        if interaction.user.id != self.players[self.turn].id:
            return await interaction.response.send_message(
                "It's not your turn.", ephemeral=True
            )

        self.board[cell.index] = self.turn
        cell.label = self.turn
        cell.style = (
            discord.ButtonStyle.danger
            if self.turn == "X"
            else discord.ButtonStyle.primary
        )
        cell.disabled = True

        winner = ttt_winner(self.board)
        if winner or all(self.board):
            for child in self.children:
                child.disabled = True  # type: ignore
            self.stop()
            self.release()
            try:
                if winner:
                    won = self.players[winner]
                    lost = self.players["O" if winner == "X" else "X"]
                    await self.cog.ttt_record(won.id, lost.id)
                    footer = f"🏆 {won.mention} wins!"
                else:
                    await self.cog.ttt_record(
                        self.players["X"].id, self.players["O"].id, draw=True
                    )
                    footer = "It's a draw."
            except Exception as error:  # noqa: BLE001
                logger.error(f"tictactoe stats failed: {error}")
                footer = f"🏆 {self.players[winner].mention} wins!" if winner else "It's a draw."
            return await interaction.response.edit_message(
                embed=self.embed(footer), view=self
            )

        self.turn = "O" if self.turn == "X" else "X"
        await interaction.response.edit_message(embed=self.embed(), view=self)

    async def on_timeout(self):
        self.release()
        for child in self.children:
            child.disabled = True  # type: ignore
        if self.message:
            try:
                await self.message.edit(embed=self.embed("Game timed out."), view=self)
            except discord.HTTPException:
                pass


class TTTInvite(discord.ui.View):
    def __init__(self, cog: "Fun", challenger: Member, opponent: Member):
        super().__init__(timeout=60)
        self.cog = cog
        self.challenger = challenger
        self.opponent = opponent
        self.message: Optional[discord.Message] = None
        self.answered = False

        accept = discord.ui.Button(label="Accept", style=discord.ButtonStyle.success)
        decline = discord.ui.Button(label="Decline", style=discord.ButtonStyle.danger)
        accept.callback = self.on_accept  # type: ignore
        decline.callback = self.on_decline  # type: ignore
        self.add_item(accept)
        self.add_item(decline)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.opponent.id:
            await interaction.response.send_message(
                "Only the challenged player can respond.", ephemeral=True
            )
            return False
        return True

    def release(self):
        self.cog.ttt_active.discard(self.challenger.id)
        self.cog.ttt_active.discard(self.opponent.id)

    async def on_accept(self, interaction: discord.Interaction):
        self.answered = True
        self.stop()
        game = TicTacToeGame(self.cog, self.challenger, self.opponent)
        await interaction.response.edit_message(content=None, embed=game.embed(), view=game)
        game.message = interaction.message

    async def on_decline(self, interaction: discord.Interaction):
        self.answered = True
        self.stop()
        self.release()
        await interaction.response.edit_message(
            content=None,
            embed=Embed(
                color=COLORS.deny,
                description=f"{self.opponent.mention} declined the game.",
            ),
            view=None,
        )

    async def on_timeout(self):
        if self.answered:
            return
        self.release()
        if self.message:
            try:
                await self.message.edit(
                    content=None,
                    embed=Embed(color=COLORS.warn, description="The invite expired."),
                    view=None,
                )
            except discord.HTTPException:
                pass


class ConfirmView(discord.ui.View):
    def __init__(self, author_id: int):
        super().__init__(timeout=30)
        self.author_id = author_id
        self.value: Optional[bool] = None

        yes = discord.ui.Button(label="Confirm", style=discord.ButtonStyle.danger)
        no = discord.ui.Button(label="Cancel", style=discord.ButtonStyle.secondary)
        yes.callback = self.on_yes  # type: ignore
        no.callback = self.on_no  # type: ignore
        self.add_item(yes)
        self.add_item(no)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message(
                "This isn't your prompt.", ephemeral=True
            )
            return False
        return True

    async def on_yes(self, interaction: discord.Interaction):
        self.value = True
        self.stop()
        await interaction.response.defer()

    async def on_no(self, interaction: discord.Interaction):
        self.value = False
        self.stop()
        await interaction.response.defer()


class BlackTeaGame:
    def __init__(self):
        self.stopped = asyncio.Event()


# --------------------------------------------------------------------------- #
# cog
# --------------------------------------------------------------------------- #


class Fun(CogMeta):
    def __init__(self, bot):
        super().__init__(bot)
        self.session: Optional[aiohttp.ClientSession] = None
        self.ttt_active: set = set()
        self.blacktea_games: Dict[int, BlackTeaGame] = {}
        self._words: Optional[set] = None
        self._grams: List[str] = []
        self._words_lock = asyncio.Lock()

    async def cog_load(self) -> None:
        self.session = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=10), headers=UA
        )

    async def cog_unload(self) -> None:
        if self.session:
            await self.session.close()

    # ----------------------------- plumbing -------------------------------- #

    async def fetch_json(self, url: str, **kwargs) -> Optional[Any]:
        try:
            async with self.session.get(url, **kwargs) as response:  # type: ignore
                if response.status != 200:
                    return None
                return await response.json(content_type=None)
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
            return None

    @staticmethod
    def _ddg_sync(kind: str, query: str, **kwargs) -> list:
        from ddgs import DDGS

        return list(getattr(DDGS(), kind)(query, **kwargs))

    async def ddg(self, kind: str, query: str, **kwargs) -> list:
        try:
            return await asyncio.wait_for(
                asyncio.to_thread(self._ddg_sync, kind, query, **kwargs), timeout=15
            )
        except Exception:  # noqa: BLE001
            return []

    @staticmethod
    def safesearch(ctx: Context) -> str:
        return "off" if is_nsfw(ctx) else "moderate"

    # ------------------------------- howgay -------------------------------- #

    @command(
        name="howgay", aliases=["gayrate", "gay"], description="See how gay a user is."
    )
    async def howgay(self, ctx: Context, *, user: Union[Member, User] = Author):
        return await ctx.embed(
            description=f"{user.mention} is **{random.randint(1, 100)}%** gay 🏳️‍🌈"
        )

    # ------------------------------- search -------------------------------- #

    async def send_web_results(self, ctx: Context, search: str, source: str):
        async with ctx.typing():
            results = await self.ddg(
                "text", search, max_results=10, safesearch=self.safesearch(ctx)
            )
        if not results:
            return await ctx.warn(f"No results found for `{trunc(search, 60)}`.")

        embeds = [
            Embed(
                title=trunc(item.get("title"), 256) or None,
                url=item.get("href"),
                description=trunc(item.get("body"), 500) or None,
                color=COLORS.neutral,
            )
            for item in results
        ]
        return await ctx.paginate(add_page_footers(embeds, source))

    @command(
        name="duckduckgo",
        aliases=["ddg"],
        description="Search the DuckDuckGo search engine",
    )
    async def duckduckgo(self, ctx: Context, *, search: str):
        return await self.send_web_results(ctx, search, "DuckDuckGo")

    @command(
        name="google",
        aliases=["g"],
        description="Search the largest search engine on the internet",
    )
    async def google(self, ctx: Context, *, search: str):
        # Google has no free search API, so results come from DuckDuckGo.
        return await self.send_web_results(ctx, search, "Web search")

    async def send_image_results(
        self, ctx: Context, search: str, source: str, **kwargs
    ):
        async with ctx.typing():
            results = await self.ddg(
                "images",
                search,
                max_results=15,
                safesearch=self.safesearch(ctx),
                **kwargs,
            )
        results = [r for r in results if str(r.get("image", "")).startswith("http")]
        if not results:
            return await ctx.warn(f"No results found for `{trunc(search, 60)}`.")

        embeds = [
            Embed(
                title=trunc(item.get("title") or search, 256),
                url=item.get("url"),
                color=COLORS.neutral,
            ).set_image(url=item["image"])
            for item in results
        ]
        return await ctx.paginate(add_page_footers(embeds, source))

    @command(
        name="duckduckgoimage",
        aliases=["ddgim", "ddgimg"],
        description="Search duckduckgo for an image",
    )
    async def duckduckgoimage(self, ctx: Context, *, search: str):
        return await self.send_image_results(ctx, search, "DuckDuckGo Images")

    @command(
        name="image",
        aliases=["im", "img"],
        description="Search Google for an image",
    )
    async def image(self, ctx: Context, *, search: str):
        return await self.send_image_results(ctx, search, "Image search")

    @command(
        name="giphy", aliases=["gif"], description="Search Giphy for gif results"
    )
    async def giphy(self, ctx: Context, *, keyword: str):
        return await self.send_image_results(
            ctx, f"{keyword} giphy", "GIF search", type_image="animated_gif"
        )

    @command(name="tenor", description="Search Tenor for gif results")
    async def tenor(self, ctx: Context, *, keyword: str):
        return await self.send_image_results(
            ctx, f"{keyword} tenor", "GIF search", type_image="animated_gif"
        )

    @command(
        name="reverseimage",
        aliases=["rimage", "rimg"],
        description="Reverse Images on Google",
    )
    async def reverseimage(self, ctx: Context, url: str = None):  # type: ignore
        image = find_image(ctx, url)
        if not image:
            return await ctx.warn(
                "Provide an **image URL**, attach an image, or reply to one."
            )

        encoded = quote(image, safe="")
        return await ctx.embed(
            title="Reverse image search",
            description="Pick a search engine below.",
            image=image,
            buttons=[
                {
                    "label": "Google Lens",
                    "url": f"https://lens.google.com/uploadbyurl?url={encoded}",
                },
                {"label": "TinEye", "url": f"https://tineye.com/search?url={encoded}"},
                {
                    "label": "Yandex",
                    "url": f"https://yandex.com/images/search?rpt=imageview&url={encoded}",
                },
                {
                    "label": "Bing",
                    "url": f"https://www.bing.com/images/search?view=detailv2&iss=sbi&q=imgurl:{encoded}",
                },
            ],
        )

    # ------------------------------- lyrics -------------------------------- #

    @command(
        name="lyrics",
        aliases=["lyric", "lyr"],
        description="Gets lyrics for the given song",
    )
    async def lyrics(self, ctx: Context, *, query: str):
        async with ctx.typing():
            data = await self.fetch_json(
                f"https://lrclib.net/api/search?q={quote_plus(query)}"
            )
        tracks = [t for t in (data or []) if t.get("plainLyrics")]
        if not tracks:
            return await ctx.warn(f"No lyrics found for `{trunc(query, 60)}`.")

        track = tracks[0]
        title = f"{track.get('trackName')} — {track.get('artistName')}"
        embeds = [
            Embed(title=trunc(title, 256), description=page, color=COLORS.neutral)
            for page in chunk_lines(track["plainLyrics"])
        ]
        return await ctx.paginate(add_page_footers(embeds, "LRCLIB"))

    # --------------------------- books / anime ----------------------------- #

    @command(
        name="book",
        aliases=["goodreads"],
        description="Shows information of a book from Goodreads",
    )
    async def book(self, ctx: Context, *, search: str):
        async with ctx.typing():
            data = await self.fetch_json(
                "https://openlibrary.org/search.json",
                params={
                    "q": search,
                    "limit": 1,
                    "fields": "key,title,author_name,first_publish_year,number_of_pages_median,ratings_average,ratings_count,subject,cover_i,edition_count",
                },
            )
            docs = (data or {}).get("docs") or []
            if not docs:
                return await ctx.warn(f"No book found for `{trunc(search, 60)}`.")
            result = docs[0]
            work = await self.fetch_json(f"https://openlibrary.org{result['key']}.json")

        description = (work or {}).get("description")
        if isinstance(description, dict):
            description = description.get("value")

        rating = result.get("ratings_average")
        return await ctx.embed(
            title=trunc(result["title"], 256),
            url=f"https://openlibrary.org{result['key']}",
            description=trunc(description, 800) or None,
            thumbnail=(
                f"https://covers.openlibrary.org/b/id/{result['cover_i']}-L.jpg"
                if result.get("cover_i")
                else None
            ),
            fields=[
                {"name": "Author", "value": ", ".join(result.get("author_name", [])[:3]) or "Unknown", "inline": True},
                {"name": "First published", "value": str(result.get("first_publish_year", "N/A")), "inline": True},
                {"name": "Pages", "value": str(result.get("number_of_pages_median", "N/A")), "inline": True},
                {"name": "Rating", "value": f"{rating:.2f}/5 ({number(result.get('ratings_count'))})" if rating else "N/A", "inline": True},
                {"name": "Editions", "value": number(result.get("edition_count")), "inline": True},
                {"name": "Subjects", "value": trunc(", ".join(result.get("subject", [])[:5]), 200) or "N/A", "inline": True},
            ],
            footer={"text": "Open Library"},
        )

    async def jikan(self, ctx: Context, kind: str, search: str) -> Optional[dict]:
        params = {"q": search, "limit": 1}
        if kind in ("anime", "manga") and not is_nsfw(ctx):
            params["sfw"] = "true"
        async with ctx.typing():
            data = await self.fetch_json(
                f"https://api.jikan.moe/v4/{kind}", params=params
            )
        items = (data or {}).get("data") or []
        if not items:
            label = "character" if kind == "characters" else kind
            await ctx.warn(f"No {label} found for `{trunc(search, 60)}`.")
            return None
        return items[0]

    @staticmethod
    def names(items: Optional[list], limit: int = 4) -> str:
        return ", ".join(i.get("name", "?") for i in (items or [])[:limit]) or "N/A"

    @command(name="anime", description="Search MyAnimeList for anime information")
    async def anime(self, ctx: Context, *, search: str):
        item = await self.jikan(ctx, "anime", search)
        if not item:
            return
        return await ctx.embed(
            title=trunc(item.get("title_english") or item["title"], 256),
            url=item.get("url"),
            description=trunc(item.get("synopsis"), 900) or None,
            thumbnail=jpg(item, "large_image_url"),
            fields=[
                {"name": "Type", "value": str(item.get("type") or "N/A"), "inline": True},
                {"name": "Episodes", "value": str(item.get("episodes") or "?"), "inline": True},
                {"name": "Status", "value": str(item.get("status") or "N/A"), "inline": True},
                {"name": "Score", "value": str(item.get("score") or "N/A"), "inline": True},
                {"name": "Rank", "value": f"#{item['rank']}" if item.get("rank") else "N/A", "inline": True},
                {"name": "Members", "value": number(item.get("members")), "inline": True},
                {"name": "Aired", "value": (item.get("aired") or {}).get("string") or "N/A", "inline": True},
                {"name": "Studios", "value": self.names(item.get("studios")), "inline": True},
                {"name": "Genres", "value": self.names(item.get("genres"), 6), "inline": True},
            ],
            footer={"text": "MyAnimeList"},
        )

    @command(name="manga", description="Search MyAnimeList for manga information")
    async def manga(self, ctx: Context, *, search: str):
        item = await self.jikan(ctx, "manga", search)
        if not item:
            return
        return await ctx.embed(
            title=trunc(item.get("title_english") or item["title"], 256),
            url=item.get("url"),
            description=trunc(item.get("synopsis"), 900) or None,
            thumbnail=jpg(item, "large_image_url"),
            fields=[
                {"name": "Type", "value": str(item.get("type") or "N/A"), "inline": True},
                {"name": "Chapters", "value": str(item.get("chapters") or "?"), "inline": True},
                {"name": "Volumes", "value": str(item.get("volumes") or "?"), "inline": True},
                {"name": "Status", "value": str(item.get("status") or "N/A"), "inline": True},
                {"name": "Score", "value": str(item.get("score") or "N/A"), "inline": True},
                {"name": "Rank", "value": f"#{item['rank']}" if item.get("rank") else "N/A", "inline": True},
                {"name": "Authors", "value": self.names(item.get("authors")), "inline": True},
                {"name": "Genres", "value": self.names(item.get("genres"), 6), "inline": True},
            ],
            footer={"text": "MyAnimeList"},
        )

    @command(
        name="character",
        description="Search MyAnimeList for character information",
    )
    async def character(self, ctx: Context, *, search: str):
        item = await self.jikan(ctx, "characters", search)
        if not item:
            return
        return await ctx.embed(
            title=trunc(item["name"], 256),
            url=item.get("url"),
            description=trunc(item.get("about"), 900) or None,
            thumbnail=jpg(item, "image_url"),
            fields=[
                {"name": "Japanese name", "value": item.get("name_kanji") or "N/A", "inline": True},
                {"name": "Favorites", "value": number(item.get("favorites")), "inline": True},
                {"name": "Nicknames", "value": trunc(", ".join((item.get("nicknames") or [])[:5]), 200) or "None", "inline": True},
            ],
            footer={"text": "MyAnimeList"},
        )

    # ------------------------- tv / movies / games ------------------------- #

    @command(
        name="tvshow",
        aliases=["show"],
        description="Returns information about the specified TV show title given",
    )
    async def tvshow(self, ctx: Context, *, title: str):
        async with ctx.typing():
            show = await self.fetch_json(
                "https://api.tvmaze.com/singlesearch/shows", params={"q": title}
            )
        if not show:
            return await ctx.warn(f"No TV show found for `{trunc(title, 60)}`.")

        network = (show.get("network") or show.get("webChannel") or {}).get("name")
        rating = (show.get("rating") or {}).get("average")
        return await ctx.embed(
            title=trunc(show["name"], 256),
            url=show.get("url"),
            description=trunc(strip_html(show.get("summary")), 900) or None,
            thumbnail=(show.get("image") or {}).get("original"),
            fields=[
                {"name": "Rating", "value": f"{rating}/10" if rating else "N/A", "inline": True},
                {"name": "Status", "value": show.get("status") or "N/A", "inline": True},
                {"name": "Network", "value": network or "N/A", "inline": True},
                {"name": "Premiered", "value": show.get("premiered") or "N/A", "inline": True},
                {"name": "Ended", "value": show.get("ended") or "—", "inline": True},
                {"name": "Runtime", "value": f"{show['runtime']} min" if show.get("runtime") else "N/A", "inline": True},
                {"name": "Genres", "value": ", ".join(show.get("genres") or []) or "N/A", "inline": False},
            ],
            footer={"text": "TVmaze"},
        )

    async def itunes_movie(self, ctx: Context, title: str) -> Optional[dict]:
        async with ctx.typing():
            data = await self.fetch_json(
                "https://itunes.apple.com/search",
                params={"term": title, "media": "movie", "entity": "movie", "limit": 1},
            )
        results = (data or {}).get("results") or []
        if not results:
            await ctx.warn(f"No movie found for `{trunc(title, 60)}`.")
            return None
        return results[0]

    @group(
        name="movie",
        aliases=["kino"],
        invoke_without_command=True,
        description="Returns information about the specified movie title given",
    )
    async def movie(self, ctx: Context, *, title: str):
        item = await self.itunes_movie(ctx, title)
        if not item:
            return
        year = (item.get("releaseDate") or "")[:4] or "N/A"
        return await ctx.embed(
            title=f"{trunc(item['trackName'], 200)} ({year})",
            url=item.get("trackViewUrl"),
            description=trunc(item.get("shortDescription") or item.get("longDescription"), 500) or None,
            thumbnail=(item.get("artworkUrl100") or "").replace("100x100", "600x600") or None,
            fields=[
                {"name": "Director", "value": item.get("artistName") or "N/A", "inline": True},
                {"name": "Genre", "value": item.get("primaryGenreName") or "N/A", "inline": True},
                {"name": "Rated", "value": item.get("contentAdvisoryRating") or "N/A", "inline": True},
            ],
            footer={"text": "Use movie expand for more"},
        )

    @movie.command(name="expand", description="Returns more information on a movie")
    async def movie_expand(self, ctx: Context, *, title: str):
        item = await self.itunes_movie(ctx, title)
        if not item:
            return
        minutes = round(item["trackTimeMillis"] / 60000) if item.get("trackTimeMillis") else None
        return await ctx.embed(
            title=trunc(item["trackName"], 256),
            url=item.get("trackViewUrl"),
            description=trunc(item.get("longDescription") or item.get("shortDescription"), 1500) or None,
            thumbnail=(item.get("artworkUrl100") or "").replace("100x100", "600x600") or None,
            fields=[
                {"name": "Director", "value": item.get("artistName") or "N/A", "inline": True},
                {"name": "Released", "value": (item.get("releaseDate") or "")[:10] or "N/A", "inline": True},
                {"name": "Runtime", "value": f"{minutes} min" if minutes else "N/A", "inline": True},
                {"name": "Genre", "value": item.get("primaryGenreName") or "N/A", "inline": True},
                {"name": "Rated", "value": item.get("contentAdvisoryRating") or "N/A", "inline": True},
                {"name": "Country", "value": item.get("country") or "N/A", "inline": True},
            ],
            footer={"text": "Apple iTunes"},
        )

    @command(
        name="game",
        aliases=["gamesearch"],
        description="Returns information about the specified game title given",
    )
    async def game(self, ctx: Context, *, title: str):
        async with ctx.typing():
            found = await self.fetch_json(
                "https://store.steampowered.com/api/storesearch/",
                params={"term": title, "l": "english", "cc": "us"},
            )
            items = (found or {}).get("items") or []
            if not items:
                return await ctx.warn(f"No game found for `{trunc(title, 60)}`.")
            app_id = items[0]["id"]
            details = await self.fetch_json(
                "https://store.steampowered.com/api/appdetails",
                params={"appids": app_id, "l": "english", "cc": "us"},
            )
        data = ((details or {}).get(str(app_id)) or {}).get("data")
        if not data:
            return await ctx.warn(f"Couldn't load details for `{trunc(title, 60)}`.")

        try:
            required_age = int(data.get("required_age") or 0)
        except (TypeError, ValueError):
            required_age = 0
        if required_age >= 18 and not is_nsfw(ctx):
            return await ctx.warn("That game is age-restricted. Try this in an **NSFW** channel.")

        price = "Free" if data.get("is_free") else (data.get("price_overview") or {}).get("final_formatted") or "N/A"
        genres = ", ".join(g["description"] for g in (data.get("genres") or [])[:5])
        platforms = ", ".join(n.title() for n, ok in (data.get("platforms") or {}).items() if ok)
        return await ctx.embed(
            title=trunc(data["name"], 256),
            url=f"https://store.steampowered.com/app/{app_id}",
            description=trunc(data.get("short_description"), 600) or None,
            image=data.get("header_image"),
            fields=[
                {"name": "Price", "value": price, "inline": True},
                {"name": "Released", "value": (data.get("release_date") or {}).get("date") or "N/A", "inline": True},
                {"name": "Metacritic", "value": str((data.get("metacritic") or {}).get("score") or "N/A"), "inline": True},
                {"name": "Developers", "value": trunc(", ".join(data.get("developers") or []), 100) or "N/A", "inline": True},
                {"name": "Publishers", "value": trunc(", ".join(data.get("publishers") or []), 100) or "N/A", "inline": True},
                {"name": "Platforms", "value": platforms or "N/A", "inline": True},
                {"name": "Genres", "value": genres or "N/A", "inline": False},
            ],
            footer={"text": "Steam"},
        )

    # ------------------------------- wolfram ------------------------------- #

    @command(
        name="wolfram",
        aliases=["wolframalpha", "w", "wa", "calc"],
        description="Gets basic information about a query, like Google search",
    )
    async def wolfram(self, ctx: Context, *, query: str):
        # 1) local math
        expression = query.lower().replace("^", "**").replace("×", "*").replace("÷", "/")
        if re.search(r"\d", expression) and re.fullmatch(r"[\d\s+\-*/().,%a-z]+", expression):
            try:
                result = safe_eval(expression.replace(",", ""))
                return await ctx.embed(
                    title="Result",
                    description=f"`{trunc(query, 100)}` = **{format_number(result)}**",
                    footer={"text": "Calculated locally"},
                )
            except (ValueError, SyntaxError, ZeroDivisionError, OverflowError, TypeError):
                pass

        async with ctx.typing():
            # 2) DuckDuckGo instant answer
            data = await self.fetch_json(
                "https://api.duckduckgo.com/",
                params={"q": query, "format": "json", "no_html": 1, "skip_disambig": 1, "t": "bore"},
            )
            answer = data and (data.get("Answer") or data.get("AbstractText") or data.get("Definition"))
            if answer:
                image = str(data.get("Image") or "")
                return await ctx.embed(
                    title=trunc(data.get("Heading") or query, 256),
                    url=data.get("AbstractURL") or data.get("DefinitionURL") or None,
                    description=trunc(str(answer), 1500),
                    thumbnail=(f"https://duckduckgo.com{image}" if image.startswith("/") else image) or None,
                    footer={"text": "DuckDuckGo"},
                )

            # 3) Wikipedia
            search = await self.fetch_json(
                "https://en.wikipedia.org/w/api.php",
                params={"action": "query", "list": "search", "srsearch": query, "srlimit": 1, "format": "json"},
            )
            hits = ((search or {}).get("query") or {}).get("search") or []
            if hits:
                slug = quote(hits[0]["title"].replace(" ", "_"), safe="")
                page = await self.fetch_json(f"https://en.wikipedia.org/api/rest_v1/page/summary/{slug}")
                if page and page.get("extract"):
                    return await ctx.embed(
                        title=trunc(page.get("title"), 256),
                        url=((page.get("content_urls") or {}).get("desktop") or {}).get("page"),
                        description=trunc(page["extract"], 1500),
                        thumbnail=(page.get("thumbnail") or {}).get("source"),
                        footer={"text": "Wikipedia"},
                    )

        return await ctx.warn(f"No answer found for `{trunc(query, 60)}`.")

    # ------------------------------ translate ------------------------------ #

    @command(
        name="translate",
        aliases=["tr"],
        description="Translate text from or to any language",
    )
    async def translate(self, ctx: Context, to_language: str, *, text: str):
        """translate (to_language) (text) [--from language]"""
        source = "auto"
        found = re.search(r"--from\s+(\S+)", text)
        if found:
            source = found.group(1)
            text = (text[: found.start()] + text[found.end():]).strip()
        if not text:
            return await ctx.warn("Provide some **text** to translate.")
        if len(text) > 1500:
            return await ctx.warn("That text is too long (max **1500** characters).")

        def run() -> str:
            from deep_translator import GoogleTranslator

            last: Optional[Exception] = None
            for target, src in ((to_language, source), (to_language.lower(), source.lower())):
                try:
                    return GoogleTranslator(source=src, target=target).translate(text)
                except Exception as error:  # noqa: BLE001
                    last = error
            raise last  # type: ignore[misc]

        async with ctx.typing():
            try:
                translated = await asyncio.wait_for(asyncio.to_thread(run), timeout=15)
            except Exception:  # noqa: BLE001
                return await ctx.warn(
                    f"Couldn't translate that. Check the language (`{trunc(to_language, 30)}`) and try again."
                )

        if not translated:
            return await ctx.warn("The translator returned nothing.")
        return await ctx.embed(
            description=escape_mentions(trunc(translated, 4000)),
            footer={"text": f"{source} → {to_language}"},
        )

    # --------------------------------- steal -------------------------------- #

    @command(name="steal", description="View the most recent emote used")
    async def steal(self, ctx: Context, message_link: discord.Message = None):  # type: ignore
        message = message_link
        if message is None:
            resolved = getattr(ctx.message.reference, "resolved", None)
            message = resolved if isinstance(resolved, discord.Message) else None
        if message is None:
            return await ctx.warn("Provide a **message link**, or reply to a message.")
        if message.guild is None or message.guild.id != ctx.guild.id:  # type: ignore
            return await ctx.warn("That message isn't from **this server**.")

        items, seen = [], set()
        for animated, name, emoji_id in CUSTOM_EMOJI.findall(message.content):
            if emoji_id in seen:
                continue
            seen.add(emoji_id)
            extension = "gif" if animated else "png"
            items.append((name, f"https://cdn.discordapp.com/emojis/{emoji_id}.{extension}?size=256", f"Emoji · ID `{emoji_id}`"))
        for sticker in message.stickers:
            items.append((sticker.name, sticker.url, f"Sticker · ID `{sticker.id}`"))

        if not items:
            return await ctx.warn("That message has no **custom emojis** or **stickers**.")

        embeds = [
            Embed(title=name, url=url, description=info, color=COLORS.neutral).set_image(url=url)
            for name, url, info in items[:20]
        ]
        return await ctx.paginate(add_page_footers(embeds, "steal"))

    # ------------------------------ tictactoe ------------------------------ #

    async def ttt_record(self, first: int, second: int, draw: bool = False):
        pool = self.bot.pool
        query = (
            "INSERT INTO tictactoe_stats (user_id, {col}) VALUES ($1, 1) "
            "ON CONFLICT (user_id) DO UPDATE SET {col} = tictactoe_stats.{col} + 1"
        )
        if draw:
            await pool.execute(query.format(col="draws"), first)
            await pool.execute(query.format(col="draws"), second)
        else:
            await pool.execute(query.format(col="wins"), first)
            await pool.execute(query.format(col="losses"), second)

    @group(
        name="tictactoe",
        aliases=["ttt"],
        invoke_without_command=True,
        description="Play tic-tac-toe with somebody!",
    )
    async def tictactoe(self, ctx: Context, member: Member):
        if member.bot:
            return await ctx.warn("You can't play against a **bot**.")
        if member.id == ctx.author.id:
            return await ctx.warn("You can't play against **yourself**.")
        if ctx.author.id in self.ttt_active or member.id in self.ttt_active:
            return await ctx.warn("One of you is already in a **tic-tac-toe** game.")

        self.ttt_active.update({ctx.author.id, member.id})
        invite = TTTInvite(self, ctx.author, member)  # type: ignore
        invite.message = await ctx.send(
            content=member.mention,
            embed=Embed(
                color=COLORS.neutral,
                description=f"{ctx.author.mention} challenged you to **tic-tac-toe**. Accept?",
            ),
            view=invite,
        )

    @tictactoe.command(
        name="statistics",
        aliases=["stats"],
        description="View tic-tac-toe statistics of a member",
    )
    async def tictactoe_statistics(self, ctx: Context, member: Member = Author):
        row = await self.bot.pool.fetchrow(
            "SELECT wins, losses, draws FROM tictactoe_stats WHERE user_id = $1",
            member.id,
        )
        wins, losses, draws = (row["wins"], row["losses"], row["draws"]) if row else (0, 0, 0)
        total = wins + losses + draws
        return await ctx.embed(
            author={"name": member.display_name, "icon_url": member.display_avatar.url},
            fields=[
                {"name": "Wins", "value": str(wins), "inline": True},
                {"name": "Losses", "value": str(losses), "inline": True},
                {"name": "Draws", "value": str(draws), "inline": True},
                {"name": "Win rate", "value": f"{wins / total * 100:.0f}%" if total else "N/A", "inline": True},
            ],
        )

    @tictactoe.command(
        name="leaderboard",
        aliases=["lb"],
        description="View the most tic-tac-toe wins",
    )
    async def tictactoe_leaderboard(self, ctx: Context):
        rows = await self.bot.pool.fetch(
            "SELECT user_id, wins FROM tictactoe_stats WHERE wins > 0 ORDER BY wins DESC LIMIT 10"
        )
        if not rows:
            return await ctx.warn("Nobody has won a game yet.")
        lines = [
            f"`{index}.` <@{row['user_id']}> — **{row['wins']}** win{'s' if row['wins'] != 1 else ''}"
            for index, row in enumerate(rows, start=1)
        ]
        return await ctx.embed(title="Tic-tac-toe leaderboard", description="\n".join(lines))

    # ------------------------------- blacktea ------------------------------ #

    async def load_words(self) -> bool:
        async with self._words_lock:
            if self._words is not None:
                return bool(self._grams)

            def build():
                from english_words import get_english_words_set

                words = {
                    w
                    for w in get_english_words_set(["web2"], alpha=True, lower=True)
                    if 3 <= len(w) <= 15
                }
                counts = Counter(
                    gram
                    for word in words
                    for gram in {word[i : i + 3] for i in range(len(word) - 2)}
                )
                return words, [g for g, c in counts.items() if c >= 80]

            try:
                self._words, self._grams = await asyncio.to_thread(build)
            except Exception as error:  # noqa: BLE001
                logger.error(f"blacktea word list failed: {error}")
                self._words, self._grams = set(), []
            return bool(self._grams)

    async def wait_for_word(
        self,
        ctx: Context,
        state: BlackTeaGame,
        gram: str,
        used: set,
        timeout: float,
    ) -> Optional[discord.Message]:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0 or state.stopped.is_set():
                return None
            message_task = asyncio.ensure_future(
                self.bot.wait_for(
                    "message",
                    check=lambda m: m.channel.id == ctx.channel.id and not m.author.bot,
                    timeout=remaining,
                )
            )
            stop_task = asyncio.ensure_future(state.stopped.wait())
            done, pending = await asyncio.wait(
                {message_task, stop_task}, return_when=asyncio.FIRST_COMPLETED
            )
            for task in pending:
                task.cancel()
            if stop_task in done:
                return None
            try:
                message = message_task.result()
            except asyncio.TimeoutError:
                return None
            word = message.content.strip().lower()
            if gram in word and word in self._words and word not in used:  # type: ignore
                return message

    @group(
        name="blacktea",
        invoke_without_command=True,
        description="Find a word with 3 letters!",
    )
    async def blacktea(self, ctx: Context):
        if ctx.channel.id in self.blacktea_games:
            return await ctx.warn("A **Black Tea** game is already running in this channel.")

        state = BlackTeaGame()
        self.blacktea_games[ctx.channel.id] = state
        try:
            async with ctx.typing():
                ready = await self.load_words()
            if not ready:
                return await ctx.warn("The word list couldn't be loaded.")

            rounds, scores, used = 10, Counter(), set()
            await ctx.embed(
                title="🍵 Black Tea",
                description=(
                    "I'll give you **3 letters**. Be the first to send a word containing them!\n"
                    f"**{rounds}** rounds · **15** seconds each. Use `blacktea end` to stop."
                ),
            )
            await asyncio.sleep(2)

            for round_no in range(1, rounds + 1):
                if state.stopped.is_set():
                    break
                gram = random.choice(self._grams)
                await ctx.send(
                    embed=Embed(
                        color=COLORS.neutral,
                        title=f"Round {round_no}/{rounds}",
                        description=f"Type a word containing **`{gram.upper()}`**",
                    )
                )
                winner = await self.wait_for_word(ctx, state, gram, used, 15)
                if state.stopped.is_set():
                    break
                if winner is None:
                    example = random.choice([w for w in self._words if gram in w])  # type: ignore
                    await ctx.send(f"⏰ Time's up! Example: **{example}**")
                else:
                    used.add(winner.content.strip().lower())
                    scores[winner.author.id] += 1
                    try:
                        await winner.add_reaction("✅")
                    except discord.HTTPException:
                        pass
                await asyncio.sleep(1.5)

            if scores:
                board = "\n".join(
                    f"`{i}.` <@{uid}> — **{points}**"
                    for i, (uid, points) in enumerate(scores.most_common(10), start=1)
                )
                await ctx.embed(title="🍵 Final scores", description=board)
            elif not state.stopped.is_set():
                await ctx.warn("Nobody scored this game.")
        finally:
            self.blacktea_games.pop(ctx.channel.id, None)

    @blacktea.command(
        name="end",
        aliases=["quit", "stop", "cancel"],
        description="End the current Black Tea game",
    )
    @has_permissions(manage_messages=True)
    async def blacktea_end(self, ctx: Context):
        state = self.blacktea_games.get(ctx.channel.id)
        if not state:
            return await ctx.warn("There's no **Black Tea** game running here.")
        state.stopped.set()
        return await ctx.approve("Ended the **Black Tea** game.")

    # --------------------------------- tags -------------------------------- #

    @staticmethod
    def tag_name(name: str) -> str:
        return name.strip().lower()

    def can_manage_tag(self, ctx: Context, author_id: int) -> bool:
        return (
            author_id == ctx.author.id
            or ctx.author.guild_permissions.manage_messages  # type: ignore
            or is_bot_owner(ctx)
        )

    @group(
        name="tags",
        aliases=["tag", "t"],
        invoke_without_command=True,
        description="View a tag from this server",
    )
    async def tags(self, ctx: Context, *, tag_name: str):
        name = self.tag_name(tag_name)
        row = await self.bot.pool.fetchrow(
            "UPDATE tags SET uses = uses + 1 WHERE guild_id = $1 AND name = $2 RETURNING content",
            ctx.guild.id,
            name,
        )
        if not row:
            return await ctx.warn(f"No tag named `{trunc(name, 50)}` exists.")
        return await ctx.send(trunc(row["content"], 2000))

    @tags.command(name="add", aliases=["create"], description="Add a tag to guild")
    @has_permissions(attach_files=True)
    async def tags_add(self, ctx: Context, tag_name: str, *, context: str):
        name = self.tag_name(tag_name)
        if not name or len(name) > 50:
            return await ctx.warn("Tag names must be **1-50** characters.")
        if name in self.tags.all_commands:
            return await ctx.warn(f"`{name}` is a reserved name.")
        if len(context) > 1900:
            return await ctx.warn("Tag content is limited to **1900** characters.")

        count = await self.bot.pool.fetchval(
            "SELECT COUNT(*) FROM tags WHERE guild_id = $1", ctx.guild.id
        )
        if count >= 500:
            return await ctx.warn("This server has reached the **500** tag limit.")

        status = await self.bot.pool.execute(
            "INSERT INTO tags (guild_id, name, content, author_id) VALUES ($1, $2, $3, $4) ON CONFLICT DO NOTHING",
            ctx.guild.id,
            name,
            context,
            ctx.author.id,
        )
        if status.endswith(" 0"):
            return await ctx.warn(f"A tag named `{name}` already exists.")
        return await ctx.approve(f"Created the tag `{name}`.")

    @tags.command(
        name="edit",
        aliases=["change", "update"],
        description="Edit the contents of your tag",
    )
    async def tags_edit(self, ctx: Context, tag_name: str, *, new_context: str):
        name = self.tag_name(tag_name)
        row = await self.bot.pool.fetchrow(
            "SELECT author_id FROM tags WHERE guild_id = $1 AND name = $2",
            ctx.guild.id,
            name,
        )
        if not row:
            return await ctx.warn(f"No tag named `{trunc(name, 50)}` exists.")
        if not self.can_manage_tag(ctx, row["author_id"]):
            return await ctx.warn("You can only edit **your own** tags.")
        if len(new_context) > 1900:
            return await ctx.warn("Tag content is limited to **1900** characters.")
        await self.bot.pool.execute(
            "UPDATE tags SET content = $3 WHERE guild_id = $1 AND name = $2",
            ctx.guild.id,
            name,
            new_context,
        )
        return await ctx.approve(f"Updated the tag `{name}`.")

    @tags.command(name="random", description="Return a random tag")
    async def tags_random(self, ctx: Context):
        row = await self.bot.pool.fetchrow(
            "SELECT content FROM tags WHERE guild_id = $1 ORDER BY random() LIMIT 1",
            ctx.guild.id,
        )
        if not row:
            return await ctx.warn("This server has no tags yet.")
        return await ctx.send(trunc(row["content"], 2000))

    @tags.command(
        name="rename", aliases=["editname"], description="Rename your tags name"
    )
    async def tags_rename(self, ctx: Context, tag_name: str, *, new_name: str):
        old, new = self.tag_name(tag_name), self.tag_name(new_name)
        if not new or len(new) > 50:
            return await ctx.warn("Tag names must be **1-50** characters.")
        if new in self.tags.all_commands:
            return await ctx.warn(f"`{new}` is a reserved name.")
        row = await self.bot.pool.fetchrow(
            "SELECT author_id FROM tags WHERE guild_id = $1 AND name = $2",
            ctx.guild.id,
            old,
        )
        if not row:
            return await ctx.warn(f"No tag named `{trunc(old, 50)}` exists.")
        if not self.can_manage_tag(ctx, row["author_id"]):
            return await ctx.warn("You can only rename **your own** tags.")
        if await self.bot.pool.fetchval(
            "SELECT 1 FROM tags WHERE guild_id = $1 AND name = $2", ctx.guild.id, new
        ):
            return await ctx.warn(f"A tag named `{new}` already exists.")
        await self.bot.pool.execute(
            "UPDATE tags SET name = $3 WHERE guild_id = $1 AND name = $2",
            ctx.guild.id,
            old,
            new,
        )
        return await ctx.approve(f"Renamed `{old}` to `{new}`.")

    @tags.command(name="reset", description="Reset every tag for this guild")
    @has_permissions(manage_guild=True)
    async def tags_reset(self, ctx: Context):
        view = ConfirmView(ctx.author.id)
        prompt = await ctx.send(
            embed=Embed(
                color=COLORS.warn,
                description=f"{ctx.author.mention}: Delete **every tag** in this server? This can't be undone.",
            ),
            view=view,
        )
        await view.wait()
        try:
            await prompt.delete()
        except discord.HTTPException:
            pass
        if not view.value:
            return await ctx.warn("Cancelled.")
        await self.bot.pool.execute("DELETE FROM tags WHERE guild_id = $1", ctx.guild.id)
        return await ctx.approve("Deleted **every tag** in this server.")

    @tags.command(
        name="search", aliases=["look"], description="Search for tags containing a keyword"
    )
    async def tags_search(self, ctx: Context, *, search: str):
        escaped = search.lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        rows = await self.bot.pool.fetch(
            "SELECT name FROM tags WHERE guild_id = $1 AND name LIKE $2 ORDER BY name LIMIT 50",
            ctx.guild.id,
            f"%{escaped}%",
        )
        if not rows:
            return await ctx.warn(f"No tags found matching `{trunc(search, 50)}`.")
        return await self.send_tag_pages(
            ctx, [r["name"] for r in rows], f"Tags matching “{trunc(search, 40)}”"
        )

    @tags.command(
        name="remove", aliases=["del", "delete"], description="Remove a tag from guild"
    )
    async def tags_remove(self, ctx: Context, *, tag_name: str):
        name = self.tag_name(tag_name)
        row = await self.bot.pool.fetchrow(
            "SELECT author_id FROM tags WHERE guild_id = $1 AND name = $2",
            ctx.guild.id,
            name,
        )
        if not row:
            return await ctx.warn(f"No tag named `{trunc(name, 50)}` exists.")
        if not self.can_manage_tag(ctx, row["author_id"]):
            return await ctx.warn("You can only remove **your own** tags.")
        await self.bot.pool.execute(
            "DELETE FROM tags WHERE guild_id = $1 AND name = $2", ctx.guild.id, name
        )
        return await ctx.approve(f"Removed the tag `{name}`.")

    async def send_tag_pages(self, ctx: Context, names: List[str], title: str):
        embeds = []
        for start in range(0, len(names), 10):
            lines = [
                f"`{start + i}.` {escape_mentions(n)}"
                for i, n in enumerate(names[start : start + 10], start=1)
            ]
            embeds.append(Embed(title=title, description="\n".join(lines), color=COLORS.neutral))
        return await ctx.paginate(add_page_footers(embeds, f"{len(names)} tag(s)"))

    @tags.command(name="list", description="View a list of every tag in guild")
    async def tags_list(self, ctx: Context, member: Member = None):  # type: ignore
        if member:
            rows = await self.bot.pool.fetch(
                "SELECT name FROM tags WHERE guild_id = $1 AND author_id = $2 ORDER BY name",
                ctx.guild.id,
                member.id,
            )
            title = f"{member.display_name}'s tags"
        else:
            rows = await self.bot.pool.fetch(
                "SELECT name FROM tags WHERE guild_id = $1 ORDER BY name", ctx.guild.id
            )
            title = f"Tags in {ctx.guild.name}"
        if not rows:
            return await ctx.warn("No tags found.")
        return await self.send_tag_pages(ctx, [r["name"] for r in rows], trunc(title, 250))

    @tags.command(
        name="author",
        aliases=["owner", "creator"],
        description="View the author of a tag",
    )
    async def tags_author(self, ctx: Context, *, tag_name: str):
        name = self.tag_name(tag_name)
        row = await self.bot.pool.fetchrow(
            "SELECT author_id, created_at, uses FROM tags WHERE guild_id = $1 AND name = $2",
            ctx.guild.id,
            name,
        )
        if not row:
            return await ctx.warn(f"No tag named `{trunc(name, 50)}` exists.")
        created = row["created_at"].replace(tzinfo=timezone.utc)
        return await ctx.embed(
            title=f"Tag: {trunc(name, 100)}",
            fields=[
                {"name": "Author", "value": f"<@{row['author_id']}>", "inline": True},
                {"name": "Uses", "value": number(row["uses"]), "inline": True},
                {"name": "Created", "value": discord.utils.format_dt(created, "R"), "inline": True},
            ],
        )

    # --------------------------------- juul -------------------------------- #

    async def juul_state(self, guild_id: int):
        await self.bot.pool.execute(
            "INSERT INTO juul (guild_id) VALUES ($1) ON CONFLICT DO NOTHING", guild_id
        )
        return await self.bot.pool.fetchrow("SELECT * FROM juul WHERE guild_id = $1", guild_id)

    @group(
        name="juul",
        invoke_without_command=True,
        description="Share a juul with your friends!",
    )
    async def juul(self, ctx: Context):
        return await ctx.send_help(ctx.command)

    @juul.command(name="hit", description="Hit the servers juul")
    async def juul_hit(self, ctx: Context):
        state = await self.juul_state(ctx.guild.id)
        if not state["enabled"]:
            return await ctx.warn("The juul is **turned off** in this server.")
        holder = state["holder_id"]
        if holder and holder != ctx.author.id:
            return await ctx.warn(f"<@{holder}> has the juul. Try `{ctx.clean_prefix}juul steal`.")

        await self.bot.pool.execute(
            "UPDATE juul SET holder_id = $2, hits = hits + 1 WHERE guild_id = $1",
            ctx.guild.id,
            ctx.author.id,
        )
        await self.bot.pool.execute(
            "INSERT INTO juul_hits (guild_id, user_id, hits) VALUES ($1, $2, 1) "
            "ON CONFLICT (guild_id, user_id) DO UPDATE SET hits = juul_hits.hits + 1",
            ctx.guild.id,
            ctx.author.id,
        )
        return await ctx.embed(
            description=f"💨 {ctx.author.mention} hit the **{state['flavor']}** juul. (**{state['hits'] + 1:,}** hits total)"
        )

    @juul.command(name="pass", description="Pass the servers juul to someone else")
    async def juul_pass(self, ctx: Context, member: Member):
        state = await self.juul_state(ctx.guild.id)
        if not state["enabled"]:
            return await ctx.warn("The juul is **turned off** in this server.")
        if member.bot or member.id == ctx.author.id:
            return await ctx.warn("Pass it to **someone else**.")
        if state["holder_id"] and state["holder_id"] != ctx.author.id:
            return await ctx.warn("You don't have the juul.")
        await self.bot.pool.execute(
            "UPDATE juul SET holder_id = $2 WHERE guild_id = $1", ctx.guild.id, member.id
        )
        return await ctx.embed(
            description=f"🫴 {ctx.author.mention} passed the **{state['flavor']}** juul to {member.mention}."
        )

    @juul.command(name="steal", description="Steal the servers juul")
    async def juul_steal(self, ctx: Context):
        state = await self.juul_state(ctx.guild.id)
        if not state["enabled"]:
            return await ctx.warn("The juul is **turned off** in this server.")
        holder = state["holder_id"]
        if not holder:
            return await ctx.warn(f"Nobody has the juul yet. Try `{ctx.clean_prefix}juul hit`.")
        if holder == ctx.author.id:
            return await ctx.warn("You already have the juul.")
        if random.random() < 0.5:
            await self.bot.pool.execute(
                "UPDATE juul SET holder_id = $2 WHERE guild_id = $1", ctx.guild.id, ctx.author.id
            )
            return await ctx.embed(
                description=f"🥷 {ctx.author.mention} stole the juul from <@{holder}>!"
            )
        return await ctx.embed(
            description=f"🚫 <@{holder}> caught {ctx.author.mention} trying to steal the juul."
        )

    @juul.command(name="stats", description="Show the servers juul stats")
    async def juul_stats(self, ctx: Context):
        state = await self.juul_state(ctx.guild.id)
        top = await self.bot.pool.fetch(
            "SELECT user_id, hits FROM juul_hits WHERE guild_id = $1 ORDER BY hits DESC LIMIT 5",
            ctx.guild.id,
        )
        leaderboard = "\n".join(
            f"`{i}.` <@{r['user_id']}> — **{r['hits']:,}**" for i, r in enumerate(top, start=1)
        ) or "No hits yet."
        return await ctx.embed(
            title=f"{ctx.guild.name}'s juul",
            fields=[
                {"name": "Status", "value": "On" if state["enabled"] else "Off", "inline": True},
                {"name": "Flavor", "value": state["flavor"], "inline": True},
                {"name": "Holder", "value": f"<@{state['holder_id']}>" if state["holder_id"] else "Nobody", "inline": True},
                {"name": "Total hits", "value": f"{state['hits']:,}", "inline": True},
                {"name": "Top hitters", "value": leaderboard, "inline": False},
            ],
        )

    @juul.command(name="toggle", description="Toggle the servers juul on or off")
    @has_permissions(manage_guild=True)
    async def juul_toggle(self, ctx: Context):
        state = await self.juul_state(ctx.guild.id)
        enabled = not state["enabled"]
        await self.bot.pool.execute(
            "UPDATE juul SET enabled = $2 WHERE guild_id = $1", ctx.guild.id, enabled
        )
        return await ctx.approve(f"The juul is now **{'on' if enabled else 'off'}**.")

    @juul.command(name="flavor", aliases=["pod"], description="Change the servers juul's flavor")
    @has_permissions(manage_guild=True)
    async def juul_flavor(self, ctx: Context, *, flavor: str):
        flavor = escape_mentions(flavor.strip())
        if not flavor or len(flavor) > 30:
            return await ctx.warn("Flavors must be **1-30** characters.")
        await self.juul_state(ctx.guild.id)
        await self.bot.pool.execute(
            "UPDATE juul SET flavor = $2 WHERE guild_id = $1", ctx.guild.id, flavor
        )
        return await ctx.approve(f"The juul flavor is now **{flavor}**.")
