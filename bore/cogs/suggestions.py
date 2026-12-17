from __future__ import annotations

import asyncio
from typing import Optional

import discord
from discord.ext import commands
from discord.ext.commands import BucketType, cooldown
from discord.utils import escape_markdown, format_dt
from loguru import logger

from base.config import COLORS
from base.context import Context
from base.managers.predicates import has_permissions
from base.managers.types import CogMeta

_SUGGESTIONS_SCHEMA = """
CREATE TABLE IF NOT EXISTS suggestion_config (
    guild_id          BIGINT PRIMARY KEY,
    channel_id        BIGINT,
    review_channel_id BIGINT,
    upvote_emoji      TEXT        NOT NULL DEFAULT '👍',
    downvote_emoji    TEXT        NOT NULL DEFAULT '👎',
    threads_enabled   BOOLEAN     NOT NULL DEFAULT FALSE,
    review_enabled    BOOLEAN     NOT NULL DEFAULT FALSE,
    enabled           BOOLEAN     NOT NULL DEFAULT TRUE,
    updated_at        TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS suggestions (
    id                BIGSERIAL PRIMARY KEY,
    guild_id          BIGINT      NOT NULL,
    user_id           BIGINT      NOT NULL,
    channel_id        BIGINT,
    message_id        BIGINT      UNIQUE,
    review_message_id BIGINT      UNIQUE,
    thread_id         BIGINT,
    content           TEXT        NOT NULL,
    status            TEXT        NOT NULL DEFAULT 'pending',
    response          TEXT,
    upvotes           INT         NOT NULL DEFAULT 0,
    downvotes         INT         NOT NULL DEFAULT 0,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at        TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS suggestions_guild     ON suggestions(guild_id);
CREATE INDEX IF NOT EXISTS suggestions_user      ON suggestions(user_id);
CREATE INDEX IF NOT EXISTS suggestions_guild_st  ON suggestions(guild_id, status);
CREATE INDEX IF NOT EXISTS suggestions_msg       ON suggestions(message_id);
CREATE INDEX IF NOT EXISTS suggestions_reviewmsg ON suggestions(review_message_id);

CREATE TABLE IF NOT EXISTS suggestion_ignores (
    guild_id    BIGINT NOT NULL,
    target_id   BIGINT NOT NULL,
    target_type TEXT   NOT NULL,  -- 'user' or 'role'
    PRIMARY KEY (guild_id, target_id, target_type)
);
"""

_STATUS_COLORS = {
    "pending": COLORS.neutral,
    "considering": 0xFFAA00,
    "in_progress": 0x00AAFF,
    "approved": COLORS.approve,
    "denied": COLORS.deny,
}
_STATUS_EMOJI = {
    "pending": "🕐",
    "considering": "🤔",
    "in_progress": "🔧",
    "approved": "✅",
    "denied": "❌",
}
_CONFIG_COLUMNS = {
    "channel_id", "review_channel_id", "upvote_emoji", "downvote_emoji",
    "threads_enabled", "review_enabled", "enabled",
}


class RejectReasonModal(discord.ui.Modal, title="Reject suggestion"):
    def __init__(self, cog: "Suggestions") -> None:
        super().__init__()
        self.cog = cog
        self.reason = discord.ui.TextInput(
            label="Reason (optional)", required=False, max_length=500,
            style=discord.TextStyle.paragraph,
        )
        self.add_item(self.reason)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        reason = str(self.reason.value).strip() if self.reason.value else ""
        await self.cog._do_reject(interaction, reason or None)


