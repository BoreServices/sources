"""Engagement, giveaways, leveling and confessions in one cog."""

from __future__ import annotations

import asyncio
import io
import pathlib
import random
import re
import secrets
import time
import typing
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

import discord
from discord import AllowedMentions, Embed, File, Interaction, Member, Role, TextChannel
from discord.ext import commands
from discord.utils import escape_markdown, format_dt
from loguru import logger

from base.config import COLORS, EMOJIS
from base.context import Context
from base.managers.EmbedBuilder import EmbedBuilder
from base.managers.predicates import has_permissions
from base.managers.types import CogMeta

from . import utils
from .confessions import ConfessionsMixin
from .models import (
    COOLDOWN_PRUNE_THRESHOLD,
    DEFAULT_LEVELUP_MESSAGE,
    ENTRY_EMBED_DEBOUNCE_SECONDS,
    LEADERBOARD_PAGE_SIZE,
    LEADERBOARD_ROW_LIMIT,
    MAX_ACTIVE_GIVEAWAYS,
    MAX_DURATION_SECONDS,
    MAX_LEVEL,
    MAX_MEDIA_BYTES,
    MAX_WINNERS,
    MESSAGE_MODES,
    MIN_DURATION_SECONDS,
    XP_COOLDOWN_SECONDS,
    XP_MAX,
    XP_MIN,
    XP_RATE_MAX,
    XP_RATE_MIN,
    LevelSettings,
)
from .views import Confirm, GiveawayEnter, GiveawaySetupView, InteractionReporter

SCHEMA_PATH = pathlib.Path(__file__).parent / "schema.sql"

Reporter = Any

_UPDATE_WHITELIST = frozenset(
    {
        "prize",
        "description",
        "color",
        "image_url",
        "thumbnail_url",
        "winners",
        "award_role_ids",
        "required_role_ids",
        "min_level",
        "max_level",
        "min_account_age_days",
        "min_stay_days",
        "host_ids",
        "ends_at",
    }
)

_SETTINGS_COLUMNS = frozenset(
    {
        "enabled",
        "stack_roles",
        "message_mode",
        "xp_rate",
        "levelup_message",
        "leaderboard_title",
    }
)

SYNC_MEMBER_LIMIT = 1000
IgnoreTarget = typing.Union[discord.TextChannel, Role, Member]


def host_or_manage() -> commands.Check:
    manage = has_permissions(manage_channels=True).predicate

    async def predicate(ctx: Context) -> bool:
        try:
            return await manage(ctx)
        except commands.MissingPermissions:
            candidates = []
            for token in ctx.message.content.split():
                ref = utils.parse_message_link(token)
                if ref and ref[0] in (None, ctx.guild.id):
                    candidates.append(ref[2])
            if candidates:
                rows = await ctx.bot.pool.fetch(
                    "SELECT host_ids FROM giveaways "
                    "WHERE guild_id = $1 AND message_id = ANY($2::bigint[])",
                    ctx.guild.id,
                    candidates,
                )
                if any(ctx.author.id in (row["host_ids"] or []) for row in rows):
                    return True
            raise commands.MissingPermissions(["manage_channels"])

    predicate.__commands_permissions__ = {"manage_channels": True}
    return commands.check(predicate)


