from __future__ import annotations

import re
from typing import Optional

import discord
from discord.ext import commands
from discord.ext.commands import BucketType, cooldown
from discord.utils import escape_markdown
from loguru import logger

from base.config import COLORS
from base.context import Context
from base.managers.predicates import has_permissions
from base.managers.types import CogMeta

_REACTION_SCHEMA = """
CREATE TABLE IF NOT EXISTS reaction_triggers (
    id          BIGSERIAL PRIMARY KEY,
    guild_id    BIGINT      NOT NULL,
    trigger     TEXT        NOT NULL,
    emoji       TEXT        NOT NULL,
    author_id   BIGINT      NOT NULL,
    strict      BOOLEAN     NOT NULL DEFAULT FALSE,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (guild_id, trigger, emoji)
);
CREATE INDEX IF NOT EXISTS reaction_triggers_guild ON reaction_triggers(guild_id);
CREATE INDEX IF NOT EXISTS reaction_triggers_lower ON reaction_triggers(guild_id, LOWER(trigger));

CREATE TABLE IF NOT EXISTS reaction_channels (
    guild_id   BIGINT NOT NULL,
    channel_id BIGINT NOT NULL,
    emoji      TEXT   NOT NULL,
    PRIMARY KEY (guild_id, channel_id, emoji)
);
"""