class ReviewView(discord.ui.View):
    def __init__(self, cog: "Suggestions") -> None:
        super().__init__(timeout=None)
        self.cog = cog
        approve = discord.ui.Button(
            label="Publish", style=discord.ButtonStyle.success, custom_id="suggest:approve"
        )
        approve.callback = self._on_approve
        self.add_item(approve)
        reject = discord.ui.Button(
            label="Reject", style=discord.ButtonStyle.danger, custom_id="suggest:reject"
        )
        reject.callback = self._on_reject
        self.add_item(reject)

    async def _on_approve(self, interaction: discord.Interaction) -> None:
        await self.cog._do_approve(interaction)

    async def _on_reject(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(RejectReasonModal(self.cog))


class Suggestions(CogMeta):
    __cog_name__ = "Suggestions"

    def __init__(self, bot) -> None:
        super().__init__(bot)
        self._vote_locks: dict[int, asyncio.Lock] = {}

    async def cog_load(self) -> None:
        await self.bot.pool.execute(_SUGGESTIONS_SCHEMA)
        self.bot.add_view(ReviewView(self))
        await super().cog_load()

    async def cog_unload(self) -> None:
        await super().cog_unload()

    # --------------------------------------------------------------- helpers #

    async def _get_config(self, guild_id: int) -> Optional[dict]:
        row = await self.bot.pool.fetchrow(
            "SELECT * FROM suggestion_config WHERE guild_id = $1", guild_id
        )
        return dict(row) if row else None

    async def _upsert_config(self, guild_id: int, **fields) -> dict:
        """INSERT ... ON CONFLICT DO UPDATE. Keys must be in _CONFIG_COLUMNS."""
        unknown = set(fields) - _CONFIG_COLUMNS
        if unknown:
            raise ValueError(f"bad config columns: {unknown}")
        cols = ["guild_id", *fields]
        placeholders = [f"${i + 1}" for i in range(len(cols))]
        updates = ", ".join(f"{c} = EXCLUDED.{c}" for c in fields)
        row = await self.bot.pool.fetchrow(
            f"INSERT INTO suggestion_config ({', '.join(cols)}) VALUES ({', '.join(placeholders)}) "
            f"ON CONFLICT (guild_id) DO UPDATE SET {updates}, updated_at = NOW() RETURNING *",
            guild_id, *fields.values(),
        )
        return dict(row)

    async def _toggle_config(self, guild_id: int, column: str) -> dict:
        if column not in _CONFIG_COLUMNS:
            raise ValueError(f"bad config column: {column}")
        row = await self.bot.pool.fetchrow(
            f"INSERT INTO suggestion_config (guild_id) VALUES ($1) "
            f"ON CONFLICT (guild_id) DO UPDATE SET {column} = NOT suggestion_config.{column}, "
            f"updated_at = NOW() RETURNING *",
            guild_id,
        )
        return dict(row)

    def _submitter(self, guild: Optional[discord.Guild], sug: dict) -> tuple[str, Optional[str]]:
        """(display name, avatar url or None) without hitting the API."""
        member = guild.get_member(sug["user_id"]) if guild else None
        if member:
            return member.display_name, member.display_avatar.url
        return f"<@{sug['user_id']}>", None

    def _render_embed(self, sug: dict, config: dict, mode: str, guild: Optional[discord.Guild] = None) -> discord.Embed:
        name, avatar = self._submitter(guild, sug)
        status = sug.get("status") or "pending"
        emoji = _STATUS_EMOJI.get(status, "🕐")
        embed = discord.Embed(
            title=f"Suggestion #{sug['id']}",
            color=COLORS.neutral if mode == "review" else _STATUS_COLORS.get(status, COLORS.neutral),
            description=escape_markdown(sug["content"]),
            timestamp=sug.get("created_at"),
        )
        embed.set_author(name=name, icon_url=avatar)
        if mode == "public":
            embed.add_field(name="Status", value=f"{emoji} {status.title().replace('_', ' ')}", inline=True)
            embed.add_field(
                name="Votes",
                value=f"👍 {sug.get('upvotes', 0)} · 👎 {sug.get('downvotes', 0)} "
                      f"(net {sug.get('upvotes', 0) - sug.get('downvotes', 0)})",
                inline=True,
            )
            if sug.get("response"):
                embed.add_field(name="Response", value=str(sug["response"])[:1000], inline=False)
            # Footers render neither markdown nor <t:...> timestamps, so
            # keep it plain text; embed.timestamp above shows the real
            # Discord timestamp.
            plain_name = name.translate(str.maketrans("", "", "*_~`"))
            created = sug.get("created_at")
            stamp = created.strftime("%Y-%m-%d %H:%M UTC") if hasattr(created, "strftime") else ""
            embed.set_footer(text=f"Submitted by {plain_name}" + (f" · {stamp}" if stamp else ""))
        else:
            embed.set_footer(text=f"Review queue · Suggestion #{sug['id']}")
        return embed

    async def _add_vote_reactions(self, message: discord.Message, config: dict) -> None:
        for emoji in (config.get("upvote_emoji") or "👍", config.get("downvote_emoji") or "👎"):
            try:
                await message.add_reaction(emoji)
            except discord.HTTPException as exc:
                logger.warning("suggestions: could not add reaction {} ({}): {}", emoji, message.id, exc)

    async def _maybe_create_thread(self, message: discord.Message, sug: dict, config: dict) -> Optional[int]:
        if not config.get("threads_enabled"):
            return None
        try:
            thread = await message.create_thread(
                name=(sug["content"][:100].strip() or f"Suggestion #{sug['id']}"),
                auto_archive_duration=10080,
            )
            return thread.id
        except discord.HTTPException as exc:
            logger.warning("suggestions: thread creation failed for #{}: {}", sug["id"], exc)
            return None

    async def _post_public(self, sug: dict, config: dict, guild: discord.Guild) -> Optional[discord.Message]:
        """Post the public embed + reactions + thread; update the row."""
        channel = guild.get_channel(config["channel_id"]) if config.get("channel_id") else None
        if not isinstance(channel, discord.TextChannel):
            return None
        embed = self._render_embed(sug, config, "public", guild)
        message = await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
        await self._add_vote_reactions(message, config)
        thread_id = await self._maybe_create_thread(message, sug, config)
        await self.bot.pool.execute(
            "UPDATE suggestions SET channel_id = $1, message_id = $2, thread_id = $3 WHERE id = $4",
            channel.id, message.id, thread_id, sug["id"],
        )
        return message

    async def _dm_user(self, user_id: int, text: str) -> None:
        try:
            user = self.bot.get_user(user_id) or await self.bot.fetch_user(user_id)
            await user.send(text)
        except Exception as exc:
            logger.debug("suggestions: DM to {} failed: {}", user_id, exc)

    async def _validate_channel(self, ctx: Context, channel: discord.abc.GuildChannel, label: str = "channel") -> bool:
        if not isinstance(channel, discord.TextChannel):
            await ctx.warn(f"#{channel.name if hasattr(channel, 'name') else channel} isn't a text channel.")
            return False
        perms = channel.permissions_for(ctx.guild.me) if ctx.guild else None
        if perms and not (perms.send_messages and perms.embed_links):
            await ctx.warn(f"I can't send messages or embed links in {channel.mention}.")
            return False
        return True

    # ------------------------------------------------------------ submit #

    @commands.command(
        name="suggest", aliases=["idea"],
        example="Add a Minecraft integration",
        description="Submit a suggestion to the server staff",
    )
    @cooldown(1, 300, BucketType.user)
    async def suggest(self, ctx: Context, *, text: str) -> None:
        """Submit a suggestion to the server staff"""
        if ctx.guild is None:
            return await ctx.warn("Only in servers.")
        config = await self._get_config(ctx.guild.id)
        if not config or not config.get("channel_id"):
            return await ctx.warn("Suggestions aren't configured yet. Ask an admin to run `,suggestion set <channel>`.")
        if not config.get("enabled", True):
            return await ctx.warn("Suggestions are currently disabled.")
        text = text.strip()
        if len(text) < 10:
            return await ctx.warn("Suggestion must be at least 10 characters.")
        if len(text) > 2000:
            return await ctx.warn("Suggestion must be under 2000 characters.")
        ignores = await self.bot.pool.fetch(
            "SELECT target_id, target_type FROM suggestion_ignores WHERE guild_id = $1", ctx.guild.id
        )
        ignored_users = {r["target_id"] for r in ignores if r["target_type"] == "user"}
        ignored_roles = {r["target_id"] for r in ignores if r["target_type"] == "role"}
        if ctx.author.id in ignored_users or {r.id for r in ctx.author.roles} & ignored_roles:
            return await ctx.warn("You aren't allowed to submit suggestions here.")
        open_count = await self.bot.pool.fetchval(
            "SELECT COUNT(*) FROM suggestions WHERE guild_id = $1 AND user_id = $2 "
            "AND status IN ('pending', 'considering', 'in_progress')",
            ctx.guild.id, ctx.author.id,
        )
        if open_count >= 3:
            return await ctx.warn("You already have 3 open suggestions. Wait for one to be resolved.")
        await self._submit_suggestion(ctx, config, text)

    async def _submit_suggestion(self, ctx: Context, config: dict, text: str) -> None:
        row = await self.bot.pool.fetchrow(
            "INSERT INTO suggestions (guild_id, user_id, content, status) "
            "VALUES ($1, $2, $3, 'pending') RETURNING *",
            ctx.guild.id, ctx.author.id, text,
        )
        sug = dict(row)
        if config.get("review_enabled") and config.get("review_channel_id"):
            channel = ctx.guild.get_channel(config["review_channel_id"])
            if not isinstance(channel, discord.TextChannel):
                await self.bot.pool.execute("DELETE FROM suggestions WHERE id = $1", sug["id"])
                return await ctx.warn("Review channel no longer exists. Ask an admin to fix it.")
            embed = self._render_embed(sug, config, "review", ctx.guild)
            message = await channel.send(
                embed=embed, view=ReviewView(self),
                allowed_mentions=discord.AllowedMentions.none(),
            )
            await self.bot.pool.execute(
                "UPDATE suggestions SET review_message_id = $1 WHERE id = $2", message.id, sug["id"]
            )
            await ctx.approve("Your suggestion is awaiting staff review.")
            return
        message = await self._post_public(sug, config, ctx.guild)
        if message is None:
            await self.bot.pool.execute("DELETE FROM suggestions WHERE id = $1", sug["id"])
            return await ctx.warn("Suggestion channel no longer exists. Ask an admin to fix it.")
        await ctx.approve(f"Suggestion #{sug['id']} posted in {message.channel.mention}.")

    # ------------------------------------------------------- review view #

    async def _do_approve(self, interaction: discord.Interaction) -> None:
        guild = interaction.guild
        row = await self.bot.pool.fetchrow(
            "SELECT * FROM suggestions WHERE review_message_id = $1", interaction.message.id
        )
        if not row:
            await interaction.response.send_message("This suggestion was already processed.", ephemeral=True)
            return
        sug = dict(row)
        config = await self._get_config(guild.id) if guild else None
        if not config or not config.get("channel_id"):
            await interaction.response.send_message("Public channel is no longer configured.", ephemeral=True)
            return
        message = await self._post_public(sug, config, guild)
        if message is None:
            await interaction.response.send_message("Public channel no longer exists.", ephemeral=True)
            return
        await self.bot.pool.execute(
            "UPDATE suggestions SET review_message_id = NULL WHERE id = $1", sug["id"]
        )
        try:
            await interaction.message.delete()
        except discord.HTTPException as exc:
            logger.warning("suggestions: could not delete review message {}: {}", interaction.message.id, exc)
        await self._dm_user(sug["user_id"], f"Your suggestion #{sug['id']} was published! {message.jump_url}")
        await interaction.response.send_message(f"Suggestion #{sug['id']} published.", ephemeral=True)

    async def _do_reject(self, interaction: discord.Interaction, reason: Optional[str]) -> None:
        row = await self.bot.pool.fetchrow(
            "SELECT * FROM suggestions WHERE review_message_id = $1", interaction.message.id
        )
        if not row:
            await interaction.response.send_message("This suggestion was already processed.", ephemeral=True)
            return
        sug = dict(row)
        await self.bot.pool.execute(
            "UPDATE suggestions SET status = 'denied', response = $1, review_message_id = NULL, "
            "updated_at = NOW() WHERE id = $2",
            reason, sug["id"],
        )
        try:
            await interaction.message.delete()
        except discord.HTTPException as exc:
            logger.warning("suggestions: could not delete review message {}: {}", interaction.message.id, exc)
        text = f"Your suggestion #{sug['id']} was rejected."
        if reason:
            text += f"\nReason: {reason}"
        await self._dm_user(sug["user_id"], text)
        await interaction.response.send_message(f"Suggestion #{sug['id']} rejected.", ephemeral=True)

    # ------------------------------------------------------------- group #

    @commands.group(
        name="suggestion", aliases=["suggestions"],
        invoke_without_command=True,
        example="config", description="Manage suggestions",
    )
    async def suggestion(self, ctx: Context) -> None:
        """Manage suggestions"""
        await ctx.send_help(ctx.command)

    @suggestion.command(
        name="config", example="",
        description="View the suggestions configuration",
    )
    @has_permissions(manage_guild=True)
    @cooldown(1, 5, BucketType.user)
    async def suggestion_config(self, ctx: Context) -> None:
        """View the suggestions configuration"""
        if ctx.guild is None:
            return await ctx.warn("Only in servers.")
        config = await self._get_config(ctx.guild.id) or {}
        counts = await self.bot.pool.fetchrow(
            "SELECT COUNT(*) FILTER (WHERE status = 'pending') AS pending, "
            "COUNT(*) FILTER (WHERE message_id IS NOT NULL) AS posted, "
            "COUNT(*) FILTER (WHERE status = 'approved') AS approved, "
            "COUNT(*) FILTER (WHERE status = 'denied') AS denied "
            "FROM suggestions WHERE guild_id = $1",
            ctx.guild.id,
        )

        def ch(cid: Optional[int]) -> str:
            channel = ctx.guild.get_channel(cid) if cid else None
            return channel.mention if channel else ("Not set" if not cid else f"#{cid} (deleted)")

        await ctx.embed(
            title="Suggestions config",
            color=COLORS.neutral,
            fields=[
                {"name": "Channel", "value": ch(config.get("channel_id")), "inline": True},
                {"name": "Review channel", "value": ch(config.get("review_channel_id")), "inline": True},
                {"name": "Review enabled", "value": "Yes" if config.get("review_enabled") else "No", "inline": True},
                {"name": "Threads", "value": "Yes" if config.get("threads_enabled") else "No", "inline": True},
                {"name": "Up emoji", "value": str(config.get("upvote_emoji") or "👍"), "inline": True},
                {"name": "Down emoji", "value": str(config.get("downvote_emoji") or "👎"), "inline": True},
                {"name": "System enabled", "value": "Yes" if config.get("enabled", True) else "No", "inline": True},
                {"name": "Pending", "value": str(counts["pending"] or 0), "inline": True},
                {"name": "Posted", "value": str(counts["posted"] or 0), "inline": True},
                {"name": "Approved", "value": str(counts["approved"] or 0), "inline": True},
                {"name": "Denied", "value": str(counts["denied"] or 0), "inline": True},
            ],
            footer={"text": "Run ,suggestion set <channel> to configure."},
        )

    @suggestion.command(
        name="set", example="#suggestions",
        description="Set the public suggestions channel",
    )
    @has_permissions(manage_guild=True)
    @cooldown(1, 5, BucketType.user)
    async def suggestion_set(self, ctx: Context, channel: discord.TextChannel) -> None:
        """Set the public suggestions channel"""
        if ctx.guild is None:
            return await ctx.warn("Only in servers.")
        if not await self._validate_channel(ctx, channel):
            return
        await self._upsert_config(ctx.guild.id, channel_id=channel.id)
        await ctx.approve(f"Suggestions will be posted in {channel.mention}.")

    @suggestion.group(
        name="review", invoke_without_command=True,
        example="on", description="Manage review mode",
    )
    @has_permissions(manage_guild=True)
    @cooldown(1, 5, BucketType.user)
    async def suggestion_review(self, ctx: Context) -> None:
        """View the review mode state"""
        if ctx.guild is None:
            return await ctx.warn("Only in servers.")
        config = await self._get_config(ctx.guild.id) or {}
        channel = ctx.guild.get_channel(config["review_channel_id"]) if config.get("review_channel_id") else None
        await ctx.embed(
            title="Review mode",
            description=f"Review mode is **{'enabled' if config.get('review_enabled') else 'disabled'}**.\n"
                        f"Review channel: {channel.mention if channel else 'Not set'}",
            color=COLORS.neutral,
            footer={"text": "Run ,suggestion review on/off/channel to change."},
        )

    @suggestion_review.command(
        name="on", example="",
        description="Enable review mode",
    )
    @has_permissions(manage_guild=True)
    @cooldown(1, 5, BucketType.user)
    async def suggestion_review_on(self, ctx: Context) -> None:
        """Enable review mode"""
        if ctx.guild is None:
            return await ctx.warn("Only in servers.")
        config = await self._upsert_config(ctx.guild.id, review_enabled=True)
        if not config.get("review_channel_id"):
            return await ctx.warn(
                "Review mode enabled, but no review channel is set. Run "
                "`,suggestion review channel <channel>` before this works."
            )
        await ctx.approve("Review mode **enabled**.")

    @suggestion_review.command(
        name="off", example="",
        description="Disable review mode",
    )
    @has_permissions(manage_guild=True)
    @cooldown(1, 5, BucketType.user)
    async def suggestion_review_off(self, ctx: Context) -> None:
        """Disable review mode"""
        if ctx.guild is None:
            return await ctx.warn("Only in servers.")
        await self._upsert_config(ctx.guild.id, review_enabled=False)
        await ctx.approve("Review mode **disabled**.")

    @suggestion_review.command(
        name="channel", example="#review",
        description="Set the review channel",
    )
    @has_permissions(manage_guild=True)
    @cooldown(1, 5, BucketType.user)
    async def suggestion_review_channel(self, ctx: Context, channel: discord.TextChannel) -> None:
        """Set the review channel"""
        if ctx.guild is None:
            return await ctx.warn("Only in servers.")
        if not await self._validate_channel(ctx, channel):
            return
        await self._upsert_config(ctx.guild.id, review_channel_id=channel.id)
        await ctx.approve(f"Review queue channel set to {channel.mention}.")

    @suggestion.command(
        name="threads", example="",
        description="Toggle thread creation for suggestions",
    )
    @has_permissions(manage_guild=True)
    @cooldown(1, 5, BucketType.user)
    async def suggestion_threads(self, ctx: Context) -> None:
        """Toggle thread creation for suggestions"""
        if ctx.guild is None:
            return await ctx.warn("Only in servers.")
        config = await self._toggle_config(ctx.guild.id, "threads_enabled")
        await ctx.approve(
            f"Thread creation **{'enabled' if config['threads_enabled'] else 'disabled'}**. "
            "Applies to future suggestions only."
        )

    @suggestion.command(
        name="reactions", example="🔥 💩",
        description="Set the vote reactions",
    )
    @has_permissions(manage_guild=True)
    @cooldown(1, 5, BucketType.user)
    async def suggestion_reactions(self, ctx: Context, up: str, down: str) -> None:
        """Set the vote reactions"""
        if ctx.guild is None:
            return await ctx.warn("Only in servers.")
        for emoji in (up, down):
            try:
                await ctx.message.add_reaction(emoji)
            except discord.HTTPException:
                return await ctx.warn(f"{emoji} is not a valid emoji.")
        await self._upsert_config(ctx.guild.id, upvote_emoji=up, downvote_emoji=down)
        await ctx.approve(f"Vote reactions set to {up} and {down}.")

    @suggestion.command(
        name="lock", example="",
        description="Disable the suggestions system",
    )
    @has_permissions(manage_guild=True)
    @cooldown(1, 5, BucketType.user)
    async def suggestion_lock(self, ctx: Context) -> None:
        """Disable the suggestions system"""
        if ctx.guild is None:
            return await ctx.warn("Only in servers.")
        await self._upsert_config(ctx.guild.id, enabled=False)
        await ctx.approve("Suggestions are now **disabled**.")

    @suggestion.command(
        name="unlock", example="",
        description="Enable the suggestions system",
    )
    @has_permissions(manage_guild=True)
    @cooldown(1, 5, BucketType.user)
    async def suggestion_unlock(self, ctx: Context) -> None:
        """Enable the suggestions system"""
        if ctx.guild is None:
            return await ctx.warn("Only in servers.")
        await self._upsert_config(ctx.guild.id, enabled=True)
        await ctx.approve("Suggestions are now **enabled**.")

    # -------------------------------------------------------------- list #

    @suggestion.command(
        name="list", example="approved",
        description="List suggestions",
    )
    async def suggestion_list(self, ctx: Context, status: str = "public", page: int = 1) -> None:
        """List suggestions"""
        if ctx.guild is None:
            return await ctx.warn("Only in servers.")
        status = status.strip().lower()
        valid = {"public", "pending", "considering", "in_progress", "approved", "denied"}
        if status not in valid:
            return await ctx.warn(f"Unknown status `{status}`. Valid: {', '.join(sorted(valid))}.")
        if status == "pending" and not (
            ctx.author.guild_permissions.manage_messages or ctx.author.guild_permissions.administrator
        ):
            return await ctx.warn("Only staff can view the review queue.")
        page = max(1, page)
        if status == "public":
            rows = await self.bot.pool.fetch(
                "SELECT * FROM suggestions WHERE guild_id = $1 AND message_id IS NOT NULL "
                "AND status <> 'denied' ORDER BY created_at DESC", ctx.guild.id,
            )
            empty = "No suggestions posted yet."
        elif status == "pending":
            rows = await self.bot.pool.fetch(
                "SELECT * FROM suggestions WHERE guild_id = $1 AND message_id IS NULL "
                "AND review_message_id IS NOT NULL ORDER BY created_at ASC", ctx.guild.id,
            )
            empty = "No suggestions in the review queue."
        else:
            rows = await self.bot.pool.fetch(
                "SELECT * FROM suggestions WHERE guild_id = $1 AND status = $2 AND message_id IS NOT NULL "
                "ORDER BY created_at DESC", ctx.guild.id, status,
            )
            empty = f"No suggestions with status `{status}`."
        if not rows:
            return await ctx.warn(empty)
        per_page = 10
        embeds = []
        for i in range(0, len(rows), per_page):
            lines = []
            for row in rows[i:i + per_page]:
                sug = dict(row)
                jump = ""
                if sug.get("message_id") and sug.get("channel_id"):
                    jump = f"\n[jump](https://discord.com/channels/{ctx.guild.id}/{sug['channel_id']}/{sug['message_id']})"
                lines.append(
                    f"**#{sug['id']}** · {_STATUS_EMOJI.get(sug['status'], '🕐')} {sug['status'].title().replace('_', ' ')} · "
                    f"{escape_markdown(sug['content'][:80])} · 👍 {sug['upvotes']} 👎 {sug['downvotes']} · "
                    f"{format_dt(sug['created_at'], 'R')}{jump}"
                )
            embeds.append(
                discord.Embed(
                    title=f"Suggestions · {status}", description="\n".join(lines), color=COLORS.neutral,
                ).set_footer(text=f"Page {i // per_page + 1}/{-(-len(rows) // per_page)}")
            )
        await ctx.paginate(embeds)

    # ----------------------------------------------------------- status #

    async def _update_status(self, ctx: Context, sug_id: int, new_status: str, response: Optional[str] = None, clear_response: bool = False) -> None:
        row = await self.bot.pool.fetchrow(
            "SELECT * FROM suggestions WHERE guild_id = $1 AND id = $2", ctx.guild.id, sug_id
        )
        if not row:
            return await ctx.warn(f"No suggestion **#{sug_id}** in this server.")
        sug = dict(row)
        if sug.get("message_id") is None:
            return await ctx.warn("That suggestion is still in review — publish or reject it first.")
        if clear_response:
            await self.bot.pool.execute(
                "UPDATE suggestions SET status = $1, response = NULL, updated_at = NOW() WHERE id = $2",
                new_status, sug_id,
            )
        elif response is not None:
            await self.bot.pool.execute(
                "UPDATE suggestions SET status = $1, response = $2, updated_at = NOW() WHERE id = $3",
                new_status, response, sug_id,
            )
        else:
            await self.bot.pool.execute(
                "UPDATE suggestions SET status = $1, updated_at = NOW() WHERE id = $2",
                new_status, sug_id,
            )
        fresh = dict(await self.bot.pool.fetchrow("SELECT * FROM suggestions WHERE id = $1", sug_id))
        config = await self._get_config(ctx.guild.id) or {}
        channel = ctx.guild.get_channel(sug["channel_id"]) if sug.get("channel_id") else None
        if isinstance(channel, discord.TextChannel) and sug.get("message_id"):
            try:
                message = channel.get_partial_message(sug["message_id"])
                await message.edit(embed=self._render_embed(fresh, config, "public", ctx.guild))
            except discord.HTTPException as exc:
                logger.warning("suggestions: could not edit message {}: {}", sug["message_id"], exc)
        await ctx.approve(f"Suggestion **#{sug_id}** marked as **{new_status.title().replace('_', ' ')}**.")

    @suggestion.command(
        name="approve", example="42 Great idea, shipping it!",
        description="Approve a suggestion",
    )
    @has_permissions(manage_messages=True)
    @cooldown(1, 3, BucketType.user)
    async def suggestion_approve(self, ctx: Context, sug_id: int, *, response: Optional[str] = None) -> None:
        """Approve a suggestion"""
        if ctx.guild is None:
            return await ctx.warn("Only in servers.")
        await self._update_status(ctx, sug_id, "approved", response)

    @suggestion.command(
        name="deny", example="42 Not a fit for now",
        description="Deny a suggestion",
    )
    @has_permissions(manage_messages=True)
    @cooldown(1, 3, BucketType.user)
    async def suggestion_deny(self, ctx: Context, sug_id: int, *, response: Optional[str] = None) -> None:
        """Deny a suggestion"""
        if ctx.guild is None:
            return await ctx.warn("Only in servers.")
        await self._update_status(ctx, sug_id, "denied", response)

    @suggestion.command(
        name="consider", example="42 Looking into it",
        description="Mark a suggestion as under consideration",
    )
    @has_permissions(manage_messages=True)
    @cooldown(1, 3, BucketType.user)
    async def suggestion_consider(self, ctx: Context, sug_id: int, *, response: Optional[str] = None) -> None:
        """Mark a suggestion as under consideration"""
        if ctx.guild is None:
            return await ctx.warn("Only in servers.")
        await self._update_status(ctx, sug_id, "considering", response)

    @suggestion.command(
        name="progress", example="42 Working on it",
        description="Mark a suggestion as in progress",
    )
    @has_permissions(manage_messages=True)
    @cooldown(1, 3, BucketType.user)
    async def suggestion_progress(self, ctx: Context, sug_id: int, *, response: Optional[str] = None) -> None:
        """Mark a suggestion as in progress"""
        if ctx.guild is None:
            return await ctx.warn("Only in servers.")
        await self._update_status(ctx, sug_id, "in_progress", response)

    @suggestion.command(
        name="reset", example="42",
        description="Reset a suggestion to pending",
    )
    @has_permissions(manage_messages=True)
    @cooldown(1, 3, BucketType.user)
    async def suggestion_reset(self, ctx: Context, sug_id: int) -> None:
        """Reset a suggestion to pending"""
        if ctx.guild is None:
            return await ctx.warn("Only in servers.")
        await self._update_status(ctx, sug_id, "pending", clear_response=True)

    @suggestion.command(
        name="reply", example="42 We do this monthly now",
        description="Add a staff reply to a suggestion",
    )
    @has_permissions(manage_messages=True)
    @cooldown(1, 3, BucketType.user)
    async def suggestion_reply(self, ctx: Context, sug_id: int, *, text: str) -> None:
        """Add a staff reply to a suggestion"""
        if ctx.guild is None:
            return await ctx.warn("Only in servers.")
        row = await self.bot.pool.fetchrow(
            "SELECT * FROM suggestions WHERE guild_id = $1 AND id = $2", ctx.guild.id, sug_id
        )
        if not row:
            return await ctx.warn(f"No suggestion **#{sug_id}** in this server.")
        sug = dict(row)
        if sug.get("message_id") is None:
            return await ctx.warn("That suggestion is still in review — publish or reject it first.")
        await self.bot.pool.execute(
            "UPDATE suggestions SET response = $1, updated_at = NOW() WHERE id = $2", text.strip(), sug_id
        )
        fresh = dict(await self.bot.pool.fetchrow("SELECT * FROM suggestions WHERE id = $1", sug_id))
        config = await self._get_config(ctx.guild.id) or {}
        channel = ctx.guild.get_channel(sug["channel_id"]) if sug.get("channel_id") else None
        if isinstance(channel, discord.TextChannel) and sug.get("message_id"):
            try:
                message = channel.get_partial_message(sug["message_id"])
                await message.edit(embed=self._render_embed(fresh, config, "public", ctx.guild))
            except discord.HTTPException as exc:
                logger.warning("suggestions: could not edit message {}: {}", sug["message_id"], exc)
        await ctx.approve(f"Reply added to **#{sug_id}**.")

    # ------------------------------------------------------------ ignore #

    @suggestion.group(
        name="ignore", invoke_without_command=True,
        example="@user", description="Ignore a user or role from submitting suggestions",
    )
    @has_permissions(manage_guild=True)
    @cooldown(1, 5, BucketType.user)
    async def suggestion_ignore(self, ctx: Context, *, target: str) -> None:
        """Ignore a user or role from submitting suggestions"""
        if ctx.guild is None:
            return await ctx.warn("Only in servers.")
        target_id: Optional[int] = None
        target_type: Optional[str] = None
        try:
            member = await commands.MemberConverter().convert(ctx, target)
            target_id, target_type = member.id, "user"
        except commands.MemberNotFound:
            try:
                role = await commands.RoleConverter().convert(ctx, target)
                target_id, target_type = role.id, "role"
            except commands.RoleNotFound:
                return await ctx.warn("Couldn't find that user or role.")
        existing = await self.bot.pool.fetchrow(
            "SELECT target_id FROM suggestion_ignores WHERE guild_id = $1 AND target_id = $2 AND target_type = $3",
            ctx.guild.id, target_id, target_type,
        )
        if existing:
            await self.bot.pool.execute(
                "DELETE FROM suggestion_ignores WHERE guild_id = $1 AND target_id = $2 AND target_type = $3",
                ctx.guild.id, target_id, target_type,
            )
            await ctx.approve(f"Un-ignored **{target}**.")
        else:
            await self.bot.pool.execute(
                "INSERT INTO suggestion_ignores (guild_id, target_id, target_type) VALUES ($1, $2, $3)",
                ctx.guild.id, target_id, target_type,
            )
            await ctx.approve(f"Ignored **{target}**.")

    @suggestion_ignore.command(
        name="list", example="",
        description="List ignored users and roles",
    )
    @has_permissions(manage_guild=True)
    @cooldown(1, 5, BucketType.user)
    async def suggestion_ignore_list(self, ctx: Context) -> None:
        """List ignored users and roles"""
        if ctx.guild is None:
            return await ctx.warn("Only in servers.")
        rows = await self.bot.pool.fetch(
            "SELECT * FROM suggestion_ignores WHERE guild_id = $1 ORDER BY target_type, target_id", ctx.guild.id
        )
        if not rows:
            return await ctx.warn("No one is ignored.")
        lines = []
        for row in rows:
            if row["target_type"] == "user":
                member = ctx.guild.get_member(row["target_id"])
                lines.append(member.mention if member else f"<@{row['target_id']}> (left)")
            else:
                role = ctx.guild.get_role(row["target_id"])
                lines.append(role.mention if role else f"<@&{row['target_id']}> (deleted)")
        embeds = []
        for i in range(0, len(lines), 20):
            embeds.append(
                discord.Embed(
                    title="Ignored users & roles", description="\n".join(lines[i:i + 20]), color=COLORS.neutral,
                ).set_footer(text=f"Page {i // 20 + 1}/{-(-len(lines) // 20)} · {len(lines)} total")
            )
        await ctx.paginate(embeds)

    # ------------------------------------------------------------- votes #

    @commands.Cog.listener()
    async def on_raw_reaction_add(self, payload: discord.RawReactionActionEvent) -> None:
        """Count upvotes/downvotes on posted suggestions."""
        if payload.guild_id is None:
            return
        if self.bot.user and payload.user_id == self.bot.user.id:
            return
        await self._handle_vote(payload, delta=1)

    @commands.Cog.listener()
    async def on_raw_reaction_remove(self, payload: discord.RawReactionActionEvent) -> None:
        """Reverse a vote when the reaction is removed."""
        if payload.guild_id is None:
            return
        await self._handle_vote(payload, delta=-1)

    async def _handle_vote(self, payload: discord.RawReactionActionEvent, delta: int) -> None:
        try:
            row = await self.bot.pool.fetchrow(
                "SELECT s.*, c.upvote_emoji, c.downvote_emoji FROM suggestions s "
                "JOIN suggestion_config c USING (guild_id) WHERE s.message_id = $1",
                payload.message_id,
            )
            if not row:
                return
            emoji_str = str(payload.emoji)
            if emoji_str == row["upvote_emoji"]:
                column = "upvotes"
            elif emoji_str == row["downvote_emoji"]:
                column = "downvotes"
            else:
                return
            sug_id = row["id"]
            lock = self._vote_locks.setdefault(sug_id, asyncio.Lock())
            async with lock:
                try:
                    fresh = await self.bot.pool.fetchrow(
                        f"UPDATE suggestions SET {column} = GREATEST(0, {column} + $1) WHERE id = $2 RETURNING *",
                        delta, sug_id,
                    )
                    if not fresh:
                        return
                    sug = dict(fresh)
                    config = await self._get_config(sug["guild_id"]) or {}
                    guild = self.bot.get_guild(sug["guild_id"])
                    channel = guild.get_channel(sug["channel_id"]) if guild and sug.get("channel_id") else None
                    if isinstance(channel, discord.TextChannel):
                        try:
                            message = channel.get_partial_message(sug["message_id"])
                            await message.edit(embed=self._render_embed(sug, config, "public", guild))
                        except discord.HTTPException as exc:
                            logger.warning("suggestions: vote embed edit failed for message {}: {}", sug["message_id"], exc)
                finally:
                    if not lock.locked():
                        self._vote_locks.pop(sug_id, None)
        except Exception:
            logger.exception("suggestions: vote handler failed for message {}", payload.message_id)


async def setup(bot) -> None:
    await bot.add_cog(Suggestions(bot))