class Engagement(ConfessionsMixin, CogMeta):
    """Engagement: giveaways, leveling and confessions."""

    def __init__(self, bot) -> None:
        super().__init__(bot)
        # Giveaway state
        self._embed_updates: Dict[int, asyncio.Task] = {}
        self._active_messages: set[int] = set()
        self._wakeup = asyncio.Event()
        self._worker: Optional[asyncio.Task] = None
        self._closing = False
        self.enter_view = GiveawayEnter()
        # Leveling state
        self._settings: Dict[int, LevelSettings] = {}
        self._ignored: Dict[int, Dict[str, Set[int]]] = {}
        self._cooldowns: Dict[Tuple[int, int], float] = {}
        self._starboard_locks: Dict[Tuple[int, int, int], asyncio.Lock] = {}

    async def cog_load(self) -> None:
        schema = SCHEMA_PATH.read_text(encoding="utf-8")
        if schema.strip():
            await self.bot.pool.execute(schema)
            logger.info("Engagement schema bootstrap complete")
        # Giveaway init
        rows = await self.bot.pool.fetch(
            "SELECT message_id FROM giveaways WHERE status = 'active'"
        )
        self._active_messages = {row["message_id"] for row in rows if row["message_id"]}
        self.bot.add_view(self.enter_view)
        self._worker = asyncio.create_task(self._scheduler(), name="giveaway-scheduler")
        # Leveling init
        await self._load_ignored()
        # Confessions init
        await self.confessions_load()

    async def cog_unload(self) -> None:
        self._closing = True
        self._wakeup.set()
        for task in list(self._embed_updates.values()):
            task.cancel()
        self._embed_updates.clear()
        if self._worker:
            self._worker.cancel()

    async def cog_check(self, ctx: Context) -> bool:
        if ctx.guild is None:
            await ctx.warn("This command can only be used in a server.")
            return False
        return True

    async def get_member_level(self, guild_id: int, user_id: int) -> int:
        return (
            await self.bot.pool.fetchval(
                "SELECT level FROM level_users WHERE guild_id = $1 AND user_id = $2",
                guild_id,
                user_id,
            )
            or 0
        )

    def invalidate_guild(self, guild_id: int) -> None:
        self._settings.pop(guild_id, None)
        self._ignored.pop(guild_id, None)
        for key in [key for key in self._cooldowns if key[0] == guild_id]:
            self._cooldowns.pop(key, None)

    @CogMeta.listener("on_guild_remove")
    async def on_guild_remove(self, guild) -> None:
        await self.bot.pool.execute(
            "DELETE FROM giveaway_entries WHERE giveaway_id IN "
            "(SELECT id FROM giveaways WHERE guild_id = $1)",
            guild.id,
        )
        await self.bot.pool.execute("DELETE FROM giveaways WHERE guild_id = $1", guild.id)
        _PURGE_TABLES = {
            "starboard_votes",
            "starboard_posts",
            "starboard_ignores",
            "starboard_settings",
            "level_users",
            "level_roles",
            "level_ignored",
            "level_notify_optout",
            "level_settings",
        }
        for table in _PURGE_TABLES:
            await self.bot.pool.execute(f"DELETE FROM {table} WHERE guild_id = $1", guild.id)
        self.invalidate_guild(guild.id)
        logger.info(f"Engagement data purged for guild {guild.id}")

    # ============ STARBOARD ============

    async def _starboard_settings(self, guild_id: int):
        return await self.bot.pool.fetchrow(
            "SELECT * FROM starboard_settings WHERE guild_id = $1", guild_id
        )

    async def _starboard_set(self, guild_id: int, column: str, value) -> None:
        allowed = {
            "channel_id", "emoji", "threshold", "enabled", "jumpurl",
            "selfstar", "timestamp", "attachments", "color",
        }
        if column not in allowed:
            raise ValueError("Invalid starboard setting.")
        await self.bot.pool.execute(
            f"""INSERT INTO starboard_settings (guild_id, {column}) VALUES ($1, $2)
                ON CONFLICT (guild_id) DO UPDATE SET {column} = EXCLUDED.{column}""",
            guild_id,
            value,
        )

    def _starboard_target(self, ctx: Context, target: str):
        value = target.strip()
        channel_match = re.fullmatch(r"<#(\d+)>|(?:(\d{15,22}))", value)
        channel = (
            ctx.guild.get_channel(int(channel_match.group(1) or channel_match.group(2)))
            if channel_match
            else None
        )
        if channel is not None:
            return "channel", channel.id, channel.mention
        member_match = re.fullmatch(r"<@!?(\d+)>|(?:(\d{15,22}))", value)
        if member_match:
            member_id = int(member_match.group(1) or member_match.group(2))
            member = ctx.guild.get_member(member_id)
            if member:
                return "member", member.id, member.mention
            role = ctx.guild.get_role(member_id)
            if role:
                return "role", role.id, role.mention
        role_match = re.fullmatch(r"<@&(\d+)>|(?:(\d{15,22}))", value)
        if role_match:
            role = ctx.guild.get_role(int(role_match.group(1) or role_match.group(2)))
            if role:
                return "role", role.id, role.mention
        raise ValueError("Mention a channel, member, or role, or provide its ID.")

    async def _starboard_update(self, guild_id: int, channel_id: int, message_id: int) -> None:
        key = (guild_id, channel_id, message_id)
        lock = self._starboard_locks.setdefault(key, asyncio.Lock())
        try:
            async with lock:
                await self._starboard_update_inner(guild_id, channel_id, message_id)
        finally:
            if not lock.locked() and self._starboard_locks.get(key) is lock:
                self._starboard_locks.pop(key, None)

    async def _starboard_update_inner(self, guild_id: int, channel_id: int, message_id: int) -> None:
        settings = await self._starboard_settings(guild_id)
        if not settings or not settings["enabled"] or not settings["channel_id"]:
            return
        count = await self.bot.pool.fetchval(
            "SELECT count(*) FROM starboard_votes WHERE guild_id=$1 AND channel_id=$2 AND message_id=$3",
            guild_id, channel_id, message_id,
        )
        post = await self.bot.pool.fetchrow(
            "SELECT board_message_id FROM starboard_posts WHERE guild_id=$1 AND channel_id=$2 AND message_id=$3",
            guild_id, channel_id, message_id,
        )
        board_channel = self.bot.get_channel(settings["channel_id"])
        if board_channel is None:
            try:
                board_channel = await self.bot.fetch_channel(settings["channel_id"])
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                return
        if count < settings["threshold"]:
            if post and post["board_message_id"]:
                try:
                    old = await board_channel.fetch_message(post["board_message_id"])
                    await old.delete()
                except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                    pass
                await self.bot.pool.execute(
                    "UPDATE starboard_posts SET board_message_id=NULL, star_count=$4 WHERE guild_id=$1 AND channel_id=$2 AND message_id=$3",
                    guild_id, channel_id, message_id, count,
                )
            return
        source_channel = self.bot.get_channel(channel_id)
        if source_channel is None:
            try:
                source_channel = await self.bot.fetch_channel(channel_id)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                return
        try:
            source = await source_channel.fetch_message(message_id)
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            if post and post["board_message_id"]:
                await self.bot.pool.execute(
                    "DELETE FROM starboard_posts WHERE guild_id=$1 AND channel_id=$2 AND message_id=$3",
                    guild_id, channel_id, message_id,
                )
            return
        if source.author.bot:
            return
        embed = discord.Embed(
            description=(source.content[:4000] if source.content else None),
            color=discord.Color(settings["color"] or COLORS.neutral),
            timestamp=source.created_at if settings["timestamp"] else None,
        )
        embed.set_author(name=str(source.author), icon_url=source.author.display_avatar.url)
        embed.add_field(name="Stars", value=f"{settings['emoji']} **{count}**", inline=True)
        if settings["jumpurl"]:
            embed.add_field(name="Original", value=f"[Jump to message]({source.jump_url})", inline=True)
        if settings["attachments"]:
            image = next((a.url for a in source.attachments if a.content_type and a.content_type.startswith("image/")), None)
            if image:
                embed.set_image(url=image)
            elif source.attachments:
                embed.add_field(name="Attachments", value="\n".join(f"[File {i}]({a.url})" for i, a in enumerate(source.attachments[:5], 1)), inline=False)
        if source.embeds and not source.content and not source.attachments:
            embed.add_field(name="Message", value="*This message contains an embed.*", inline=False)
        embed.set_footer(text=f"#{getattr(source_channel, 'name', 'unknown')} • Message ID: {message_id}")
        if post and post["board_message_id"]:
            try:
                board_message = await board_channel.fetch_message(post["board_message_id"])
                await board_message.edit(content=f"{settings['emoji']} **{count}** · <#{channel_id}>", embed=embed, allowed_mentions=discord.AllowedMentions.none())
            except discord.NotFound:
                board_message = await board_channel.send(content=f"{settings['emoji']} **{count}** · <#{channel_id}>", embed=embed, allowed_mentions=discord.AllowedMentions.none())
                await self.bot.pool.execute(
                    "UPDATE starboard_posts SET board_message_id=$4, star_count=$5 WHERE guild_id=$1 AND channel_id=$2 AND message_id=$3",
                    guild_id, channel_id, message_id, board_message.id, count,
                )
            except (discord.Forbidden, discord.HTTPException):
                return
        else:
            try:
                board_message = await board_channel.send(content=f"{settings['emoji']} **{count}** · <#{channel_id}>", embed=embed, allowed_mentions=discord.AllowedMentions.none())
            except (discord.Forbidden, discord.HTTPException):
                return
            await self.bot.pool.execute(
                """INSERT INTO starboard_posts (guild_id, channel_id, message_id, board_message_id, star_count)
                   VALUES ($1,$2,$3,$4,$5) ON CONFLICT (guild_id, channel_id, message_id)
                   DO UPDATE SET board_message_id=EXCLUDED.board_message_id, star_count=EXCLUDED.star_count""",
                guild_id, channel_id, message_id, board_message.id, count,
            )

    @CogMeta.listener("on_raw_reaction_add")
    async def on_starboard_reaction_add(self, payload: discord.RawReactionActionEvent) -> None:
        if not payload.guild_id or not self.bot.user or payload.user_id == self.bot.user.id:
            return
        settings = await self._starboard_settings(payload.guild_id)
        if (not settings or not settings["enabled"] or not settings["channel_id"]
                or payload.channel_id == settings["channel_id"] or str(payload.emoji) != settings["emoji"]):
            return
        channel = self.bot.get_channel(payload.channel_id)
        if channel is None:
            return
        try:
            message = await channel.fetch_message(payload.message_id)
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            return
        if message.author.bot or (not settings["selfstar"] and message.author.id == payload.user_id):
            return
        ignored = await self.bot.pool.fetch(
            "SELECT target_id, target_type FROM starboard_ignores WHERE guild_id=$1",
            payload.guild_id,
        )
        ignored_map = {(row["target_type"], row["target_id"]) for row in ignored}
        if (("channel", payload.channel_id) in ignored_map or ("member", message.author.id) in ignored_map
                or any(("role", role.id) in ignored_map for role in getattr(message.author, "roles", []))):
            return
        await self.bot.pool.execute(
            """INSERT INTO starboard_votes (guild_id, channel_id, message_id, user_id)
               VALUES ($1,$2,$3,$4) ON CONFLICT DO NOTHING""",
            payload.guild_id, payload.channel_id, payload.message_id, payload.user_id,
        )
        await self._starboard_update(payload.guild_id, payload.channel_id, payload.message_id)

    @CogMeta.listener("on_raw_reaction_remove")
    async def on_starboard_reaction_remove(self, payload: discord.RawReactionActionEvent) -> None:
        if not payload.guild_id:
            return
        settings = await self._starboard_settings(payload.guild_id)
        if not settings or payload.channel_id == settings["channel_id"] or str(payload.emoji) != settings["emoji"]:
            return
        await self.bot.pool.execute(
            "DELETE FROM starboard_votes WHERE guild_id=$1 AND channel_id=$2 AND message_id=$3 AND user_id=$4",
            payload.guild_id, payload.channel_id, payload.message_id, payload.user_id,
        )
        await self._starboard_update(payload.guild_id, payload.channel_id, payload.message_id)

    @commands.group(name="starboard", aliases=["star"], invoke_without_command=True,
                    description="Showcase the best messages in your server")
    @has_permissions(manage_guild=True)
    async def starboard(self, ctx: Context):
        await self.starboard_config.callback(self, ctx)

    @starboard.command(name="set", aliases=["channel"], description="Set the channel where starboard posts are sent")
    @has_permissions(manage_guild=True)
    async def starboard_set(self, ctx: Context, channel: TextChannel):
        if not channel.permissions_for(ctx.guild.me).send_messages or not channel.permissions_for(ctx.guild.me).embed_links:
            return await ctx.warn("I need **Send Messages** and **Embed Links** in that channel.")
        await self._starboard_set(ctx.guild.id, "channel_id", channel.id)
        await ctx.approve(f"Starboard channel set to {channel.mention}.")

    @starboard.command(name="threshold", description="Set the number of stars required to post")
    @has_permissions(manage_guild=True)
    async def starboard_threshold(self, ctx: Context, threshold: int):
        if not 1 <= threshold <= 100:
            return await ctx.warn("The **star threshold** must be between `1` and `100`.")
        await self._starboard_set(ctx.guild.id, "threshold", threshold)
        await ctx.approve(f"Starboard threshold set to **{threshold}**.")

    @starboard.command(name="emoji", description="Set the emoji that triggers starboard posts")
    @has_permissions(manage_guild=True)
    async def starboard_emoji(self, ctx: Context, *, emoji: str):
        parsed = discord.PartialEmoji.from_str(emoji.strip())
        if not parsed.name or (parsed.id is not None and not parsed.is_custom_emoji()):
            return await ctx.warn("Provide a valid Unicode emoji or custom server emoji.")
        if parsed.id is not None and ctx.guild.get_emoji(parsed.id) is None:
            return await ctx.warn("That custom emoji is not available in this server.")
        old_posts = await self.bot.pool.fetch(
            "SELECT channel_id, board_message_id FROM starboard_posts WHERE guild_id=$1 AND board_message_id IS NOT NULL",
            ctx.guild.id,
        )
        settings = await self._starboard_settings(ctx.guild.id)
        board = ctx.guild.get_channel(settings["channel_id"]) if settings and settings["channel_id"] else None
        if board:
            for post in old_posts:
                try:
                    old_message = await board.fetch_message(post["board_message_id"])
                    await old_message.delete()
                except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                    pass
        await self.bot.pool.execute("DELETE FROM starboard_votes WHERE guild_id=$1", ctx.guild.id)
        await self.bot.pool.execute("DELETE FROM starboard_posts WHERE guild_id=$1", ctx.guild.id)
        await self._starboard_set(ctx.guild.id, "emoji", str(parsed))
        await ctx.approve(f"Starboard emoji set to {str(parsed)}.")

    @starboard.command(name="unlock", aliases=["enable", "on"], description="Enable starboard")
    @has_permissions(manage_guild=True)
    async def starboard_unlock(self, ctx: Context):
        settings = await self._starboard_settings(ctx.guild.id)
        if not settings or not settings["channel_id"]:
            return await ctx.warn("Set a **starboard channel** first with `starboard set #channel`.")
        await self._starboard_set(ctx.guild.id, "enabled", True)
        await ctx.approve("Starboard is now **enabled**.")

    @starboard.command(name="lock", aliases=["disable", "off"], description="Disable starboard")
    @has_permissions(manage_guild=True)
    async def starboard_lock(self, ctx: Context):
        await self._starboard_set(ctx.guild.id, "enabled", False)
        await ctx.approve("Starboard is now **disabled**.")

    @starboard.command(name="reset", aliases=["delete", "del"], description="Reset this server's starboard configuration")
    @has_permissions(manage_guild=True)
    async def starboard_reset(self, ctx: Context):
        async with self.bot.pool.acquire() as connection:
            async with connection.transaction():
                await connection.execute("DELETE FROM starboard_votes WHERE guild_id=$1", ctx.guild.id)
                await connection.execute("DELETE FROM starboard_posts WHERE guild_id=$1", ctx.guild.id)
                await connection.execute("DELETE FROM starboard_ignores WHERE guild_id=$1", ctx.guild.id)
                await connection.execute("DELETE FROM starboard_settings WHERE guild_id=$1", ctx.guild.id)
        await ctx.approve("Starboard configuration has been **reset**.")

    @starboard.command(name="jumpurl", description="Toggle the jump URL on starboard posts")
    @has_permissions(manage_guild=True)
    async def starboard_jumpurl(self, ctx: Context, setting: bool):
        await self._starboard_set(ctx.guild.id, "jumpurl", setting)
        await ctx.approve(f"Starboard jump URLs are now **{'enabled' if setting else 'disabled'}**.")

    @starboard.command(name="selfstar", description="Allow authors to star their own messages")
    @has_permissions(manage_guild=True)
    async def starboard_selfstar(self, ctx: Context, setting: bool):
        await self._starboard_set(ctx.guild.id, "selfstar", setting)
        await ctx.approve(f"Self-starring is now **{'enabled' if setting else 'disabled'}**.")

    @starboard.command(name="timestamp", description="Toggle timestamps on starboard posts")
    @has_permissions(manage_guild=True)
    async def starboard_timestamp(self, ctx: Context, setting: bool):
        await self._starboard_set(ctx.guild.id, "timestamp", setting)
        await ctx.approve(f"Starboard timestamps are now **{'enabled' if setting else 'disabled'}**.")

    @starboard.command(name="attachments", description="Show attachments on starboard posts")
    @has_permissions(manage_guild=True)
    async def starboard_attachments(self, ctx: Context, setting: bool):
        await self._starboard_set(ctx.guild.id, "attachments", setting)
        await ctx.approve(f"Starboard attachments are now **{'enabled' if setting else 'disabled'}**.")

    @starboard.command(name="color", description="Set the default color for starboard posts")
    @has_permissions(manage_guild=True)
    async def starboard_color(self, ctx: Context, *, color: str):
        value = utils.parse_hex_color(color)
        if value is None:
            return await ctx.warn("Provide a hex color such as `#5865F2` or `#fff`.")
        await self._starboard_set(ctx.guild.id, "color", value)
        await ctx.approve(f"Starboard color set to **#{value:06X}**.")

    @starboard.command(name="config", aliases=["configuration"], description="View starboard configuration")
    @has_permissions(manage_guild=True)
    async def starboard_config(self, ctx: Context):
        settings = await self._starboard_settings(ctx.guild.id)
        if not settings:
            return await ctx.warn("Starboard has not been configured. Use `starboard set #channel` to begin.")
        channel = ctx.guild.get_channel(settings["channel_id"]) if settings["channel_id"] else None
        embed = discord.Embed(title="Starboard configuration", color=COLORS.neutral)
        embed.add_field(name="Status", value="Enabled" if settings["enabled"] else "Disabled", inline=True)
        embed.add_field(name="Channel", value=channel.mention if channel else "Not set", inline=True)
        embed.add_field(name="Emoji", value=settings["emoji"], inline=True)
        embed.add_field(name="Threshold", value=str(settings["threshold"]), inline=True)
        embed.add_field(name="Jump URL", value=str(settings["jumpurl"]), inline=True)
        embed.add_field(name="Self-star", value=str(settings["selfstar"]), inline=True)
        embed.add_field(name="Timestamp", value=str(settings["timestamp"]), inline=True)
        embed.add_field(name="Attachments", value=str(settings["attachments"]), inline=True)
        embed.add_field(name="Color", value=f"#{(settings['color'] or COLORS.neutral):06X}", inline=True)
        ignored = await self.bot.pool.fetchval("SELECT count(*) FROM starboard_ignores WHERE guild_id=$1", ctx.guild.id)
        embed.add_field(name="Ignored targets", value=str(ignored), inline=True)
        await ctx.send(embed=embed)

    @starboard.group(name="ignore", invoke_without_command=True, description="Ignore a channel, member, or role")
    @has_permissions(manage_guild=True)
    async def starboard_ignore(self, ctx: Context, *, channel_or_member_or_role: str):
        try:
            kind, target_id, mention = self._starboard_target(ctx, channel_or_member_or_role)
        except ValueError as exc:
            return await ctx.warn(f"{exc}")
        row = await self.bot.pool.fetchrow(
            "SELECT 1 FROM starboard_ignores WHERE guild_id=$1 AND target_id=$2 AND target_type=$3",
            ctx.guild.id, target_id, kind,
        )
        if row:
            await self.bot.pool.execute(
                "DELETE FROM starboard_ignores WHERE guild_id=$1 AND target_id=$2 AND target_type=$3",
                ctx.guild.id, target_id, kind,
            )
            return await ctx.approve(f"Removed {mention} from the **starboard ignore list**.")
        await self.bot.pool.execute(
            "INSERT INTO starboard_ignores (guild_id,target_id,target_type) VALUES ($1,$2,$3) ON CONFLICT DO NOTHING",
            ctx.guild.id, target_id, kind,
        )
        await ctx.approve(f"Added {mention} to the **starboard ignore list**.")

    @starboard_ignore.command(name="list", description="List ignored channels, members, and roles")
    @has_permissions(manage_guild=True)
    async def starboard_ignore_list(self, ctx: Context):
        rows = await self.bot.pool.fetch(
            "SELECT target_id,target_type FROM starboard_ignores WHERE guild_id=$1 ORDER BY target_type,target_id",
            ctx.guild.id,
        )
        if not rows:
            return await ctx.warn("The **starboard ignore list** is empty.")
        lines = []
        for row in rows:
            kind, target_id = row["target_type"], row["target_id"]
            target = ctx.guild.get_channel(target_id) if kind == "channel" else ctx.guild.get_member(target_id) if kind == "member" else ctx.guild.get_role(target_id)
            lines.append(f"**{kind.title()}**: {target.mention if target else f'`{target_id}`'}")
        await ctx.paginate([discord.Embed(title="Starboard ignored targets", description="\n".join(lines[i:i+20]), color=COLORS.neutral) for i in range(0, len(lines), 20)])

    # ============ GIVEAWAYS ============

    async def _scheduler(self) -> None:
        """Wake on the nearest due giveaway; no whole-table polling."""
        logger.info("Giveaway scheduler started")
        try:
            while not self._closing:
                try:
                    due = await self.bot.pool.fetch(
                        "SELECT id FROM giveaways "
                        "WHERE status = 'active' AND ends_at <= now() LIMIT 200"
                    )
                    for row in due:
                        try:
                            await self._finish(row["id"])
                        except Exception as exc:  # one failed giveaway never stalls the rest
                            logger.error(f"Giveaway {row['id']} failed to end: {exc}")

                    ends_at = await self.bot.pool.fetchval(
                        "SELECT ends_at FROM giveaways "
                        "WHERE status = 'active' ORDER BY ends_at LIMIT 1"
                    )
                except Exception as exc:
                    logger.error(f"Giveaway scheduler query failed: {exc}")
                    ends_at = None

                delay = 30.0
                if ends_at is not None:
                    remaining = (ends_at - datetime.now(timezone.utc)).total_seconds()
                    delay = max(2.0, min(remaining, 45.0))

                try:
                    await asyncio.wait_for(self._wakeup.wait(), timeout=delay)
                except asyncio.TimeoutError:
                    pass
                self._wakeup.clear()
        finally:
            logger.info("Giveaway scheduler stopped")

    # ------------------------------------------------------------- commands  #

    @commands.group(
        name="giveaways",
        aliases=["giveaway", "gw"],
        invoke_without_command=True,
        description="Start a giveaway quickly and easily",
    )
    async def giveaways(self, ctx: Context):
        """Without a subcommand: guided setup (channel select + modal) funneling
        into the same creation path as `giveaways start`."""
        view = GiveawaySetupView(ctx)
        view.message = await ctx.embed(
            title="Giveaway setup",
            description=(
                f"{EMOJIS.INFORMATION} Pick a **channel** below, then fill in the "
                f"duration, winners and prize.\n"
                f"Prefer the classic way? `{ctx.clean_prefix}giveaways start "
                f"<channel> <duration> <winners> <prize>`."
            ),
            view=view,
        )

    @giveaways.command(
        name="start",
        aliases=["s"],
        description="Start a giveaway with your provided duration, winners and prize",
    )
    @has_permissions(manage_channels=True)
    async def giveaways_start(
        self, ctx: Context, channel: TextChannel, duration: str, winners: int, *, prize: str
    ):
        await self.create_giveaway(
            ctx,
            guild=ctx.guild,
            channel=channel,
            host=ctx.author,
            duration_text=duration,
            winners=winners,
            prize=prize,
        )

    @giveaways.command(name="end", description="End an active giveaway early")
    @host_or_manage()
    async def giveaways_end(self, ctx: Context, message_link: str):
        row = await self._resolve(ctx, message_link)
        if not row:
            return
        if row["status"] == "ended":
            return await ctx.warn(
                "This giveaway has **already ended**. Use `giveaways reroll` to pick new winners."
            )
        if row["status"] == "cancelled":
            return await ctx.warn("This giveaway was **cancelled**.")

        async with ctx.typing():
            count = await self._finish(row["id"], actor=f"command by {ctx.author}")
        await ctx.approve(f"The giveaway has been **ended**, **{count}** winner(s) were drawn.")

    @giveaways.command(name="list", description="List every active giveaway in the server")
    async def giveaways_list(self, ctx: Context):
        rows = await self.bot.pool.fetch(
            "SELECT id, channel_id, message_id, prize, ends_at FROM giveaways "
            "WHERE guild_id = $1 AND status = 'active' ORDER BY ends_at",
            ctx.guild.id,
        )
        if not rows:
            return await ctx.warn("There are no **active giveaways** in this server.")

        counts = {
            row["giveaway_id"]: row["total"]
            for row in await self.bot.pool.fetch(
                "SELECT giveaway_id, count(*) AS total FROM giveaway_entries "
                "WHERE giveaway_id = ANY($1::bigint[]) GROUP BY giveaway_id",
                [row["id"] for row in rows],
            )
        }

        pages: List[Embed] = []
        for index, row in enumerate(rows):
            if index % 5 == 0:
                pages.append(
                    Embed(
                        title="Active giveaways",
                        color=COLORS.neutral,
                        description="",
                    )
                )
            jump = (
                f"https://discord.com/channels/{ctx.guild.id}/{row['channel_id']}/{row['message_id']}"
                if row["message_id"]
                else ""
            )
            line = (
                f"{index + 1}. **{escape_markdown(row['prize'][:50])}**, "
                f"<#{row['channel_id']}> • ends {format_dt(row['ends_at'], 'R')} • "
                f"**{counts.get(row['id'], 0)}** entries"
            )
            if jump:
                line += f"  [jump]({jump})"
            pages[-1].description += f"{line}\n"  # type: ignore[operator]

        await ctx.paginate(pages)

    @giveaways.command(
        name="reroll", description="Reroll a winner for the specified giveaway"
    )
    @host_or_manage()
    async def giveaways_reroll(self, ctx: Context, message_link: str, winners: int):
        row = await self._resolve(ctx, message_link)
        if not row:
            return
        if row["status"] == "cancelled":
            return await ctx.warn(
                "This giveaway was **cancelled**, cancelled giveaways cannot be rerolled."
            )
        if row["status"] != "ended":
            return await ctx.warn("This giveaway is still **active**. End it first with `giveaways end`.")
        if not 1 <= winners <= MAX_WINNERS:
            return await ctx.warn(f"Reroll between **1** and **{MAX_WINNERS}** winners.")

        drew = await self._draw_winners(row, winners, reroll=True)
        if not drew:
            return await ctx.warn(
                "There are **no valid participants** left to reroll, every entrant left the server."
            )

        await ctx.approve(f"Rerolled **{len(drew)}** new winner(s) for the giveaway.")

    @giveaways.command(
        name="cancel",
        aliases=["delete"],
        description="Delete a giveaway without picking any winners",
    )
    @has_permissions(manage_channels=True)
    async def giveaways_cancel(self, ctx: Context, message_link: str):
        row = await self._resolve(ctx, message_link)
        if not row:
            return
        if row["status"] == "ended":
            return await ctx.warn(
                "This giveaway has **already ended**, it can no longer be cancelled."
            )
        if row["status"] == "cancelled":
            return await ctx.warn("This giveaway was **already cancelled**.")
        flagged = await self.cancel(row["id"])
        if not flagged:  # e.g. double-invoked in parallel
            return await ctx.warn("This giveaway was **already cancelled**.")
        await ctx.approve("The giveaway has been **cancelled**, no winners will be picked.")

    # ------------------------------------------------------ `edit` subgroup #

    @giveaways.group(
        name="edit",
        invoke_without_command=True,
        description="Edit options and limits for a specific giveaway",
    )
    @has_permissions(manage_channels=True)
    async def giveaways_edit(self, ctx: Context):
        return await ctx.send_help(giveaways_edit)

    @giveaways_edit.command(name="color", description="Change color for a giveaway embed")
    @has_permissions(manage_channels=True)
    async def giveaways_edit_color(self, ctx: Context, message_link: str, color: str):
        row = await self._resolve_for_edit(ctx, message_link)
        if not row:
            return

        value: Optional[int]
        if color.lower() in ("reset", "none"):
            value = None
        else:
            value = utils.parse_hex_color(color)
            if value is None:
                return await ctx.warn("Use a hex color like `#ff0000`, or `reset`.")
        await self._update(row, {"color": value})
        stripped = f"`#{value:06x}`" if value else "the **default** color"
        await ctx.approve(f"Updated the giveaway embed color to {stripped}.")

    @giveaways_edit.command(
        name="prize", aliases=["name", "rename", "title"], description="Change prize for a giveaway"
    )
    @has_permissions(manage_channels=True)
    async def giveaways_edit_prize(self, ctx: Context, message_link: str, *, prize: str):
        row = await self._resolve_for_edit(ctx, message_link)
        if not row:
            return
        prize = prize.strip()
        if not (0 < len(prize) <= 200):
            return await ctx.warn("Prize descriptions can be **1–200** characters.")
        await self._update(row, {"prize": prize})
        await ctx.approve(f"The giveaway prize is now **{escape_markdown(prize)}**.")

    @giveaways_edit.command(
        name="description", aliases=["desc"], description="Change description for a giveaway"
    )
    @has_permissions(manage_channels=True)
    async def giveaways_edit_description(self, ctx: Context, message_link: str, *, text: str):
        row = await self._resolve_for_edit(ctx, message_link)
        if not row:
            return
        text = text.strip()
        if len(text) > 1500:
            return await ctx.warn("Descriptions can be up to **1,500** characters.")
        await self._update(row, {"description": text or None})
        await ctx.approve(f"Updated the giveaway description, **{len(text)}** characters.")

    @giveaways_edit.command(
        name="winners", description="Change the amount of winners for a giveaway"
    )
    @has_permissions(manage_channels=True)
    async def giveaways_edit_winners(self, ctx: Context, message_link: str, count: int):
        row = await self._resolve(ctx, message_link)
        if not row:
            return
        if row["status"] == "ended":
            return await ctx.warn(
                f"This giveaway has **already ended**, use `giveaways reroll {message_link}` to pick winners instead."
            )
        if row["status"] == "cancelled":
            return await ctx.warn("This giveaway was **cancelled**.")
        if not 1 <= count <= MAX_WINNERS:
            return await ctx.warn(f"Winner count must be between **1** and **{MAX_WINNERS}**.")
        await self._update(row, {"winners": count})
        await ctx.approve(f"This giveaway now draws **{count}** winner(s).")

    @giveaways_edit.command(
        name="duration", description="Change the end date for a giveaway"
    )
    @has_permissions(manage_channels=True)
    async def giveaways_edit_duration(self, ctx: Context, message_link: str, date: str):
        row = await self._resolve_for_edit(ctx, message_link)
        if not row:
            return
        now = datetime.now(timezone.utc)
        ends_at = utils.parse_when(date, now=now)
        if not ends_at:
            return await ctx.warn(
                "Provide a duration like `2h 30m` or an absolute date like `2026-03-01 18:00` (UTC)."
            )
        remaining = (ends_at - now).total_seconds()
        if remaining <= MIN_DURATION_SECONDS:
            return await ctx.warn(
                f"The giveaway must end at least **{MIN_DURATION_SECONDS} seconds** from now."
            )
        if remaining > MAX_DURATION_SECONDS:
            return await ctx.warn("Giveaways can last at most **90 days**.")
        await self._update(row, {"ends_at": ends_at})
        await ctx.approve(f"This giveaway now ends {format_dt(ends_at, 'R')}")

    @giveaways_edit.command(
        name="host", aliases=["hosts"], description="Set new hosts for a giveaway"
    )
    @has_permissions(manage_channels=True)
    async def giveaways_edit_host(
        self, ctx: Context, message_link: str, members: commands.Greedy[Member] = None  # type: ignore[assignment]
    ):
        row = await self._resolve_for_edit(ctx, message_link)
        if not row:
            return
        host_ids = sorted({member.id for member in (members or [])})
        await self._update(row, {"host_ids": host_ids})
        if not host_ids:
            return await ctx.warn("The giveaway now has **no hosts**, only staff can manage it.")
        await ctx.approve(
            "The giveaway hosts are now: " + ", ".join(f"<@{host_id}>" for host_id in host_ids)
        )

    @giveaways_edit.command(
        name="image", description="Change image for a giveaway embed"
    )
    @has_permissions(manage_channels=True)
    async def giveaways_edit_image(
        self,
        ctx: Context,
        message_link: str,
        *,
        url_or_attachment: typing.Union[discord.Attachment, str] = None,
    ):
        row = await self._resolve_for_edit(ctx, message_link)
        if not row:
            return
        media = await self._resolve_media(ctx, url_or_attachment, prefix="image")
        if media is None:
            return
        url, data, filename = media
        if data is not None and filename is not None:
            saved = await self._set_media(row, "image_url", data, filename)
            if not saved:
                return await ctx.warn("I couldn't re-upload that image to the giveaway message.")
        else:
            await self._update(row, {"image_url": url})
        await ctx.approve(
            "Updated the giveaway **image**." if (url or data) else "Removed the giveaway **image**."
        )

    @giveaways_edit.command(
        name="thumbnail", description="Change thumbnail for a giveaway embed"
    )
    @has_permissions(manage_channels=True)
    async def giveaways_edit_thumbnail(
        self,
        ctx: Context,
        message_link: str,
        *,
        url_or_attachment: typing.Union[discord.Attachment, str] = None,
    ):
        row = await self._resolve_for_edit(ctx, message_link)
        if not row:
            return
        media = await self._resolve_media(ctx, url_or_attachment, prefix="thumb")
        if media is None:
            return
        url, data, filename = media
        if data is not None and filename is not None:
            saved = await self._set_media(row, "thumbnail_url", data, filename)
            if not saved:
                return await ctx.warn("I couldn't re-upload that thumbnail to the giveaway message.")
        else:
            await self._update(row, {"thumbnail_url": url})
        await ctx.approve(
            "Updated the giveaway **thumbnail**."
            if (url or data)
            else "Removed the giveaway **thumbnail**."
        )

    @giveaways_edit.command(
        name="roles", description="Award winners specific roles for a giveaway"
    )
    @has_permissions(manage_channels=True, manage_roles=True)
    async def giveaways_edit_roles(
        self, ctx: Context, message_link: str, roles: commands.Greedy[Role] = None  # type: ignore[assignment]
    ):
        row = await self._resolve_for_edit(ctx, message_link)
        if not row:
            return
        role_ids = [role.id for role in (roles or [])]
        valid, skipped = self._hierarchy_ok(ctx.guild, role_ids)
        await self._update(row, {"award_role_ids": valid})
        if not valid:
            await ctx.approve("Winners will now **receive no roles**.")
        elif skipped:
            await ctx.approve(
                "Winners will receive: " + ", ".join(f"<@&{role_id}>" for role_id in valid)
                + f"\n> Skipped **{len(skipped)}** role(s) above my top role or managed."
            )
        else:
            await ctx.approve(
                "Winners will receive: " + ", ".join(f"<@&{role_id}>" for role_id in valid)
            )

    @giveaways_edit.command(
        name="requiredroles", description="Set required roles for giveaway entry"
    )
    @has_permissions(manage_channels=True)
    async def giveaways_edit_requiredroles(
        self, ctx: Context, message_link: str, roles: commands.Greedy[Role] = None  # type: ignore[assignment]
    ):
        row = await self._resolve_for_edit(ctx, message_link)
        if not row:
            return
        required_role_ids = sorted({role.id for role in (roles or [])})
        await self._update(row, {"required_role_ids": required_role_ids})
        if not required_role_ids:
            await ctx.approve("Removed the **role requirement**, anyone can enter.")
        else:  # any-of semantics, documented in the README
            await ctx.approve(
                "Members need **one** of these roles to enter: "
                + ", ".join(f"<@&{role_id}>" for role_id in required_role_ids)
            )

    @giveaways_edit.command(
        name="minlevel", description="Set the minimum level requirement for giveaway entry"
    )
    @has_permissions(manage_channels=True)
    async def giveaways_edit_minlevel(self, ctx: Context, message_link: str, level: int):
        row = await self._resolve_for_edit(ctx, message_link)
        if not row:
            return
        if not 0 <= level <= 500:
            return await ctx.warn("Choose a level between **0** and **500** (`0` disables it).")
        await self._update(row, {"min_level": level or None})
        await ctx.approve(
            f"Members must now be **level {level}+** to enter."
            if level
            else "Removed the **minimum level** requirement."
        )

    @giveaways_edit.command(
        name="maxlevel", description="Set the maximum level requirement for giveaway entry"
    )
    @has_permissions(manage_channels=True)
    async def giveaways_edit_maxlevel(self, ctx: Context, message_link: str, level: int):
        row = await self._resolve_for_edit(ctx, message_link)
        if not row:
            return
        if not 0 <= level <= 500:
            return await ctx.warn("Choose a level between **0** and **500** (`0` disables it).")
        await self._update(row, {"max_level": level or None})
        await ctx.approve(
            f"Only members at **level {level} or below** can enter."
            if level
            else "Removed the **maximum level** requirement."
        )

    @giveaways_edit.command(
        name="age", aliases=["accountage"], description="Set minimum account age for new entries"
    )
    @has_permissions(manage_channels=True)
    async def giveaways_edit_age(self, ctx: Context, message_link: str, days: int):
        row = await self._resolve_for_edit(ctx, message_link)
        if not row:
            return
        if not 0 <= days <= 3650:
            return await ctx.warn("Choose **0–3,650** days (`0` disables it).")
        await self._update(row, {"min_account_age_days": days or None})
        await ctx.approve(
            f"Accounts must now be at least **{days} day(s)** old to enter."
            if days
            else "Removed the **account age** requirement."
        )

    @giveaways_edit.command(
        name="stay", aliases=["minimumstay"], description="Set minimum server stay for new entries"
    )
    @has_permissions(manage_channels=True)
    async def giveaways_edit_stay(self, ctx: Context, message_link: str, days: int):
        row = await self._resolve_for_edit(ctx, message_link)
        if not row:
            return
        if not 0 <= days <= 3650:
            return await ctx.warn("Choose **0–3,650** days (`0` disables it).")
        await self._update(row, {"min_stay_days": days or None})
        await ctx.approve(
            f"Members must now have been in the server for **{days} day(s)** to enter."
            if days
            else "Removed the **server stay** requirement."
        )

    # ---------------------------------------------------- requirement checks #

    def _entry_refusal(self, member: Member, row, level: int) -> Optional[str]:
        """Return the reason a member may not enter, or ``None`` when eligible."""
        now = datetime.now(timezone.utc)

        if row["required_role_ids"] and not (
            set(row["required_role_ids"]) & {role.id for role in member.roles}
        ):
            roles = ", ".join(f"<@&{role_id}>" for role_id in row["required_role_ids"])
            return f"You need one of these roles to enter: {roles}."

        if row["min_level"] and level < row["min_level"]:
            return f"You need to be **level {row['min_level']} or higher** to enter (yours: {level})."
        if row["max_level"] is not None and level > row["max_level"]:
            return f"This giveaway is limited to members **level {row['max_level']} or below**."

        if row["min_account_age_days"]:
            age_days = max(0, (now - member.created_at).days)
            if age_days < row["min_account_age_days"]:
                return f"Your account must be at least **{row['min_account_age_days']} day(s)** old."
        if row["min_stay_days"]:
            joined = member.joined_at
            stay_days = max(0, (now - joined).days) if joined else 0
            if stay_days < row["min_stay_days"]:
                return f"You must have been in the server for at least **{row['min_stay_days']} day(s)**."

        return None

    # ------------------------------------------------------------ enter view #

    async def handle_enter(self, interaction: Interaction) -> None:
        member = interaction.user
        if not isinstance(member, Member):
            return await interaction.response.send_message(
                "Giveaway entry only works inside a server.", ephemeral=True
            )

        row = await self.bot.pool.fetchrow(
            "SELECT * FROM giveaways WHERE message_id = $1", interaction.message.id
        )
        if not row or row["status"] != "active":
            return await interaction.response.send_message(
                "This giveaway is **no longer active**.", ephemeral=True
            )

        level = await self.get_member_level(interaction.guild.id, member.id)
        reason = self._entry_refusal(member, row, level)
        if reason:
            return await interaction.response.send_message(reason, ephemeral=True)

        entered = await self.bot.pool.fetchval(
            "INSERT INTO giveaway_entries (giveaway_id, user_id) VALUES ($1, $2) "
            "ON CONFLICT DO NOTHING RETURNING user_id",
            row["id"],
            member.id,
        )
        if not entered:  # was already entered -> toggle off
            await self.bot.pool.execute(
                "DELETE FROM giveaway_entries WHERE giveaway_id = $1 AND user_id = $2",
                row["id"],
                member.id,
            )
            await interaction.response.send_message(
                "You've **left** the giveaway. Sad to see you go!", ephemeral=True
            )
        else:
            await interaction.response.send_message(
                "You've **entered** the giveaway, good luck!", ephemeral=True
            )
        self._schedule_embed_update(row["message_id"])

    def _schedule_embed_update(self, message_id: int) -> None:
        """Debounced live entry count: at most one embed edit per ~10 seconds."""
        if self._closing or message_id in self._embed_updates:
            return
        task = asyncio.create_task(self._refresh_embed_soon(message_id))
        self._embed_updates[message_id] = task

    async def _refresh_embed_soon(self, message_id: int) -> None:
        try:
            await asyncio.sleep(ENTRY_EMBED_DEBOUNCE_SECONDS)
            row = await self.bot.pool.fetchrow(
                "SELECT * FROM giveaways WHERE message_id = $1 AND status = 'active'",
                message_id,
            )
            if row:
                await self._edit_embed(row, entries=await self._entries_count(row["id"]))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.error(f"Giveaway embed refresh failed for message {message_id}: {exc}")
        finally:
            self._embed_updates.pop(message_id, None)

    # ------------------------------------------------------------- creation  #

    async def create_giveaway(
        self,
        reporter: Reporter,
        *,
        guild: discord.Guild,
        channel: TextChannel,
        host: Member,
        duration_text: str,
        winners: int,
        prize: str,
    ) -> None:
        """Validates and posts a giveaway; shared by `giveaways start` and the guided setup."""
        perms = channel.permissions_for(guild.me)
        if not (perms.view_channel and perms.send_messages and perms.embed_links):
            return await reporter.warn(
                f"I need **View Channel, Send Messages and Embed Links** in {channel.mention} "
                "to post the giveaway."
            )

        seconds = utils.parse_duration(duration_text)
        if seconds is None:
            return await reporter.warn("Enter a valid duration, e.g. `1d 2h 30m`, `12h` or `45m`.")
        if seconds < MIN_DURATION_SECONDS:
            return await reporter.warn(
                f"Giveaways must run for at least **{MIN_DURATION_SECONDS} seconds**."
            )
        if seconds > MAX_DURATION_SECONDS:
            return await reporter.warn("Giveaways can last at most **90 days**.")

        prize = prize.strip()
        if not (0 < len(prize) <= 200):
            return await reporter.warn("Prize descriptions can be **1–200** characters.")
        if not 1 <= winners <= MAX_WINNERS:
            return await reporter.warn(f"Winner count must be between **1** and **{MAX_WINNERS}**.")

        active = await self.bot.pool.fetchval(
            "SELECT count(*) FROM giveaways WHERE guild_id = $1 AND status = 'active'",
            guild.id,
        )
        if active >= MAX_ACTIVE_GIVEAWAYS:
            return await reporter.warn(
                f"This server already has **{MAX_ACTIVE_GIVEAWAYS}** active giveaways (the cap)."
            )

        ends_at = datetime.now(timezone.utc) + timedelta(seconds=seconds)
        # `message_id` is NOT NULL, so the Discord message must exist first.
        # This provisional row only renders the initial embed (id 0 in footer).
        provisional = {
            "id": 0,
            "guild_id": guild.id,
            "channel_id": channel.id,
            "message_id": 0,
            "host_ids": [host.id],
            "prize": prize,
            "description": None,
            "color": None,
            "image_url": None,
            "thumbnail_url": None,
            "winners": winners,
            "award_role_ids": [],
            "required_role_ids": [],
            "min_level": None,
            "max_level": None,
            "min_account_age_days": None,
            "min_stay_days": None,
            "status": "active",
            "winner_ids": [],
            "created_by": host.id,
            "ends_at": ends_at,
        }

        try:
            message = await channel.send(
                embed=self._build_embed(provisional), view=self.enter_view
            )
        except (discord.Forbidden, discord.HTTPException) as exc:
            logger.warning(f"Failed to post a giveaway in channel {channel.id}: {exc}")
            return await reporter.warn(
                f"I couldn't post the giveaway in {channel.mention}. "
                "Double-check my channel permissions there."
            )

        try:
            row = await self.bot.pool.fetchrow(
                "INSERT INTO giveaways (guild_id, channel_id, message_id, host_ids, prize, "
                "winners, ends_at, created_by) "
                "VALUES ($1, $2, $3, $4, $5, $6, $7, $8) RETURNING *",
                guild.id,
                channel.id,
                message.id,
                [host.id],
                prize,
                winners,
                ends_at,
                host.id,
            )
        except Exception as exc:
            logger.error(f"Giveaway row insert failed, removing message {message.id}: {exc}")
            try:
                await message.delete()
            except discord.HTTPException:
                pass
            return await reporter.warn("Something went wrong saving the giveaway. Please try again.")

        self._active_messages.add(message.id)
        self._wakeup.set()
        try:  # now that the row exists, show its real id in the footer
            await message.edit(embed=self._build_embed(row))
        except discord.HTTPException:
            pass
        await reporter.approve(f"Your giveaway is live: **[jump link]({message.jump_url})**")

    # --------------------------------------------------------------- ending  #

    async def _finish(self, giveaway_id: int, *, actor: str = "scheduler") -> int:
        """Atomically claim and draw a giveaway. Returns the winner count."""
        # Double-ending is impossible: the guard update wins exactly once.
        row = await self.bot.pool.fetchrow(
            "UPDATE giveaways SET status = 'ended', ended_at = now() "
            "WHERE id = $1 AND status = 'active' RETURNING *",
            giveaway_id,
        )
        if not row:
            return 0

        self._active_messages.discard(row["message_id"])
        task = self._embed_updates.pop(row["message_id"], None)
        if task:
            task.cancel()

        row = dict(row)
        winners = await self._draw_winners(row, row["winners"], reroll=False)
        logger.info(f"Giveaway {row['id']} ended ({actor}) with {len(winners)} winner(s)")
        return len(winners)

    async def _draw_winners(self, row, count: int, *, reroll: bool) -> List[int]:
        """Sample winners, re-render the embed and announce; returns winner ids."""
        guild = self.bot.get_guild(row["guild_id"])
        if guild is None:  # bot left the guild mid-processing
            return []

        entrant_ids = [
            entry["user_id"]
            for entry in await self.bot.pool.fetch(
                "SELECT user_id FROM giveaway_entries WHERE giveaway_id = $1", row["id"]
            )
        ]
        levels = await self._levels_for(row["guild_id"], entrant_ids)

        eligible_ids = [
            user_id
            for user_id in entrant_ids
            if (member := guild.get_member(user_id))
            and not self._entry_refusal(member, row, levels.get(user_id, 0))
        ]

        # Rerolls prefer people who haven't already won ("where possible").
        previous = set(row["winner_ids"] or []) if row["winner_ids"] else set()
        pool_ids = [uid for uid in eligible_ids if uid not in previous] if reroll else eligible_ids
        if not pool_ids and reroll:
            pool_ids = eligible_ids  # everyone already won -> allow repeats
        if not pool_ids:
            winners: List[int] = []
        else:
            winners = secrets.SystemRandom().sample(pool_ids, min(count, len(pool_ids)))

        await self.bot.pool.execute(
            "UPDATE giveaways SET winner_ids = $2 WHERE id = $1", row["id"], winners
        )
        row = {**row, "winner_ids": winners}  # Records are immutable; work on a dict.

        await self._edit_embed(row, ended=True)
        if winners:
            await self._announce(guild, row, winners, reroll=reroll)
            await self._award_roles(guild, winners, row["award_role_ids"] or [])
        return winners

    async def _levels_for(self, guild_id: int, user_ids: List[int]) -> Dict[int, int]:
        if not user_ids:
            return {}
        rows = await self.bot.pool.fetch(
            "SELECT user_id, level FROM level_users WHERE guild_id = $1 AND user_id = ANY($2::bigint[])",
            guild_id,
            user_ids,
        )
        return {row["user_id"]: row["level"] for row in rows}

    async def _entries_count(self, giveaway_id: int) -> int:
        return (
            await self.bot.pool.fetchval(
                "SELECT count(*) FROM giveaway_entries WHERE giveaway_id = $1", giveaway_id
            )
            or 0
        )

    # ------------------------------------------------------------ rendering  #

    def _requirements_text(self, row) -> str:
        lines: List[str] = []
        if row["required_role_ids"]:
            lines.append(
                "> One of: " + ", ".join(f"<@&{role_id}>" for role_id in row["required_role_ids"])
            )
        if row["min_level"]:
            lines.append(f"> Level {row['min_level']}+")
        if row["max_level"] is not None:
            lines.append(f"> At most level {row['max_level']}")
        if row["min_account_age_days"]:
            lines.append(f"> Account older than {row['min_account_age_days']} day(s)")
        if row["min_stay_days"]:
            lines.append(f"> In this server for {row['min_stay_days']} day(s)")
        return "\n".join(lines) if lines else "None"

    def _build_embed(self, row, *, entries: Optional[int] = None, ended: bool = False) -> Embed:
        """Render the canonical giveaway embed (active or after drawing)."""
        embed = Embed(
            title=row["prize"],
            description=row["description"],
            color=row["color"] or COLORS.neutral,
        )
        embed.add_field(
            name="Hosted by",
            value=", ".join(f"<@{host_id}>" for host_id in (row["host_ids"] or [])) or "Unknown",
            inline=True,
        )
        if ended:
            embed.add_field(
                name="Winners",
                value=", ".join(f"<@{winner_id}>" for winner_id in (row["winner_ids"] or []))
                or "No participants",
                inline=True,
            )
        else:
            embed.add_field(name="Winners", value=str(row["winners"]), inline=True)
            embed.add_field(name="Entries", value=str(entries or 0), inline=True)
        embed.add_field(name="Requirements", value=self._requirements_text(row), inline=False)
        embed.add_field(name="Ends", value=format_dt(row["ends_at"], "R"), inline=False)
        if row["image_url"]:
            embed.set_image(url=row["image_url"])
        if row["thumbnail_url"]:
            embed.set_thumbnail(url=row["thumbnail_url"])
        embed.set_footer(text=f"Giveaway ID {row['id']}" + (" • ended" if ended else ""))
        return embed

    async def _edit_embed(
        self,
        row,
        *,
        ended: bool = False,
        entries: Optional[int] = None,
        files: Optional[List[File]] = None,
        cancelled: bool = False,
    ) -> Optional[discord.Message]:
        """Re-render the giveaway message; ``None`` when it can't be edited."""
        guild = self.bot.get_guild(row["guild_id"])
        channel = self.bot.get_channel(row["channel_id"]) or (
            guild.get_channel(row["channel_id"]) if guild else None
        )
        if not isinstance(channel, TextChannel) or not row["message_id"]:
            logger.warning(f"Giveaway {row['id']} embed edit skipped (channel unavailable)")
            return None

        embed = self._build_embed(
            row,
            entries=entries
            if entries is not None
            else (None if ended else await self._entries_count(row["id"])),
            ended=ended,
        )
        if cancelled:
            embed.title = f"{row['prize']}, cancelled"
            embed.set_footer(text=f"Giveaway ID {row['id']} • cancelled")

        kwargs: Dict[str, Any] = {"embed": embed}
        if ended or cancelled:
            kwargs["view"] = None
        if files is not None:
            kwargs["attachments"] = files

        try:
            return await channel.get_partial_message(row["message_id"]).edit(**kwargs)
        except discord.NotFound:  # message deleted while the giveaway is live
            await self.bot.pool.execute(
                "UPDATE giveaways SET status = 'cancelled', ended_at = now() "
                "WHERE id = $1 AND status = 'active'",
                row["id"],
            )
            self._active_messages.discard(row["message_id"])
            logger.info(f"Giveaway {row['id']} message deleted, giveaway cancelled")
            return None
        except (discord.Forbidden, discord.HTTPException) as exc:
            logger.warning(f"Giveaway {row['id']} embed edit failed: {exc}")
            return None

    async def _set_media(
        self, row, column: str, data: bytes, filename: str
    ) -> bool:
        """Re-upload attachment bytes onto the giveaway message, then store its URL."""
        if column not in ("image_url", "thumbnail_url"):
            raise ValueError(f"Unknown media column: {column}")
        attachment_url = f"attachment://{filename}"
        row = {**row, column: attachment_url}
        message = await self._edit_embed(
            row, files=[File(io.BytesIO(data), filename=filename)]
        )
        if message is None or not message.attachments:
            return False
        url = message.attachments[0].url
        await self.bot.pool.execute(
            f"UPDATE giveaways SET {column} = $2 WHERE id = $1", row["id"], url
        )
        return True

    async def _announce(self, guild, row, winner_ids: List[int], *, reroll: bool) -> None:
        """Reply to the giveaway message and DM winners (best effort)."""
        members = [guild.get_member(user_id) for user_id in winner_ids]
        known = [member for member in members if member is not None]
        names = ", ".join(member.mention for member in known) or " ".join(
            f"<@{uid}>" for uid in winner_ids
        )
        content = (
            f"🔁 Reroll, new winner(s): {names}! You won **{row['prize']}**!"
            if reroll
            else f"🎉 Congratulations {names}, you won **{row['prize']}**!"
        )

        try:
            channel = self.bot.get_channel(row["channel_id"]) or guild.get_channel(row["channel_id"])
            if not isinstance(channel, TextChannel) or not row["message_id"]:
                return
            await channel.send(
                content=content,
                reference=discord.MessageReference(
                    message_id=row["message_id"],
                    channel_id=row["channel_id"],
                    guild_id=row["guild_id"],
                ),
                allowed_mentions=AllowedMentions(
                    everyone=False, roles=False, users=[m.id for m in known]
                ),
            )
        except (discord.Forbidden, discord.HTTPException) as exc:
            logger.warning(f"Giveaway {row['id']} winner announcement failed: {exc}")

        for member in known:
            try:
                await member.send(
                    embed=Embed(
                        title="You won a giveaway!",
                        description=(
                            f"You won **{row['prize']}** in **{escape_markdown(guild.name)}**! "
                            "Contact the giveaway host to claim it."
                        ),
                        color=COLORS.approve,
                    )
                )
            except (discord.Forbidden, discord.HTTPException):
                continue  # DMs closed, not an error

    def _hierarchy_ok(self, guild, role_ids: Sequence[int]) -> Tuple[List[int], List[int]]:
        """Split role ids into awardable and skipped (managed / above the bot)."""
        valid, skipped = [], []
        for role_id in role_ids or []:
            role = guild.get_role(role_id)
            if role is None or role.is_default() or role.managed or role >= guild.me.top_role:
                skipped.append(role_id)
            else:
                valid.append(role_id)
        return valid, skipped

    async def _award_roles(
        self, guild, winner_ids: Sequence[int], role_ids: Sequence[int]
    ) -> Tuple[int, int]:
        """Give prize roles to winners; re-verifies hierarchy at award time."""
        valid, skipped = self._hierarchy_ok(guild, role_ids)
        if skipped:
            logger.warning(
                f"Giveaway role award skipped unawardable roles {skipped} in guild {guild.id}"
            )
        if not valid:
            return 0, 0

        roles = [guild.get_role(role_id) for role_id in valid]
        roles = [role for role in roles if role is not None]
        added = failed = 0
        for user_id in winner_ids:
            member = guild.get_member(user_id)
            if member is None:  # winner left the server after winning
                continue
            try:
                await member.add_roles(*roles, reason="Engagement: giveaway prize roles")
                added += 1
            except (discord.Forbidden, discord.HTTPException) as exc:
                failed += 1
                logger.warning(f"Prize role award failed for {user_id}: {exc}")
        return added, failed

    # --------------------------------------------------------- row utilities  #

    async def _resolve(self, ctx: Context, message_link: str) -> Optional[dict]:
        """Resolve the giveaway referenced by a message link (or bare message id)."""
        ref = utils.parse_message_link(message_link)
        if not ref or (ref[0] is not None and ref[0] != ctx.guild.id):
            await ctx.warn("Provide a **message link** (or message id) of a giveaway in this server.")
            return None

        row = await self.bot.pool.fetchrow(
            "SELECT * FROM giveaways WHERE guild_id = $1 AND message_id = $2",
            ctx.guild.id,
            ref[2],
        )
        if not row:
            await ctx.warn("I couldn't find a giveaway matching that message link in this server.")
            return None
        return dict(row)

    async def _resolve_for_edit(self, ctx: Context, message_link: str) -> Optional[dict]:
        row = await self._resolve(ctx, message_link)
        if not row:
            return None
        if row["status"] == "cancelled":
            await ctx.warn("This giveaway was **cancelled** and can no longer be edited.")
            return None
        if row["status"] == "ended":
            await ctx.warn("This giveaway has **already ended** and can no longer be edited.")
            return None
        return row

    async def _update(self, row: dict, fields: Dict[str, Any]) -> Optional[dict]:
        """Persist an edited giveaway, refresh its embed and re-arm the scheduler."""
        keys = [key for key in fields if key in _UPDATE_WHITELIST]
        if not keys:
            return row
        sets = ", ".join(f"{key} = ${index}" for index, key in enumerate(keys, start=1))
        values = [fields[key] for key in keys]
        new_row = await self.bot.pool.fetchrow(
            # Column names come from _UPDATE_WHITELIST (no user input); values are bound.
            f"UPDATE giveaways SET {sets} WHERE id = ${len(keys) + 1} RETURNING *",
            *values,
            row["id"],
        )
        if not new_row:
            return None
        await self._edit_embed(new_row)
        self._wakeup.set()
        return dict(new_row)

    async def _resolve_media(self, ctx: Context, value, *, prefix: str):
        """Normalize an image/thumbnail edit into ``(url, bytes, filename)``.

        ``(None, None, None)`` clears the field. Attachment bytes are re-uploaded
        onto the giveaway message and the resulting CDN URL is stored, so no
        binary data lives in Postgres.
        """
        if value is None and ctx.message.attachments:
            value = ctx.message.attachments[0]

        if value is None:  # omitted argument -> clear the field
            return None, None, None

        if isinstance(value, discord.Attachment):
            if value.size > MAX_MEDIA_BYTES:
                await ctx.warn(
                    f"Embed media can be at most **{MAX_MEDIA_BYTES // 1_000_000} MB**."
                )
                return None
            try:
                data = await value.read()
            except discord.HTTPException as exc:
                logger.warning(f"Could not read giveaway attachment {value.filename}: {exc}")
                await ctx.warn("I couldn't download that attachment. Provide an image URL instead.")
                return None
            suffix = "".join(
                ch for ch in value.filename.rsplit(".", 1)[-1].lower() if ch.isalnum()
            )[:5] or "png"
            filename = f"giveaway-{prefix}-{secrets.token_hex(4)}.{suffix}"
            return f"attachment://{filename}", data, filename

        if isinstance(value, str) and value.startswith(("http://", "https://")):
            return value, None, None

        await ctx.warn("Provide an https image URL, attach a file, or omit the argument to clear it.")
        return None

    async def cancel(self, giveaway_id: int) -> bool:
        """Mark a giveaway cancelled without touching winners; False if not live anymore."""
        row = await self.bot.pool.fetchrow(
            "UPDATE giveaways SET status = 'cancelled', ended_at = now() "
            "WHERE id = $1 AND status = 'active' RETURNING *",
            giveaway_id,
        )
        if not row:
            return False
        self._active_messages.discard(row["message_id"])
        task = self._embed_updates.pop(row["message_id"], None)
        if task:
            task.cancel()
        self._wakeup.set()
        await self._edit_embed(row, cancelled=True)
        return True

    # -------------------------------------------------------------- listeners  #

    @commands.Cog.listener("on_raw_message_delete")
    async def on_giveaway_message_delete(self, payload: discord.RawMessageDeleteEvent) -> None:
        """Clean up state when a source or giveaway message is deleted."""
        star_posts = await self.bot.pool.fetch(
            "SELECT guild_id, board_message_id FROM starboard_posts WHERE channel_id=$1 AND message_id=$2",
            payload.channel_id, payload.message_id,
        )
        for post in star_posts:
            if post["board_message_id"]:
                settings = await self._starboard_settings(post["guild_id"])
                board = self.bot.get_channel(settings["channel_id"]) if settings and settings["channel_id"] else None
                if board is None and settings and settings["channel_id"]:
                    try:
                        board = await self.bot.fetch_channel(settings["channel_id"])
                    except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                        board = None
                if board:
                    try:
                        board_message = await board.fetch_message(post["board_message_id"])
                        await board_message.delete()
                    except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                        pass
        await self.bot.pool.execute(
            "DELETE FROM starboard_votes WHERE channel_id=$1 AND message_id=$2",
            payload.channel_id, payload.message_id,
        )
        await self.bot.pool.execute(
            "DELETE FROM starboard_posts WHERE channel_id=$1 AND message_id=$2",
            payload.channel_id, payload.message_id,
        )
        if not self._active_messages or payload.message_id not in self._active_messages:
            return
        task = self._embed_updates.pop(payload.message_id, None)
        if task:
            task.cancel()
        self._active_messages.discard(payload.message_id)
        row = await self.bot.pool.fetchrow(
            "UPDATE giveaways SET status = 'cancelled', ended_at = now() "
            "WHERE message_id = $1 AND status = 'active' RETURNING id, prize",
            payload.message_id,
        )
        if row:
            logger.info(f"Giveaway {row['id']} cancelled, its message was deleted")
            self._wakeup.set()

    @commands.Cog.listener("on_guild_channel_delete")
    async def on_giveaway_channel_delete(self, channel: discord.abc.GuildChannel) -> None:
        """Clean up state when a channel is deleted."""
        await self.bot.pool.execute(
            "DELETE FROM starboard_votes WHERE channel_id=$1", channel.id
        )
        await self.bot.pool.execute(
            "DELETE FROM starboard_posts WHERE channel_id=$1", channel.id
        )
        await self.bot.pool.execute(
            "DELETE FROM starboard_ignores WHERE guild_id=$1 AND target_id=$2 AND target_type='channel'",
            channel.guild.id, channel.id,
        )
        await self.bot.pool.execute(
            "UPDATE starboard_settings SET enabled=FALSE, channel_id=NULL WHERE guild_id=$1 AND channel_id=$2",
            channel.guild.id, channel.id,
        )
        rows = await self.bot.pool.fetch(
            "UPDATE giveaways SET status = 'cancelled', ended_at = now() "
            "WHERE guild_id = $1 AND channel_id = $2 AND status = 'active' "
            "RETURNING id, message_id",
            channel.guild.id,
            channel.id,
        )
        for row in rows:
            self._active_messages.discard(row["message_id"])
            task = self._embed_updates.pop(row["message_id"], None)
            if task:
                task.cancel()
            logger.info(f"Giveaway {row['id']} cancelled, its channel was deleted")
        self._wakeup.set()

    @commands.Cog.listener("on_guild_role_delete")
    async def on_giveaway_role_delete(self, role: Role) -> None:
        """A referenced role disappears -> drop it from live giveaways."""
        await self.bot.pool.execute(
            "UPDATE giveaways "
            "SET award_role_ids = array_remove(award_role_ids, $2), "
            "required_role_ids = array_remove(required_role_ids, $2) "
            "WHERE guild_id = $1 AND status = 'active'",
            role.guild.id,
            role.id,
        )

    # ---------------------------------------------------------------- caches #

    async def _settings_for(self, guild_id: int) -> LevelSettings:
        cached = self._settings.get(guild_id)
        if cached is not None:
            return cached
        row = await self.bot.pool.fetchrow(
            "SELECT * FROM level_settings WHERE guild_id = $1", guild_id
        )
        settings = LevelSettings.from_record(row) if row else LevelSettings.fallback()
        self._settings[guild_id] = settings
        return settings

    async def _load_ignored(self) -> None:
        rows = await self.bot.pool.fetch(
            "SELECT guild_id, target_id, target_type FROM level_ignored"
        )
        loaded: Dict[int, Dict[str, Set[int]]] = {}
        for row in rows:
            kind = row["target_type"] or "channel"
            loaded.setdefault(row["guild_id"], {}).setdefault(kind, set()).add(row["target_id"])
        self._ignored = loaded

    def _ignored_for(self, guild_id: int) -> Dict[str, Set[int]]:
        return self._ignored.setdefault(
            guild_id, {"channel": set(), "role": set(), "member": set()}
        )

    def _is_ignored(self, message: discord.Message) -> bool:
        ignored = self._ignored_for(message.guild.id)
        if message.channel.id in ignored["channel"]:
            return True
        if message.author.id in ignored["member"]:
            return True
        return bool({role.id for role in message.author.roles} & ignored["role"])

    async def _write_settings(self, guild_id: int, **fields) -> None:
        keys = [key for key in fields if key in _SETTINGS_COLUMNS]
        if not keys:
            return
        columns = ", ".join(keys)
        placeholders = ", ".join(f"${index}" for index in range(2, len(keys) + 2))
        updates = ", ".join(f"{key} = EXCLUDED.{key}" for key in keys)
        await self.bot.pool.execute(
            f"INSERT INTO level_settings (guild_id, {columns}) "
            f"VALUES ($1, {placeholders}) "
            f"ON CONFLICT (guild_id) DO UPDATE SET {updates}",
            guild_id,
            *[fields[key] for key in keys],
        )
        self._settings.pop(guild_id, None)

    # ----------------------------------------------------------- XP listener #

    @CogMeta.listener("on_message")
    async def on_message_for_xp(self, message: discord.Message) -> None:
        if message.guild is None or message.author.bot:
            return
        if not message.content and not message.attachments:
            return

        settings = await self._settings_for(message.guild.id)
        if not settings.enabled:
            return

        # Ignore commands so configuration does not farm XP.
        ctx = await self.bot.get_context(message)
        if ctx.valid:
            return
        if self._is_ignored(message):
            return

        key = (message.guild.id, message.author.id)
        now = time.monotonic()
        last = self._cooldowns.get(key)
        if last is not None and now - last < XP_COOLDOWN_SECONDS:
            return
        # Claim the cooldown synchronously, before any await, so a burst of
        # messages from the same member can only award once.
        self._cooldowns[key] = now
        if len(self._cooldowns) > COOLDOWN_PRUNE_THRESHOLD:
            cutoff = now - XP_COOLDOWN_SECONDS
            self._cooldowns = {
                k: v for k, v in self._cooldowns.items() if v >= cutoff
            }

        base = random.randint(XP_MIN, XP_MAX)
        gained = max(1, int(round(base * settings.xp_rate)))

        try:
            async with self.bot.pool.acquire() as connection:
                async with connection.transaction():
                    current = await connection.fetchrow(
                        "SELECT xp, level FROM level_users "
                        "WHERE guild_id = $1 AND user_id = $2 FOR UPDATE",
                        message.guild.id,
                        message.author.id,
                    )
                    old_xp = current["xp"] if current else 0
                    old_level = current["level"] if current else 0
                    new_xp = old_xp + gained
                    new_level = utils.level_for_total_xp(new_xp)
                    await connection.execute(
                        "INSERT INTO level_users "
                        "(guild_id, user_id, xp, level, messages, last_message_at) "
                        "VALUES ($1, $2, $3, $4, 1, now()) "
                        "ON CONFLICT (guild_id, user_id) DO UPDATE SET "
                        "xp = EXCLUDED.xp, level = EXCLUDED.level, "
                        "messages = level_users.messages + 1, last_message_at = now()",
                        message.guild.id,
                        message.author.id,
                        new_xp,
                        new_level,
                    )
        except Exception as exc:
            logger.error(f"XP award failed for {message.author.id} in {message.guild.id}: {exc}")
            return

        if new_level > old_level:
            try:
                await self._handle_level_up(message, settings, new_level, new_xp)
            except Exception as exc:  # a failed announcement never breaks chat
                logger.error(f"Level-up handling failed for {message.author.id}: {exc}")

    async def _handle_level_up(
        self,
        message: discord.Message,
        settings: LevelSettings,
        level: int,
        xp: int,
    ) -> None:
        member = message.author
        await self._apply_roles(member, level, settings.stack_roles)
        await self._deliver_level_up(message, settings, member, level, xp)

    async def _deliver_level_up(
        self,
        message: discord.Message,
        settings: LevelSettings,
        member: Member,
        level: int,
        xp: int,
    ) -> None:
        if settings.message_mode == "none":
            return
        opted_out = await self.bot.pool.fetchval(
            "SELECT 1 FROM level_notify_optout WHERE guild_id = $1 AND user_id = $2",
            member.guild.id,
            member.id,
        )
        if opted_out:
            return

        template = settings.message_template or DEFAULT_LEVELUP_MESSAGE
        rendered = utils.render_template(
            template,
            user=member,
            level=level,
            xp=xp,
            guild_name=member.guild.name,
        )

        kwargs: Dict[str, typing.Any] = {}
        if "{embed}" in template or "$v" in template:
            content, embed, view = await EmbedBuilder.to_object(
                EmbedBuilder.embed_replacement(member, rendered)
            )
            kwargs = {"content": content, "embed": embed}
            if view is not None and len(view.children):
                kwargs["view"] = view
        else:
            kwargs = {"content": rendered}

        allowed = discord.AllowedMentions(everyone=False, roles=False, users=[member])
        try:
            if settings.message_mode == "pm":
                await member.send(allowed_mentions=allowed, **kwargs)
            elif settings.message_mode == "context":
                await message.reply(
                    allowed_mentions=allowed, mention_author=False, **kwargs
                )
            else:  # "channel"
                await message.channel.send(allowed_mentions=allowed, **kwargs)
        except (discord.Forbidden, discord.HTTPException) as exc:
            logger.debug(f"Level-up message for {member.id} in {member.guild.id} skipped: {exc}")

    # ------------------------------------------------------------- role sync #

    async def _reward_roles(self, guild: discord.Guild) -> List[Tuple[int, int]]:
        rows = await self.bot.pool.fetch(
            "SELECT level, role_id FROM level_roles WHERE guild_id = $1 ORDER BY level",
            guild.id,
        )
        return [(row["level"], row["role_id"]) for row in rows]

    def _usable_role(self, guild: discord.Guild, role: Optional[Role]) -> bool:
        return bool(
            role is not None
            and not role.is_default()
            and not role.managed
            and role < guild.me.top_role
        )

    async def _apply_roles(self, member: Member, level: int, stack: bool) -> None:
        guild = member.guild
        rewards = await self._reward_roles(guild)
        if not rewards:
            return

        earned = [role_id for reward_level, role_id in rewards if reward_level <= level]
        target_ids = earned if stack else earned[-1:]

        to_add = [
            role
            for role_id in target_ids
            if (role := guild.get_role(role_id)) and self._usable_role(guild, role) and role not in member.roles
        ]
        to_remove = [] if stack else [
            role
            for reward_level, role_id in rewards
            if reward_level <= level
            and role_id not in target_ids
            and (role := guild.get_role(role_id))
            and self._usable_role(guild, role)
            and role in member.roles
        ]

        try:
            if to_add:
                await member.add_roles(*to_add, reason="Engagement: level reward")
            if to_remove:
                await member.remove_roles(*to_remove, reason="Engagement: level reward no longer stacked")
        except (discord.Forbidden, discord.HTTPException) as exc:
            logger.warning(f"Level role sync failed for {member.id} in {guild.id}: {exc}")

    # -------------------------------------------------------------- commands #

    @commands.group(
        name="levels",
        aliases=["level", "rank", "ranks"],
        invoke_without_command=True,
        description="View your rank card or another member's",
    )
    async def levels(self, ctx: Context, member: Optional[Member] = None):
        await self._rank_card(ctx, member or ctx.author)

    async def _rank_card(self, ctx: Context, member: Member) -> None:
        row = await self.bot.pool.fetchrow(
            "SELECT xp, level, messages FROM level_users "
            "WHERE guild_id = $1 AND user_id = $2",
            ctx.guild.id,
            member.id,
        )
        xp = row["xp"] if row else 0
        level = row["level"] if row else 0
        messages = row["messages"] if row else 0
        rank = (
            await self.bot.pool.fetchval(
                "SELECT count(*) FROM level_users "
                "WHERE guild_id = $1 AND xp > $2",
                ctx.guild.id,
                xp,
            )
            or 0
        ) + 1
        progress, needed = utils.progress_to_next_level(level, xp)
        filled = min(10, max(0, int((progress / needed) * 10)))
        bar = "█" * filled + "░" * (10 - filled)

        embed = Embed(
            title=f"{member.display_name}'s rank",
            color=COLORS.neutral,
            description=(
                f"{bar} **{progress:,} / {needed:,} XP** to level **{level + 1}**\n"
                f"Total XP: **{xp:,}**"
            ),
        )
        embed.set_thumbnail(url=member.display_avatar.url)
        embed.add_field(name="Rank", value=f"#{rank}", inline=True)
        embed.add_field(name="Level", value=str(level), inline=True)
        embed.add_field(name="Messages", value=f"{messages:,}", inline=True)
        await ctx.send(embed=embed)

    @levels.group(
        name="leaderboard",
        aliases=["top", "lb"],
        invoke_without_command=True,
        description="Show the server's XP leaderboard",
    )
    async def levels_leaderboard(self, ctx: Context):
        settings = await self._settings_for(ctx.guild.id)
        rows = await self.bot.pool.fetch(
            "SELECT user_id, xp, level FROM level_users "
            "WHERE guild_id = $1 AND xp > 0 ORDER BY xp DESC LIMIT $2",
            ctx.guild.id,
            LEADERBOARD_ROW_LIMIT,
        )
        if not rows:
            return await ctx.warn("Nobody has earned any **XP** in this server yet.")

        pages: List[Embed] = []
        for start in range(0, len(rows), LEADERBOARD_PAGE_SIZE):
            page = Embed(
                title=settings.leaderboard_title or "Leaderboard",
                color=COLORS.neutral,
                description="",
            )
            for offset, row in enumerate(rows[start : start + LEADERBOARD_PAGE_SIZE]):
                place = start + offset + 1
                medal = {1: "🥇", 2: "🥈", 3: "🥉"}.get(place, f"`#{place}`")
                page.description += (
                    f"{medal} <@{row['user_id']}>, level **{row['level']}** "
                    f"• **{row['xp']:,}** XP\n"  # type: ignore[operator]
                )
            pages.append(page)

        if len(pages) > 1:
            for index, page in enumerate(pages, start=1):
                page.set_footer(text=f"Page {index}/{len(pages)}")
        await ctx.paginate(pages)

    @levels_leaderboard.command(name="rename", aliases=["name"], description="Rename the leaderboard")
    @has_permissions(manage_guild=True)
    async def levels_leaderboard_rename(self, ctx: Context, *, title: str):
        title = title.strip()
        if not title or len(title) > 256:
            return await ctx.warn("Leaderboard titles must be **1–256** characters.")
        await self._write_settings(ctx.guild.id, leaderboard_title=title)
        await ctx.approve(f"The leaderboard is now called **{escape_markdown(title)}**.")

    @levels.command(name="roles", aliases=["rewards"], description="List the level role rewards")
    async def levels_roles(self, ctx: Context):
        rewards = await self._reward_roles(ctx.guild)
        if not rewards:
            return await ctx.warn(
                f"No **role rewards** are set up. Add one with `{ctx.clean_prefix}levels add <level> <role>`."
            )
        lines = []
        for level, role_id in rewards:
            role = ctx.guild.get_role(role_id)
            suffix = "" if role else " **(deleted role)**"
            lines.append(f"> Level **{level}** → <@&{role_id}>{suffix}")
        embed = Embed(title="Level role rewards", color=COLORS.neutral, description="\n".join(lines))
        await ctx.send(embed=embed)

    @levels.command(name="add", description="Add a role reward for reaching a level")
    @has_permissions(manage_guild=True, manage_roles=True)
    async def levels_add(self, ctx: Context, level: int, role: Role):
        if not 1 <= level <= MAX_LEVEL:
            return await ctx.warn(f"Levels must be between **1** and **{MAX_LEVEL}**.")
        if not self._usable_role(ctx.guild, role):
            return await ctx.warn("That role is **managed**, the **default role**, or above my top role.")
        existing = await self.bot.pool.fetchval(
            "SELECT role_id FROM level_roles WHERE guild_id = $1 AND level = $2",
            ctx.guild.id,
            level,
        )
        if existing:
            return await ctx.warn(
                f"Level **{level}** already has a reward, use `{ctx.clean_prefix}levels update {level} {role.name}`."
            )
        duplicate = await self.bot.pool.fetchval(
            "SELECT level FROM level_roles WHERE guild_id = $1 AND role_id = $2",
            ctx.guild.id,
            role.id,
        )
        if duplicate is not None:
            return await ctx.warn(f"{role.mention} is already the reward for level **{duplicate}**.")
        await self.bot.pool.execute(
            "INSERT INTO level_roles (guild_id, level, role_id) VALUES ($1, $2, $3)",
            ctx.guild.id,
            level,
            role.id,
        )
        await ctx.approve(f"Members now earn {role.mention} at level **{level}**.")

    @levels.command(name="remove", description="Remove a level role reward")
    @has_permissions(manage_guild=True, manage_roles=True)
    async def levels_remove(self, ctx: Context, level: int):
        role_id = await self.bot.pool.fetchval(
            "DELETE FROM level_roles WHERE guild_id = $1 AND level = $2 RETURNING role_id",
            ctx.guild.id,
            level,
        )
        if role_id is None:
            return await ctx.warn(f"There is no role reward for level **{level}**.")
        await ctx.approve(f"Removed the reward for level **{level}** (<@&{role_id}>).")

    @levels.command(name="update", description="Change the role reward for a level")
    @has_permissions(manage_guild=True, manage_roles=True)
    async def levels_update(self, ctx: Context, level: int, role: Role):
        if not self._usable_role(ctx.guild, role):
            return await ctx.warn("That role is **managed**, the **default role**, or above my top role.")
        duplicate = await self.bot.pool.fetchval(
            "SELECT level FROM level_roles WHERE guild_id = $1 AND role_id = $2 AND level <> $3",
            ctx.guild.id,
            role.id,
            level,
        )
        if duplicate is not None:
            return await ctx.warn(f"{role.mention} is already the reward for level **{duplicate}**.")
        updated = await self.bot.pool.fetchval(
            "UPDATE level_roles SET role_id = $3 WHERE guild_id = $1 AND level = $2 RETURNING role_id",
            ctx.guild.id,
            level,
            role.id,
        )
        if updated is None:
            return await ctx.warn(
                f"There is no reward for level **{level}**, add it with `{ctx.clean_prefix}levels add {level} {role.name}`."
            )
        await ctx.approve(f"Level **{level}** now awards {role.mention}.")

    @levels.command(name="unlock", aliases=["enable"], description="Enable leveling in this server")
    @has_permissions(manage_guild=True)
    async def levels_unlock(self, ctx: Context):
        await self._write_settings(ctx.guild.id, enabled=True)
        await ctx.approve("**Leveling** is now enabled, members will earn XP for chatting.")

    @levels.command(name="lock", aliases=["disable"], description="Disable leveling in this server")
    @has_permissions(manage_guild=True)
    async def levels_lock(self, ctx: Context):
        await self._write_settings(ctx.guild.id, enabled=False)
        await ctx.approve("**Leveling** is now disabled, XP will not be awarded.")

    @levels.command(name="config", aliases=["settings"], description="Show the leveling configuration")
    async def levels_config(self, ctx: Context):
        settings = await self._settings_for(ctx.guild.id)
        rewards = await self._reward_roles(ctx.guild)
        ignored = self._ignored_for(ctx.guild.id)
        ignored_count = sum(len(targets) for targets in ignored.values())
        template = settings.message_template or DEFAULT_LEVELUP_MESSAGE
        preview = template if len(template) <= 300 else template[:297] + "…"

        embed = Embed(title="Leveling configuration", color=COLORS.neutral)
        embed.add_field(
            name="Status", value="Enabled" if settings.enabled else "Disabled", inline=True
        )
        embed.add_field(name="XP rate", value=f"×{settings.xp_rate:g}", inline=True)
        embed.add_field(name="Stack roles", value="Yes" if settings.stack_roles else "No", inline=True)
        embed.add_field(name="Message mode", value=settings.message_mode, inline=True)
        embed.add_field(name="Role rewards", value=str(len(rewards)), inline=True)
        embed.add_field(name="Ignored targets", value=str(ignored_count), inline=True)
        embed.add_field(name="Level-up message", value=f"```{preview}```", inline=False)
        await ctx.send(embed=embed)

    # ------------------------------------------------------- level-up message #

    async def _show_message(self, ctx: Context) -> None:
        settings = await self._settings_for(ctx.guild.id)
        template = settings.message_template or DEFAULT_LEVELUP_MESSAGE
        embed = Embed(
            title="Level-up message",
            color=COLORS.neutral,
            description=f"**Mode:** `{settings.message_mode}`\n\n```{template}```",
        )
        embed.add_field(
            name="Variables",
            value=(
                "`{user.mention}`, `{user.name}`, `{user.avatar}`, "
                "`{guild.name}`, `{level}`, `{xp}`"
            ),
            inline=False,
        )
        embed.set_footer(text=f"Customize with {ctx.clean_prefix}levels message set <script>")
        await ctx.send(embed=embed)

    @levels.group(
        name="message",
        invoke_without_command=True,
        description="View or customize the level-up message",
    )
    async def levels_message(self, ctx: Context):
        await self._show_message(ctx)

    @levels_message.command(name="view", description="View the level-up message")
    async def levels_message_view(self, ctx: Context):
        await self._show_message(ctx)

    @levels_message.command(name="set", description="Set the level-up message (supports embed code)")
    @has_permissions(manage_guild=True)
    async def levels_message_set(self, ctx: Context, *, script: str):
        script = script.strip()
        if not script:
            return await ctx.warn("Provide a message or embed script.")
        if len(script) > 2000:
            return await ctx.warn("Level-up messages can be at most **2,000** characters.")
        await self._write_settings(ctx.guild.id, levelup_message=script)
        await ctx.approve("Updated the **level-up message**.")

    @levels_message.command(name="reset", description="Reset the level-up message to the default")
    @has_permissions(manage_guild=True)
    async def levels_message_reset(self, ctx: Context):
        await self._write_settings(ctx.guild.id, levelup_message=None)
        await ctx.approve("Reset the **level-up message** to the default.")

    @levels.command(name="messages", description="View the level-up message settings")
    async def levels_messages(self, ctx: Context):
        await self._show_message(ctx)

    # -------------------------------------------------------------- settings #

    @levels.command(name="sync", description="Re-apply role rewards to members")
    @has_permissions(manage_guild=True, manage_roles=True)
    async def levels_sync(self, ctx: Context, member: Optional[Member] = None):
        settings = await self._settings_for(ctx.guild.id)
        if member is not None:
            row = await self.bot.pool.fetchrow(
                "SELECT level FROM level_users WHERE guild_id = $1 AND user_id = $2",
                ctx.guild.id,
                member.id,
            )
            if not row:
                return await ctx.warn(f"{member.mention} has no **leveling data** yet.")
            async with ctx.typing():
                await self._apply_roles(member, row["level"], settings.stack_roles)
            return await ctx.approve(f"Re-applied role rewards for {member.mention}.")

        rows = await self.bot.pool.fetch(
            "SELECT user_id, level FROM level_users "
            "WHERE guild_id = $1 ORDER BY xp DESC LIMIT $2",
            ctx.guild.id,
            SYNC_MEMBER_LIMIT,
        )
        if not rows:
            return await ctx.warn("Nobody has **leveling data** in this server yet.")

        synced = 0
        async with ctx.typing():
            for row in rows:
                target = ctx.guild.get_member(row["user_id"])
                if target is None:
                    continue
                await self._apply_roles(target, row["level"], settings.stack_roles)
                synced += 1
        await ctx.approve(
            f"Re-applied role rewards for **{synced}** member(s)."
            + (f" (capped at the first {SYNC_MEMBER_LIMIT})" if len(rows) >= SYNC_MEMBER_LIMIT else "")
        )

    @levels.command(name="stackroles", description="Toggle whether lower role rewards are kept")
    @has_permissions(manage_guild=True)
    async def levels_stackroles(self, ctx: Context, state: Optional[bool] = None):
        settings = await self._settings_for(ctx.guild.id)
        value = (not settings.stack_roles) if state is None else state
        await self._write_settings(ctx.guild.id, stack_roles=value)
        await ctx.approve(
            "Members now **keep** every role reward they have earned."
            if value
            else "Members now only keep the **highest** role reward."
        )

    @levels.command(name="messagemode", aliases=["mode"], description="Where level-up messages are sent")
    @has_permissions(manage_guild=True)
    async def levels_messagemode(self, ctx: Context, mode: Optional[str] = None):
        if mode is None:
            settings = await self._settings_for(ctx.guild.id)
            return await ctx.send(
                embed=Embed(
                    title="Level-up message mode",
                    color=COLORS.neutral,
                    description=(
                        f"Current: `{settings.message_mode}`\n\n"
                        "`channel`, post in the channel the member leveled up in\n"
                        "`context`, reply to the member's message\n"
                        "`pm`, direct message the member\n"
                        "`none`, send nothing"
                    ),
                )
            )
        mode = mode.lower()
        if mode not in MESSAGE_MODES:
            return await ctx.warn("Choose one of: " + ", ".join(f"`{m}`" for m in MESSAGE_MODES))
        await self._write_settings(ctx.guild.id, message_mode=mode)
        await ctx.approve(f"Level-up messages will now be delivered via **{mode}**.")

    @levels.command(name="setrate", description="Set the XP multiplier")
    @has_permissions(manage_guild=True)
    async def levels_setrate(self, ctx: Context, rate: float):
        if not XP_RATE_MIN <= rate <= XP_RATE_MAX:
            return await ctx.warn(
                f"The XP rate must be between **{XP_RATE_MIN}** and **{XP_RATE_MAX}**."
            )
        await self._write_settings(ctx.guild.id, xp_rate=rate)
        await ctx.approve(f"The XP rate is now **×{rate:g}**.")

    # ----------------------------------------------------------------- ignore #

    def _target_kind(self, target) -> str:
        if isinstance(target, Role):
            return "role"
        if isinstance(target, Member):
            return "member"
        return "channel"

    async def _ignore_change(self, ctx: Context, target, add: bool) -> None:
        kind = self._target_kind(target)
        if add:
            await self.bot.pool.execute(
                "INSERT INTO level_ignored (guild_id, target_id, target_type) "
                "VALUES ($1, $2, $3) ON CONFLICT DO NOTHING",
                ctx.guild.id,
                target.id,
                kind,
            )
            self._ignored_for(ctx.guild.id).setdefault(kind, set()).add(target.id)
            await ctx.approve(f"{target.mention} is now **ignored** for XP.")
        else:
            removed = await self.bot.pool.fetchval(
                "DELETE FROM level_ignored "
                "WHERE guild_id = $1 AND target_id = $2 RETURNING target_id",
                ctx.guild.id,
                target.id,
            )
            if removed is None:
                return await ctx.warn(f"{target.mention} is **not** ignored.")
            self._ignored_for(ctx.guild.id).get(kind, set()).discard(target.id)
            await ctx.approve(f"{target.mention} is **no longer ignored** for XP.")

    async def _ignored_list(self, ctx: Context) -> None:
        ignored = self._ignored_for(ctx.guild.id)
        lines = []
        for kind, label in (("channel", "Channels"), ("role", "Roles"), ("member", "Members")):
            ids = sorted(ignored.get(kind, set()))
            if ids:
                lines.append(f"**{label}**\n" + ", ".join(f"<#{i}>" if kind == "channel" else f"<@{i}>" if kind == "member" else f"<@&{i}>" for i in ids))
        if not lines:
            return await ctx.warn("No channels, roles or members are **ignored** for XP.")
        await ctx.send(
            embed=Embed(title="Ignored for XP", color=COLORS.neutral, description="\n\n".join(lines))
        )

    @levels.group(
        name="ignore",
        invoke_without_command=True,
        description="Toggle XP ignore for a channel, role or member",
    )
    @has_permissions(manage_guild=True)
    async def levels_ignore(self, ctx: Context, target: Optional[IgnoreTarget] = None):
        if target is None:
            return await self._ignored_list(ctx)
        kind = self._target_kind(target)
        currently = target.id in self._ignored_for(ctx.guild.id).get(kind, set())
        await self._ignore_change(ctx, target, add=not currently)

    @levels_ignore.command(name="add", description="Ignore a channel, role or member for XP")
    @has_permissions(manage_guild=True)
    async def levels_ignore_add(self, ctx: Context, target: IgnoreTarget):
        await self._ignore_change(ctx, target, add=True)

    @levels_ignore.command(name="remove", description="Stop ignoring a target for XP")
    @has_permissions(manage_guild=True)
    async def levels_ignore_remove(self, ctx: Context, target: IgnoreTarget):
        await self._ignore_change(ctx, target, add=False)

    @levels_ignore.command(name="list", description="List ignored channels, roles and members")
    @has_permissions(manage_guild=True)
    async def levels_ignore_list(self, ctx: Context):
        await self._ignored_list(ctx)

    @levels.command(name="list", aliases=["ignored"], description="List ignored XP targets")
    @has_permissions(manage_guild=True)
    async def levels_list(self, ctx: Context):
        await self._ignored_list(ctx)

    # ---------------------------------------------------------- destructive  #

    @levels.command(name="reset", description="Reset leveling data for a member or the server")
    @has_permissions(manage_guild=True)
    async def levels_reset(self, ctx: Context, member: Optional[Member] = None):
        scope = member.mention if member else f"**every member** in {ctx.guild.name}"
        view = Confirm(ctx)
        view.message = await ctx.send(
            embed=Embed(
                color=COLORS.warn,
                description=(
                    f"{EMOJIS.WARN} {ctx.author.mention}: This will permanently reset "
                    f"XP and levels for {scope}. Confirm below."
                ),
            ),
            view=view,
        )
        await view.wait()
        if not view.value:
            return
        if member is not None:
            await self.bot.pool.execute(
                "DELETE FROM level_users WHERE guild_id = $1 AND user_id = $2",
                ctx.guild.id,
                member.id,
            )
            await ctx.approve(f"Reset leveling data for {member.mention}.")
        else:
            await self.bot.pool.execute(
                "DELETE FROM level_users WHERE guild_id = $1", ctx.guild.id
            )
            await ctx.approve("Reset leveling data for **every member**.")

    @levels.command(name="cleanup", description="Delete leveling data for members who left")
    @has_permissions(manage_guild=True)
    async def levels_cleanup(self, ctx: Context):
        if not ctx.guild.chunked:
            return await ctx.warn(
                "The member list isn't fully cached yet, try again in a moment."
            )
        view = Confirm(ctx)
        view.message = await ctx.send(
            embed=Embed(
                color=COLORS.warn,
                description=(
                    f"{EMOJIS.WARN} {ctx.author.mention}: This deletes leveling data for "
                    "members who are **no longer in the server**. Confirm below."
                ),
            ),
            view=view,
        )
        await view.wait()
        if not view.value:
            return
        member_ids = [member.id for member in ctx.guild.members]
        if not member_ids:  # never treat an empty cache as "everyone left"
            return await ctx.warn("I couldn't read the member list, try again in a moment.")
        deleted = await self.bot.pool.fetch(
            "DELETE FROM level_users "
            "WHERE guild_id = $1 AND NOT (user_id = ANY($2::bigint[])) RETURNING user_id",
            ctx.guild.id,
            member_ids,
        )
        await ctx.approve(f"Removed stale leveling data for **{len(deleted)}** member(s).")

    # ------------------------------------------------------- XP admin (top)  #

    async def _store_total_xp(self, member: Member, xp: int) -> int:
        level = utils.level_for_total_xp(xp)
        await self.bot.pool.execute(
            "INSERT INTO level_users (guild_id, user_id, xp, level) VALUES ($1, $2, $3, $4) "
            "ON CONFLICT (guild_id, user_id) DO UPDATE SET "
            "xp = EXCLUDED.xp, level = EXCLUDED.level",
            member.guild.id,
            member.id,
            xp,
            level,
        )
        return level

    @commands.command(name="setxp", description="Set a member's total XP")
    @has_permissions(manage_guild=True)
    async def setxp(self, ctx: Context, member: Member, amount: int):
        amount = max(0, amount)
        level = await self._store_total_xp(member, amount)
        settings = await self._settings_for(ctx.guild.id)
        await self._apply_roles(member, level, settings.stack_roles)
        await ctx.approve(
            f"Set {member.mention}'s XP to **{amount:,}** (level **{level}**)."
        )

    @commands.command(name="removexp", description="Remove XP from a member")
    @has_permissions(manage_guild=True)
    async def removexp(self, ctx: Context, member: Member, amount: int):
        current = (
            await self.bot.pool.fetchval(
                "SELECT xp FROM level_users WHERE guild_id = $1 AND user_id = $2",
                ctx.guild.id,
                member.id,
            )
            or 0
        )
        xp = max(0, current - max(0, amount))
        level = await self._store_total_xp(member, xp)
        settings = await self._settings_for(ctx.guild.id)
        await self._apply_roles(member, level, settings.stack_roles)
        await ctx.approve(
            f"Removed **{min(current, max(0, amount)):,}** XP from {member.mention} "
            f"(now **{xp:,}**, level **{level}**)."
        )

    @commands.command(name="setlevel", description="Set a member's level")
    @has_permissions(manage_guild=True)
    async def setlevel(self, ctx: Context, member: Member, level: int):
        if not 0 <= level <= MAX_LEVEL:
            return await ctx.warn(f"Levels must be between **0** and **{MAX_LEVEL}**.")
        xp = utils.total_xp_for_level(level)
        await self._store_total_xp(member, xp)
        settings = await self._settings_for(ctx.guild.id)
        await self._apply_roles(member, level, settings.stack_roles)
        await ctx.approve(
            f"Set {member.mention} to level **{level}** (**{xp:,}** XP)."
        )

    # -------------------------------------------------------------- listeners #

    @CogMeta.listener("on_guild_role_delete")
    async def on_level_role_delete(self, role: Role) -> None:
        await self.bot.pool.execute(
            "DELETE FROM level_roles WHERE guild_id = $1 AND role_id = $2",
            role.guild.id,
            role.id,
        )
