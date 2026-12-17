from __future__ import annotations

import random

import aiohttp
import discord
from discord.ext.commands import command, group
from loguru import logger

from base.config import COLORS
from base.context import Context
from base.managers.predicates import has_permissions
from base.managers.types import CogMeta

BASE_URL = "https://raw.githubusercontent.com/BoreServices/roleplay-gifs/main"
INDEX_URL = f"{BASE_URL}/index.json"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS roleplay_settings (
    guild_id BIGINT PRIMARY KEY,
    enabled BOOL NOT NULL DEFAULT TRUE
);
CREATE TABLE IF NOT EXISTS roleplay_usage (
    guild_id BIGINT NOT NULL,
    category TEXT NOT NULL,
    count INT NOT NULL DEFAULT 0,
    PRIMARY KEY (guild_id, category)
);
"""

CATEGORIES = [
    "airkiss",
    "bite",
    "bleh",
    "brofist",
    "celebrate",
    "cheers",
    "clap",
    "cry",
    "cuddle",
    "dance",
    "facepalm",
    "handhold",
    "headbang",
    "hug",
    "kiss",
    "laugh",
    "lick",
    "love",
    "mad",
    "nervous",
    "nom",
    "nuzzle",
    "nyah",
    "pat",
    "peek",
    "pinch",
    "poke",
    "pout",
    "punch",
    "sad",
    "scared",
    "shout",
    "shrug",
    "shy",
    "sigh",
    "sip",
    "slap",
    "sleep",
    "smack",
    "smile",
    "sorry",
    "stare",
    "surprised",
    "thumbsup",
    "tickle",
    "tired",
    "wave",
    "wink",
    "yawn",
    "yay",
]

TEMPLATES = {
    "airkiss": {
        "description": "Blow an airkiss at someone.",
        "self": "**{author}** blows an airkiss at **{target}**",
        "other": "**{author}** blows an airkiss",
    },
    "bite": {
        "description": "Bite someone.",
        "self": "**{author}** bites **{target}**",
        "other": "**{author}** bites themselves",
    },
    "bleh": {
        "description": "Stick your tongue out at someone.",
        "self": "**{author}** sticks their tongue out at **{target}**",
        "other": "**{author}** sticks their tongue out",
    },
    "brofist": {
        "description": "Brofist someone.",
        "self": "**{author}** brofists **{target}**",
        "other": "**{author}** brofists the air",
    },
    "celebrate": {
        "description": "Celebrate with someone.",
        "self": "**{author}** celebrates with **{target}**",
        "other": "**{author}** celebrates",
    },
    "cheers": {
        "description": "Raise a glass with someone.",
        "self": "**{author}** raises a glass with **{target}**",
        "other": "**{author}** raises a glass",
    },
    "clap": {
        "description": "Clap for someone.",
        "self": "**{author}** claps for **{target}**",
        "other": "**{author}** claps",
    },
    "cry": {
        "description": "Cry with someone.",
        "self": "**{author}** cries with **{target}**",
        "other": "**{author}** cries",
    },
    "cuddle": {
        "description": "Cuddle someone.",
        "self": "**{author}** cuddles **{target}**",
        "other": "**{author}** cuddles a pillow",
    },
    "dance": {
        "description": "Dance with someone.",
        "self": "**{author}** dances with **{target}**",
        "other": "**{author}** dances",
    },
    "facepalm": {
        "description": "Facepalm at someone.",
        "self": "**{author}** facepalms at **{target}**",
        "other": "**{author}** facepalms",
    },
    "handhold": {
        "description": "Hold hands with someone.",
        "self": "**{author}** holds hands with **{target}**",
        "other": "**{author}** holds their own hand",
    },
    "headbang": {
        "description": "Headbang with someone.",
        "self": "**{author}** headbangs with **{target}**",
        "other": "**{author}** headbangs",
    },
    "hug": {
        "description": "Hug someone.",
        "self": "**{author}** hugs **{target}**",
        "other": "**{author}** hugs themselves",
    },
    "kiss": {
        "description": "Kiss someone.",
        "self": "**{author}** kisses **{target}**",
        "other": "**{author}** kisses the air",
    },
    "laugh": {
        "description": "Laugh with someone.",
        "self": "**{author}** laughs with **{target}**",
        "other": "**{author}** laughs",
    },
    "lick": {
        "description": "Lick someone.",
        "self": "**{author}** licks **{target}**",
        "other": "**{author}** licks their lips",
    },
    "love": {
        "description": "Show love to someone.",
        "self": "**{author}** loves **{target}**",
        "other": "**{author}** loves themselves",
    },
    "mad": {
        "description": "Show you are mad at someone.",
        "self": "**{author}** is mad at **{target}**",
        "other": "**{author}** is mad",
    },
    "nervous": {
        "description": "Get nervous around someone.",
        "self": "**{author}** gets nervous around **{target}**",
        "other": "**{author}** gets nervous",
    },
    "nom": {
        "description": "Nom on someone.",
        "self": "**{author}** noms on **{target}**",
        "other": "**{author}** noms on some food",
    },
    "nuzzle": {
        "description": "Nuzzle someone.",
        "self": "**{author}** nuzzles **{target}**",
        "other": "**{author}** nuzzles a pillow",
    },
    "nyah": {
        "description": "Nyah at someone.",
        "self": "**{author}** nyahs at **{target}**",
        "other": "**{author}** nyahs",
    },
    "pat": {
        "description": "Pat someone's head.",
        "self": "**{author}** pats **{target}** on the head",
        "other": "**{author}** pats themselves",
    },
    "peek": {
        "description": "Peek at someone.",
        "self": "**{author}** peeks at **{target}**",
        "other": "**{author}** peeks",
    },
    "pinch": {
        "description": "Pinch someone.",
        "self": "**{author}** pinches **{target}**",
        "other": "**{author}** pinches themselves",
    },
    "poke": {
        "description": "Poke someone.",
        "self": "**{author}** pokes **{target}**",
        "other": "**{author}** pokes themselves",
    },
    "pout": {
        "description": "Pout at someone.",
        "self": "**{author}** pouts at **{target}**",
        "other": "**{author}** pouts",
    },
    "punch": {
        "description": "Punch someone.",
        "self": "**{author}** punches **{target}**",
        "other": "**{author}** punches the air",
    },
    "sad": {
        "description": "Feel sad because of someone.",
        "self": "**{author}** is sad because of **{target}**",
        "other": "**{author}** is sad",
    },
    "scared": {
        "description": "Get scared of someone.",
        "self": "**{author}** is scared of **{target}**",
        "other": "**{author}** is scared",
    },
    "shout": {
        "description": "Shout at someone.",
        "self": "**{author}** shouts at **{target}**",
        "other": "**{author}** shouts",
    },
    "shrug": {
        "description": "Shrug at someone.",
        "self": "**{author}** shrugs at **{target}**",
        "other": "**{author}** shrugs",
    },
    "shy": {
        "description": "Act shy around someone.",
        "self": "**{author}** gets shy around **{target}**",
        "other": "**{author}** gets shy",
    },
    "sigh": {
        "description": "Sigh at someone.",
        "self": "**{author}** sighs at **{target}**",
        "other": "**{author}** sighs",
    },
    "sip": {
        "description": "Take a sip with someone.",
        "self": "**{author}** shares a drink with **{target}**",
        "other": "**{author}** takes a sip",
    },
    "slap": {
        "description": "Slap someone.",
        "self": "**{author}** slaps **{target}**",
        "other": "**{author}** slaps themselves",
    },
    "sleep": {
        "description": "Go to sleep.",
        "self": "**{author}** falls asleep beside **{target}**",
        "other": "**{author}** falls asleep",
    },
    "smack": {
        "description": "Smack someone.",
        "self": "**{author}** smacks **{target}**",
        "other": "**{author}** smacks themselves",
    },
    "smile": {
        "description": "Smile at someone.",
        "self": "**{author}** smiles at **{target}**",
        "other": "**{author}** smiles",
    },
    "sorry": {
        "description": "Apologize to someone.",
        "self": "**{author}** apologizes to **{target}**",
        "other": "**{author}** apologizes",
    },
    "stare": {
        "description": "Stare at someone.",
        "self": "**{author}** stares at **{target}**",
        "other": "**{author}** stares into space",
    },
    "surprised": {
        "description": "Act surprised by someone.",
        "self": "**{author}** is surprised by **{target}**",
        "other": "**{author}** is surprised",
    },
    "thumbsup": {
        "description": "Give someone a thumbs up.",
        "self": "**{author}** gives **{target}** a thumbs up",
        "other": "**{author}** gives a thumbs up",
    },
    "tickle": {
        "description": "Tickle someone.",
        "self": "**{author}** tickles **{target}**",
        "other": "**{author}** tickles themselves",
    },
    "tired": {
        "description": "Be tired because of someone.",
        "self": "**{author}** is tired because of **{target}**",
        "other": "**{author}** is tired",
    },
    "wave": {
        "description": "Wave at someone.",
        "self": "**{author}** waves at **{target}**",
        "other": "**{author}** waves",
    },
    "wink": {
        "description": "Wink at someone.",
        "self": "**{author}** winks at **{target}**",
        "other": "**{author}** winks",
    },
    "yawn": {
        "description": "Yawn at someone.",
        "self": "**{author}** yawns at **{target}**",
        "other": "**{author}** yawns",
    },
    "yay": {
        "description": "Celebrate with someone.",
        "self": "**{author}** cheers with **{target}**",
        "other": "**{author}** cheers",
    },
}

DEFAULT_COUNTS = {c: 20 for c in CATEGORIES}


class Roleplay(CogMeta):
    def __init__(self, bot) -> None:
        super().__init__(bot)
        # CogMeta's metaclass only collects @command objects from the class
        # namespace at definition time, so the setattr command factory cannot
        # register; the 50 commands below are explicit one-line stubs instead.
        self.counts: dict[str, int] = dict(DEFAULT_COUNTS)
        self._enabled_cache: dict[int, bool] = {}

    async def cog_load(self) -> None:
        await self.bot.pool.execute(_SCHEMA)
        await self._refresh_counts()
        rows = await self.bot.pool.fetch(
            "SELECT guild_id, enabled FROM roleplay_settings"
        )
        self._enabled_cache = {row["guild_id"]: row["enabled"] for row in rows}

    async def _refresh_counts(self) -> None:
        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(INDEX_URL) as response:
                    response.raise_for_status()
                    payload = await response.json()
        except Exception as exc:
            logger.warning(
                f"Roleplay: index.json fetch failed ({exc}); falling back to DEFAULT_COUNTS"
            )
            self.counts = dict(DEFAULT_COUNTS)
            return

        categories = payload.get("categories", payload)
        counts: dict[str, int] = {}
        missing: list[str] = []
        for category in CATEGORIES:
            count = categories.get(category)
            if isinstance(count, int) and count > 0:
                counts[category] = count
            else:
                missing.append(category)

        if missing:
            logger.warning(
                f"Roleplay: index.json is missing {', '.join(missing)}; "
                "using DEFAULT_COUNTS for those categories"
            )
            for category in missing:
                counts[category] = DEFAULT_COUNTS[category]

        self.counts = counts

    async def _send_roleplay(
        self, ctx: Context, category: str, target: discord.Member
    ) -> None:
        # Guild enable state mirrors the DB in memory; unset guilds default to
        # enabled, matching the schema's DEFAULT TRUE.
        if not self._enabled_cache.get(ctx.guild.id, True):
            return await ctx.warn("Roleplay commands are disabled in this server.")

        count = self.counts.get(category)
        if not count:
            return await ctx.warn("No GIFs are available for that category right now.")

        n = random.randint(1, count)
        url = f"{BASE_URL}/{category}/{n}.gif"
        template = TEMPLATES[category]
        rendered = template["self"].format(author=ctx.author.name, target=target.name)
        if target.id == ctx.author.id:
            rendered = template["other"].format(author=ctx.author.name)

        for attempt in (0, 1):
            try:
                await ctx.embed(description=rendered, image=url, color=COLORS.neutral)
                break
            except discord.HTTPException:
                if attempt == 1:
                    return await ctx.warn("That GIF failed to load. Try again.")
                # Retry once with a fresh index; do not walk the whole category.
                n = random.randint(1, count)
                url = f"{BASE_URL}/{category}/{n}.gif"

        try:
            await self.bot.pool.execute(
                """INSERT INTO roleplay_usage (guild_id, category, count)
                   VALUES ($1, $2, 1)
                   ON CONFLICT (guild_id, category) DO UPDATE
                   SET count = roleplay_usage.count + 1""",
                ctx.guild.id,
                category,
            )
        except Exception as exc:
            logger.warning(f"Roleplay: usage upsert failed for {category}: {exc}")

    @command(name="airkiss", example="@voby")
    async def airkiss(self, ctx: Context, member: discord.Member):
        await self._send_roleplay(ctx, "airkiss", member)

    @command(name="bite", example="@tessier")
    async def bite(self, ctx: Context, member: discord.Member):
        await self._send_roleplay(ctx, "bite", member)

    @command(name="bleh", example="@ethan")
    async def bleh(self, ctx: Context, member: discord.Member):
        await self._send_roleplay(ctx, "bleh", member)

    @command(name="brofist", example="@voby")
    async def brofist(self, ctx: Context, member: discord.Member):
        await self._send_roleplay(ctx, "brofist", member)

    @command(name="celebrate", example="@tessier")
    async def celebrate(self, ctx: Context, member: discord.Member):
        await self._send_roleplay(ctx, "celebrate", member)

    @command(name="cheers", example="@ethan")
    async def cheers(self, ctx: Context, member: discord.Member):
        await self._send_roleplay(ctx, "cheers", member)

    @command(name="clap", example="@voby")
    async def clap(self, ctx: Context, member: discord.Member):
        await self._send_roleplay(ctx, "clap", member)

    @command(name="cry", example="@tessier")
    async def cry(self, ctx: Context, member: discord.Member):
        await self._send_roleplay(ctx, "cry", member)

    @command(name="cuddle", example="@ethan")
    async def cuddle(self, ctx: Context, member: discord.Member):
        await self._send_roleplay(ctx, "cuddle", member)

    @command(name="dance", example="@voby")
    async def dance(self, ctx: Context, member: discord.Member):
        await self._send_roleplay(ctx, "dance", member)

    @command(name="facepalm", example="@tessier")
    async def facepalm(self, ctx: Context, member: discord.Member):
        await self._send_roleplay(ctx, "facepalm", member)

    @command(name="handhold", example="@ethan")
    async def handhold(self, ctx: Context, member: discord.Member):
        await self._send_roleplay(ctx, "handhold", member)

    @command(name="headbang", example="@voby")
    async def headbang(self, ctx: Context, member: discord.Member):
        await self._send_roleplay(ctx, "headbang", member)

    @command(name="hug", example="@tessier")
    async def hug(self, ctx: Context, member: discord.Member):
        await self._send_roleplay(ctx, "hug", member)

    @command(name="kiss", example="@ethan")
    async def kiss(self, ctx: Context, member: discord.Member):
        await self._send_roleplay(ctx, "kiss", member)

    @command(name="laugh", example="@voby")
    async def laugh(self, ctx: Context, member: discord.Member):
        await self._send_roleplay(ctx, "laugh", member)

    @command(name="lick", example="@tessier")
    async def lick(self, ctx: Context, member: discord.Member):
        await self._send_roleplay(ctx, "lick", member)

    @command(name="love", example="@ethan")
    async def love(self, ctx: Context, member: discord.Member):
        await self._send_roleplay(ctx, "love", member)

    @command(name="mad", example="@voby")
    async def mad(self, ctx: Context, member: discord.Member):
        await self._send_roleplay(ctx, "mad", member)

    @command(name="nervous", example="@tessier")
    async def nervous(self, ctx: Context, member: discord.Member):
        await self._send_roleplay(ctx, "nervous", member)

    @command(name="nom", example="@ethan")
    async def nom(self, ctx: Context, member: discord.Member):
        await self._send_roleplay(ctx, "nom", member)

    @command(name="nuzzle", example="@voby")
    async def nuzzle(self, ctx: Context, member: discord.Member):
        await self._send_roleplay(ctx, "nuzzle", member)

    @command(name="nyah", example="@tessier")
    async def nyah(self, ctx: Context, member: discord.Member):
        await self._send_roleplay(ctx, "nyah", member)

    @command(name="pat", example="@ethan")
    async def pat(self, ctx: Context, member: discord.Member):
        await self._send_roleplay(ctx, "pat", member)

    @command(name="peek", example="@voby")
    async def peek(self, ctx: Context, member: discord.Member):
        await self._send_roleplay(ctx, "peek", member)

    @command(name="pinch", example="@tessier")
    async def pinch(self, ctx: Context, member: discord.Member):
        await self._send_roleplay(ctx, "pinch", member)

    @command(name="poke", example="@ethan")
    async def poke(self, ctx: Context, member: discord.Member):
        await self._send_roleplay(ctx, "poke", member)

    @command(name="pout", example="@voby")
    async def pout(self, ctx: Context, member: discord.Member):
        await self._send_roleplay(ctx, "pout", member)

    @command(name="punch", example="@tessier")
    async def punch(self, ctx: Context, member: discord.Member):
        await self._send_roleplay(ctx, "punch", member)

    @command(name="sad", example="@ethan")
    async def sad(self, ctx: Context, member: discord.Member):
        await self._send_roleplay(ctx, "sad", member)

    @command(name="scared", example="@voby")
    async def scared(self, ctx: Context, member: discord.Member):
        await self._send_roleplay(ctx, "scared", member)

    @command(name="shout", example="@tessier")
    async def shout(self, ctx: Context, member: discord.Member):
        await self._send_roleplay(ctx, "shout", member)

    @command(name="shrug", example="@ethan")
    async def shrug(self, ctx: Context, member: discord.Member):
        await self._send_roleplay(ctx, "shrug", member)

    @command(name="shy", example="@voby")
    async def shy(self, ctx: Context, member: discord.Member):
        await self._send_roleplay(ctx, "shy", member)

    @command(name="sigh", example="@tessier")
    async def sigh(self, ctx: Context, member: discord.Member):
        await self._send_roleplay(ctx, "sigh", member)

    @command(name="sip", example="@ethan")
    async def sip(self, ctx: Context, member: discord.Member):
        await self._send_roleplay(ctx, "sip", member)

    @command(name="slap", example="@voby")
    async def slap(self, ctx: Context, member: discord.Member):
        await self._send_roleplay(ctx, "slap", member)

    @command(name="sleep", example="@tessier")
    async def sleep(self, ctx: Context, member: discord.Member):
        await self._send_roleplay(ctx, "sleep", member)

    @command(name="smack", example="@ethan")
    async def smack(self, ctx: Context, member: discord.Member):
        await self._send_roleplay(ctx, "smack", member)

    @command(name="smile", example="@voby")
    async def smile(self, ctx: Context, member: discord.Member):
        await self._send_roleplay(ctx, "smile", member)

    @command(name="sorry", example="@tessier")
    async def sorry(self, ctx: Context, member: discord.Member):
        await self._send_roleplay(ctx, "sorry", member)

    @command(name="stare", example="@ethan")
    async def stare(self, ctx: Context, member: discord.Member):
        await self._send_roleplay(ctx, "stare", member)

    @command(name="surprised", example="@voby")
    async def surprised(self, ctx: Context, member: discord.Member):
        await self._send_roleplay(ctx, "surprised", member)

    @command(name="thumbsup", example="@tessier")
    async def thumbsup(self, ctx: Context, member: discord.Member):
        await self._send_roleplay(ctx, "thumbsup", member)

    @command(name="tickle", example="@ethan")
    async def tickle(self, ctx: Context, member: discord.Member):
        await self._send_roleplay(ctx, "tickle", member)

    @command(name="tired", example="@voby")
    async def tired(self, ctx: Context, member: discord.Member):
        await self._send_roleplay(ctx, "tired", member)

    @command(name="wave", example="@tessier")
    async def wave(self, ctx: Context, member: discord.Member):
        await self._send_roleplay(ctx, "wave", member)

    @command(name="wink", example="@ethan")
    async def wink(self, ctx: Context, member: discord.Member):
        await self._send_roleplay(ctx, "wink", member)

    @command(name="yawn", example="@voby")
    async def yawn(self, ctx: Context, member: discord.Member):
        await self._send_roleplay(ctx, "yawn", member)

    @command(name="yay", example="@tessier")
    async def yay(self, ctx: Context, member: discord.Member):
        await self._send_roleplay(ctx, "yay", member)

    @group(
        name="roleplay",
        aliases=["rp"],
        invoke_without_command=True,
        example="",
    )
    @has_permissions(administrator=True)
    async def roleplay(self, ctx: Context):
        """Manage roleplay commands."""
        await ctx.send_help(ctx.command)

    @roleplay.command(name="enable", example="on")
    @has_permissions(administrator=True)
    async def roleplay_enable(self, ctx: Context, state: str):
        """Enable or disable roleplay commands in this server."""
        value = state.lower()
        if value not in ("on", "off"):
            return await ctx.warn("Provide either `on` or `off`.")

        enabled = value == "on"
        await self.bot.pool.execute(
            """INSERT INTO roleplay_settings (guild_id, enabled)
               VALUES ($1, $2)
               ON CONFLICT (guild_id) DO UPDATE SET enabled = EXCLUDED.enabled""",
            ctx.guild.id,
            enabled,
        )
        self._enabled_cache[ctx.guild.id] = enabled
        await ctx.approve(f"Roleplay commands are now **{'enabled' if enabled else 'disabled'}**.")

    @roleplay.command(name="stats", example="")
    @has_permissions(administrator=True)
    async def roleplay_stats(self, ctx: Context):
        """Show the top roleplay categories used in this server."""
        rows = await self.bot.pool.fetch(
            """SELECT category, count FROM roleplay_usage
               WHERE guild_id = $1
               ORDER BY count DESC LIMIT 10""",
            ctx.guild.id,
        )
        if not rows:
            return await ctx.warn("No roleplay usage recorded yet.")

        pages: list[discord.Embed] = []
        rows = list(rows)
        for start in range(0, len(rows), 5):
            embed = discord.Embed(title="Roleplay usage", color=COLORS.neutral)
            for index, row in enumerate(rows[start : start + 5], start=start + 1):
                embed.add_field(
                    name=f"{index}. {row['category']}",
                    value=f"{row['count']} uses",
                    inline=False,
                )
            pages.append(embed)

        await ctx.paginate(pages)

    @roleplay.command(name="reload", example="")
    @has_permissions(administrator=True)
    async def roleplay_reload(self, ctx: Context):
        """Re-fetch the GIF index from GitHub."""
        await self._refresh_counts()
        await ctx.approve(
            f"{len(self.counts)} categories, {sum(self.counts.values())} GIFs loaded"
        )


async def setup(bot) -> None:
    await bot.add_cog(Roleplay(bot))