class Reaction(CogMeta):
    __cog_name__ = "Reaction"

    def __init__(self, bot) -> None:
        super().__init__(bot)
        self._trigger_cache: dict[int, tuple[dict, ...]] = {}
        self._channel_cache: dict[tuple[int, int], tuple[str, ...]] = {}

    async def cog_load(self) -> None:
        await self.bot.pool.execute(_REACTION_SCHEMA)
        triggers = await self.bot.pool.fetch(
            "SELECT guild_id, trigger, emoji, strict FROM reaction_triggers"
        )
        grouped: dict[int, list[dict]] = {}
        for row in triggers:
            grouped.setdefault(row["guild_id"], []).append(
                {"trigger": row["trigger"], "emoji": row["emoji"], "strict": row["strict"]}
            )
        self._trigger_cache = {gid: tuple(rows) for gid, rows in grouped.items()}
        channels = await self.bot.pool.fetch(
            "SELECT guild_id, channel_id, emoji FROM reaction_channels"
        )
        grouped_channels: dict[tuple[int, int], list[str]] = {}
        for row in channels:
            grouped_channels.setdefault((row["guild_id"], row["channel_id"]), []).append(row["emoji"])
        self._channel_cache = {key: tuple(emojis) for key, emojis in grouped_channels.items()}
        await super().cog_load()

    async def cog_unload(self) -> None:
        await super().cog_unload()

    async def _reload_guild(self, guild_id: int) -> None:
        triggers = await self.bot.pool.fetch(
            "SELECT trigger, emoji, strict FROM reaction_triggers WHERE guild_id = $1", guild_id
        )
        self._trigger_cache[guild_id] = tuple(dict(t) for t in triggers)
        rows = await self.bot.pool.fetch(
            "SELECT channel_id, emoji FROM reaction_channels WHERE guild_id = $1", guild_id
        )
        grouped: dict[tuple[int, int], list[str]] = {}
        for r in rows:
            grouped.setdefault((guild_id, r["channel_id"]), []).append(r["emoji"])
        for key in list(self._channel_cache):
            if key[0] == guild_id:
                del self._channel_cache[key]
        for key, emojis in grouped.items():
            self._channel_cache[key] = tuple(emojis)

    async def _validate_emoji(self, ctx: Context, value: str) -> Optional[str]:
        parsed = discord.PartialEmoji.from_str(value)
        react_with = parsed if parsed and parsed.id else value
        try:
            await ctx.message.add_reaction(react_with)
        except discord.HTTPException:
            return None
        try:
            await ctx.message.remove_reaction(react_with, ctx.bot.user)
        except discord.HTTPException:
            pass
        return value

    def _has_bot_reacted(self, message: discord.Message, emoji_str: str) -> bool:
        for r in message.reactions:
            if str(r.emoji) == emoji_str and r.me:
                return True
        return False

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if message.author.bot:
            return
        if message.guild is None:
            return
        channel_emojis = self._channel_cache.get((message.guild.id, message.channel.id), ())
        for emoji in channel_emojis[:3]:
            if self._has_bot_reacted(message, emoji):
                continue
            try:
                await message.add_reaction(emoji)
            except discord.HTTPException:
                logger.debug("auto-react failed on {}", message.id)
        triggers = self._trigger_cache.get(message.guild.id, ())
        if not triggers:
            return
        lower = message.content.lower()
        already_reacted = 0
        for row in triggers:
            if already_reacted >= 4:
                break
            if self._has_bot_reacted(message, row["emoji"]):
                continue
            if row["strict"]:
                if not re.search(rf"\b{re.escape(row['trigger'])}\b", lower):
                    continue
            elif row["trigger"] not in lower:
                continue
            try:
                await message.add_reaction(row["emoji"])
                already_reacted += 1
            except discord.HTTPException:
                logger.debug("keyword react failed on {} for {!r}", message.id, row["trigger"])

    @commands.group(
        name="reaction", aliases=["reacts"],
        invoke_without_command=True,
        example="<link> 👍",
        description="Keyword-triggered and channel-wide auto-reactions",
    )
    @cooldown(3, 10, BucketType.user)
    async def reaction(self, ctx: Context, messagelink: Optional[discord.Message] = None, emoji: Optional[str] = None) -> None:
        """Keyword-triggered and channel-wide auto-reactions"""
        if messagelink is not None and emoji is not None:
            return await self._react_to_message(ctx, messagelink, emoji)
        embed = discord.Embed(
            color=COLORS.neutral,
            title="Reaction triggers",
            description=(
                "Add a keyword: `,reaction add 👍 hello`\n"
                "Strict (whole word): `,reaction strict add 👍 hello`\n"
                "React to a message: `,reaction <link> 👍`\n"
                "Auto-react in channel: `,reaction messages #general 👍 🎉`\n\n"
                "For **reaction roles**, use `,reactionrole`."
            ),
        )
        await ctx.send(embed=embed)

    async def _react_to_message(self, ctx: Context, messagelink: discord.Message, emoji: str) -> None:
        if ctx.guild is None:
            return await ctx.warn("Only in servers.")
        is_owner = ctx.author.id in getattr(ctx.bot, "owner_ids", set())
        if not is_owner and not ctx.author.guild_permissions.manage_messages:
            return await ctx.deny("You need the **Manage Messages** permission to do that.")
        if messagelink.guild is None or messagelink.guild.id != ctx.guild.id:
            return await ctx.warn("The message must be in **this server**.")
        validated = await self._validate_emoji(ctx, emoji)
        if validated is None:
            return await ctx.warn(f"`{emoji}` is not a valid emoji.")
        try:
            await messagelink.add_reaction(validated)
        except discord.HTTPException:
            return await ctx.warn("I couldn't **react** to that message.")
        await ctx.approve(f"**Reacted** with {validated}.")

    async def _add_trigger(self, ctx: Context, emoji: str, trigger: str, strict: bool) -> None:
        if ctx.guild is None:
            return await ctx.warn("Only in servers.")
        validated = await self._validate_emoji(ctx, emoji)
        if validated is None:
            return await ctx.warn(f"`{emoji}` is not a valid emoji.")
        if trigger != trigger.strip():
            return await ctx.warn("The keyword cannot have **leading** or **trailing** whitespace.")
        trigger = trigger.strip()
        if not 2 <= len(trigger) <= 50:
            return await ctx.warn("The keyword must be between **2** and **50** characters.")
        count = await self.bot.pool.fetchval(
            "SELECT COUNT(*) FROM reaction_triggers WHERE guild_id = $1", ctx.guild.id
        )
        if count >= 100:
            return await ctx.warn("This server has reached the **100-trigger** limit.")
        row = await self.bot.pool.fetchrow(
            "INSERT INTO reaction_triggers (guild_id, trigger, emoji, author_id, strict) "
            "VALUES ($1, $2, $3, $4, $5) "
            "ON CONFLICT (guild_id, trigger, emoji) DO NOTHING RETURNING id",
            ctx.guild.id, trigger.lower(), validated, ctx.author.id, strict,
        )
        if row is None:
            return await ctx.warn(f"**{validated}** for keyword `{trigger}` already exists.")
        await self._reload_guild(ctx.guild.id)
        footer = " (whole word only)" if strict else ""
        await ctx.approve(f"Added **{validated}** for keyword `{trigger}`.{footer}")

    @reaction.command(
        name="add",
        example="👍 hello",
        description="Add a keyword that auto-reacts",
    )
    @has_permissions(manage_emojis_and_stickers=True)
    @cooldown(3, 10, BucketType.user)
    async def reaction_add(self, ctx: Context, emoji: str, *, trigger: str) -> None:
        """Add a keyword that auto-reacts"""
        await self._add_trigger(ctx, emoji, trigger, False)

    @reaction.command(
        name="remove",
        example="👍 hello",
        description="Remove one keyword reaction",
    )
    @has_permissions(manage_emojis_and_stickers=True)
    @cooldown(3, 10, BucketType.user)
    async def reaction_remove(self, ctx: Context, emoji: str, *, trigger: str) -> None:
        """Remove one keyword reaction"""
        if ctx.guild is None:
            return await ctx.warn("Only in servers.")
        status = await self.bot.pool.execute(
            "DELETE FROM reaction_triggers WHERE guild_id = $1 AND LOWER(trigger) = LOWER($2) AND emoji = $3",
            ctx.guild.id, trigger.strip(), emoji,
        )
        if status.endswith(" 0"):
            return await ctx.warn(f"No **{emoji}** trigger found for keyword `{trigger}`.")
        await self._reload_guild(ctx.guild.id)
        await ctx.approve(f"**Removed** the trigger for keyword `{trigger}`.")

    @reaction.command(
        name="deleteall",
        example="hello",
        description="Remove all reactions for a keyword",
    )
    @has_permissions(manage_emojis_and_stickers=True)
    @cooldown(3, 10, BucketType.user)
    async def reaction_deleteall(self, ctx: Context, *, trigger: str) -> None:
        """Remove all reactions for a keyword"""
        if ctx.guild is None:
            return await ctx.warn("Only in servers.")
        rows = await self.bot.pool.fetch(
            "DELETE FROM reaction_triggers WHERE guild_id = $1 AND LOWER(trigger) = LOWER($2) RETURNING id",
            ctx.guild.id, trigger.strip(),
        )
        if not rows:
            return await ctx.warn(f"No triggers found for keyword `{trigger}`.")
        await self._reload_guild(ctx.guild.id)
        await ctx.approve(f"**Removed** {len(rows)} trigger(s) for keyword `{trigger}`.")

    @reaction.command(
        name="clear",
        example="",
        description="Remove all keyword triggers in this server",
    )
    @has_permissions(manage_emojis_and_stickers=True)
    @cooldown(3, 10, BucketType.user)
    async def reaction_clear(self, ctx: Context) -> None:
        """Remove all keyword triggers in this server"""
        if ctx.guild is None:
            return await ctx.warn("Only in servers.")
        count = await self.bot.pool.fetchval(
            "SELECT COUNT(*) FROM reaction_triggers WHERE guild_id = $1", ctx.guild.id
        )
        if not count:
            return await ctx.warn("There are no **triggers** in this server.")

        class ConfirmView(discord.ui.View):
            def __init__(self, author_id: int) -> None:
                super().__init__(timeout=60)
                self.author_id = author_id
                self.confirmed = False

            async def interaction_check(self, interaction: discord.Interaction) -> bool:
                if interaction.user.id != self.author_id:
                    await interaction.response.send_message("You cannot confirm this action.", ephemeral=True)
                    return False
                return True

            @discord.ui.button(label="Yes", style=discord.ButtonStyle.green)
            async def yes(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
                self.confirmed = True
                await interaction.response.edit_message(view=self)
                self.stop()

            @discord.ui.button(label="No", style=discord.ButtonStyle.red)
            async def no(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
                await interaction.response.edit_message(
                    embed=discord.Embed(color=COLORS.neutral, description="Cancelled."),
                    view=None,
                )
                self.stop()

        view = ConfirmView(ctx.author.id)
        message = await ctx.send(
            embed=discord.Embed(
                color=COLORS.neutral,
                description=f"This will delete **ALL ({count}) trigger(s)** in this server. Are you sure?",
            ),
            view=view,
        )
        await view.wait()
        if not view.confirmed:
            return
        try:
            await message.edit(view=None)
        except discord.HTTPException:
            pass
        rows = await self.bot.pool.fetch(
            "DELETE FROM reaction_triggers WHERE guild_id = $1 RETURNING id", ctx.guild.id
        )
        await self._reload_guild(ctx.guild.id)
        await ctx.approve(f"**Cleared** {len(rows)} trigger(s) in this server.")

    @reaction.command(
        name="list",
        example="",
        description="List all keyword triggers in this server",
    )
    @has_permissions(manage_emojis_and_stickers=True)
    @cooldown(3, 10, BucketType.user)
    async def reaction_list(self, ctx: Context) -> None:
        """List all keyword triggers in this server"""
        if ctx.guild is None:
            return await ctx.warn("Only in servers.")
        rows = await self.bot.pool.fetch(
            "SELECT trigger, emoji, strict FROM reaction_triggers WHERE guild_id = $1 ORDER BY LOWER(trigger)",
            ctx.guild.id,
        )
        if not rows:
            return await ctx.warn("There are no **triggers** in this server.")
        lines = [
            f"`{escape_markdown(r['trigger'])}` → {r['emoji']} " + ("*(strict)*" if r["strict"] else "")
            for r in rows
        ]
        embeds = []
        for i in range(0, len(lines), 15):
            embeds.append(
                discord.Embed(
                    title="Reaction triggers", description="\n".join(lines[i : i + 15]), color=COLORS.neutral,
                ).set_footer(text=f"Page {i // 15 + 1}/{-(-len(lines) // 15)} · {len(lines)} total")
            )
        await ctx.paginate(embeds)

    @reaction.command(
        name="owner",
        example="hello",
        description="Show who created a keyword trigger",
    )
    @has_permissions(manage_emojis_and_stickers=True)
    @cooldown(3, 10, BucketType.user)
    async def reaction_owner(self, ctx: Context, *, trigger: str) -> None:
        """Show who created a keyword trigger"""
        if ctx.guild is None:
            return await ctx.warn("Only in servers.")
        row = await self.bot.pool.fetchrow(
            "SELECT author_id, trigger, created_at FROM reaction_triggers "
            "WHERE guild_id = $1 AND LOWER(trigger) = LOWER($2) "
            "ORDER BY trigger, created_at LIMIT 1",
            ctx.guild.id, trigger.strip(),
        )
        if not row:
            return await ctx.warn(f"No triggers found for keyword `{trigger}`.")
        member = ctx.guild.get_member(row["author_id"])
        creator = member.mention if member else f"<@{row['author_id']}>"
        await ctx.embed(
            title=f"Trigger owner: `{escape_markdown(row['trigger'])}`",
            description=f"Created by {creator}",
            color=COLORS.neutral,
            timestamp=row["created_at"],
        )

    @reaction.group(
        name="strict",
        example="add 👍 hello",
        description="Manage whole-word keyword triggers",
    )
    @has_permissions(manage_emojis_and_stickers=True)
    @cooldown(3, 10, BucketType.user)
    async def reaction_strict(self, ctx: Context) -> None:
        """Manage whole-word keyword triggers"""
        return await ctx.send_help(ctx.command)

    @reaction_strict.command(
        name="add",
        example="👍 hello",
        description="Add a whole-word keyword that auto-reacts",
    )
    @has_permissions(manage_emojis_and_stickers=True)
    @cooldown(3, 10, BucketType.user)
    async def reaction_strict_add(self, ctx: Context, emoji: str, *, trigger: str) -> None:
        """Add a whole-word keyword that auto-reacts"""
        await self._add_trigger(ctx, emoji, trigger, True)

    @reaction.group(
        name="messages",
        invoke_without_command=True,
        example="#general 👍 🎉",
        description="Auto-react to every message in a channel",
    )
    @has_permissions(manage_emojis_and_stickers=True)
    @cooldown(3, 10, BucketType.user)
    async def reaction_messages(self, ctx: Context, channel: Optional[discord.TextChannel] = None, *emojis: str) -> None:
        """Auto-react to every message in a channel"""
        if ctx.guild is None:
            return await ctx.warn("Only in servers.")
        if channel is None:
            return await ctx.send_help(ctx.command)
        if len(emojis) > 3:
            return await ctx.warn("Max **3** emojis per channel.")
        validated = []
        for value in emojis:
            result = await self._validate_emoji(ctx, value)
            if result is None:
                return await ctx.warn(f"`{value}` is not a valid emoji.")
            validated.append(result)
        await self.bot.pool.execute(
            "DELETE FROM reaction_channels WHERE guild_id = $1 AND channel_id = $2",
            ctx.guild.id, channel.id,
        )
        for emoji_value in validated:
            await self.bot.pool.execute(
                "INSERT INTO reaction_channels (guild_id, channel_id, emoji) VALUES ($1, $2, $3) "
                "ON CONFLICT DO NOTHING",
                ctx.guild.id, channel.id, emoji_value,
            )
        await self._reload_guild(ctx.guild.id)
        await ctx.approve(f"**Auto-reacts** set for {channel.mention}: {' '.join(validated)}.")

    @reaction_messages.command(
        name="list",
        example="",
        description="List all auto-react channels",
    )
    @has_permissions(manage_emojis_and_stickers=True)
    @cooldown(3, 10, BucketType.user)
    async def reaction_messages_list(self, ctx: Context) -> None:
        """List all auto-react channels"""
        if ctx.guild is None:
            return await ctx.warn("Only in servers.")
        rows = await self.bot.pool.fetch(
            "SELECT channel_id, emoji FROM reaction_channels WHERE guild_id = $1 ORDER BY channel_id",
            ctx.guild.id,
        )
        if not rows:
            return await ctx.warn("There are no **auto-react channels** in this server.")
        grouped: dict[int, list[str]] = {}
        for r in rows:
            grouped.setdefault(r["channel_id"], []).append(r["emoji"])
        lines = []
        for channel_id, emojis in grouped.items():
            channel = ctx.guild.get_channel(channel_id)
            mention = channel.mention if channel else f"#{channel_id} (deleted)"
            lines.append(f"{mention} → {' '.join(emojis)}")
        embeds = []
        for i in range(0, len(lines), 10):
            embeds.append(
                discord.Embed(
                    title="Auto-react channels", description="\n".join(lines[i : i + 10]), color=COLORS.neutral,
                ).set_footer(text=f"Page {i // 10 + 1}/{-(-len(lines) // 10)} · {len(lines)} total")
            )
        await ctx.paginate(embeds)

    @reaction_messages.command(
        name="remove",
        example="#general",
        description="Clear a channel's auto-reacts",
    )
    @has_permissions(manage_emojis_and_stickers=True)
    @cooldown(3, 10, BucketType.user)
    async def reaction_messages_remove(self, ctx: Context, channel: discord.TextChannel) -> None:
        """Clear a channel's auto-reacts"""
        if ctx.guild is None:
            return await ctx.warn("Only in servers.")
        rows = await self.bot.pool.fetch(
            "DELETE FROM reaction_channels WHERE guild_id = $1 AND channel_id = $2 RETURNING emoji",
            ctx.guild.id, channel.id,
        )
        if not rows:
            return await ctx.warn(f"{channel.mention} has no **auto-reacts**.")
        await self._reload_guild(ctx.guild.id)
        await ctx.approve(f"**Removed** auto-reacts for {channel.mention}.")


async def setup(bot) -> None:
    await bot.add_cog(Reaction(bot))
