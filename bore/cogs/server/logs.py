"""Logs: event logging with per-event channels, ignores and retention hygiene.

Each guild maps event keys to channels in logs_config. The listener set posts
embeds into those channels through a cached "Bore Logs" webhook (falling back to
a normal channel send when manage_webhooks is unavailable); nothing is archived.
Retention only schedules a cache-cleanup tick that removes ignore rules for
members, roles and channels that no longer exist. It never touches Discord
messages.

This is a mixin merged into the Server cog (Server(PingOnJoinMixin,
WebhookMixin, FilterMixin, LogsMixin, CogMeta)). The owning cog calls
_ensure_logs_schema and _load_logs_cache from its own cog_load; the mixin does
not define __init__, cog_load or cog_unload.

Listener methods use unique attribute names with an explicit event name
(@commands.Cog.listener(name=...)) because CogMeta registers listeners by
method name and the parent cog already defines on_member_update and
on_guild_role_delete; FilterMixin also owns on_message.
"""

from __future__ import annotations

from collections import Counter
from datetime import timedelta
from typing import Any, Dict, List, Optional, Tuple, Union

import discord
from discord.ext import commands
from discord.utils import format_dt
from loguru import logger

from base.config import COLORS
from base.context import Context
from base.managers.predicates import has_permissions

EVENT_CATEGORIES: Dict[str, List[str]] = {
    "Messages": [
        "message_delete",
        "message_bulk_delete",
        "message_edit",
        "message_pin",
    ],
    "Members": [
        "member_join",
        "member_leave",
        "member_ban",
        "member_unban",
        "member_update",
    ],
    "Channels": ["channel_create", "channel_delete", "channel_update"],
    "Roles": ["role_create", "role_delete", "role_update"],
    "Server": ["guild_update", "emoji_update"],
    "Voice": ["voice_state"],
    "Invites": ["invite_create", "invite_delete"],
    "Threads": ["thread_create", "thread_delete", "thread_update"],
}

TARGET_TYPES = ("user", "role", "channel")
LOG_WEBHOOK_NAME = "Bore Logs"

_WORD_MAP = {
    "guild": "Server",
    "emoji": "Emoji",
    "voice": "Voice",
    "bulk": "Bulk",
    "delete": "Deleted",
    "create": "Created",
    "update": "Updated",
    "join": "Joined",
    "leave": "Left",
    "ban": "Banned",
    "unban": "Unbanned",
    "pin": "Pinned",
    "state": "State",
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS logs_config (
    guild_id BIGINT NOT NULL,
    event_key TEXT NOT NULL,
    channel_id BIGINT NOT NULL,
    PRIMARY KEY (guild_id, event_key)
);
CREATE INDEX IF NOT EXISTS logs_config_channel ON logs_config(guild_id, channel_id);

CREATE TABLE IF NOT EXISTS logs_ignore (
    guild_id BIGINT NOT NULL,
    target_type TEXT NOT NULL,
    target_id BIGINT NOT NULL,
    PRIMARY KEY (guild_id, target_type, target_id)
);

CREATE TABLE IF NOT EXISTS logs_disabled (
    guild_id BIGINT NOT NULL,
    event_key TEXT NOT NULL,
    PRIMARY KEY (guild_id, event_key)
);

CREATE TABLE IF NOT EXISTS logs_retention (
    guild_id BIGINT PRIMARY KEY,
    days INT NOT NULL DEFAULT 30
);
"""


def _chunks(items: List[Any], size: int):
    for index in range(0, len(items), size):
        yield items[index : index + size]


class _LogsBaseView(discord.ui.View):
    def __init__(self, ctx: Context, cog: "LogsMixin", timeout: float = 120) -> None:
        super().__init__(timeout=timeout)
        self.ctx = ctx
        self.cog = cog

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.ctx.author.id:
            await interaction.response.send_message(
                "Only the **command author** can use this menu.", ephemeral=True
            )
            return False
        return True


class _LogsSetupEventsView(_LogsBaseView):
    def __init__(self, ctx: Context, cog: "LogsMixin") -> None:
        super().__init__(ctx, cog)
        options = [
            discord.SelectOption(
                label=cog._log_human_event(key),
                value=key,
                description=category,
                default=True,
            )
            for category, keys in cog._log_event_categories().items()
            for key in keys
        ]
        select = discord.ui.Select(
            placeholder="Select the events to log",
            min_values=1,
            max_values=len(options),
            options=options,
        )
        select.callback = self._on_events
        self.add_item(select)
        self.select = select

    async def _on_events(self, interaction: discord.Interaction) -> None:
        selected = list(self.select.values)
        view = _LogsSetupChannelView(self.ctx, self.cog, selected)
        await interaction.response.edit_message(embed=view.embed, view=view)


class _LogsSetupChannelView(_LogsBaseView):
    def __init__(
        self, ctx: Context, cog: "LogsMixin", events: List[str]
    ) -> None:
        super().__init__(ctx, cog)
        self.events = events
        self.embed = discord.Embed(
            title="Log setup",
            color=COLORS.neutral,
            description=(
                f"**{len(events)}** event(s) selected.\n"
                "Choose the channel those events should post to."
            ),
        )
        select = discord.ui.ChannelSelect(
            placeholder="Select the log channel",
            channel_types=[discord.ChannelType.text, discord.ChannelType.news],
            min_values=1,
            max_values=1,
        )
        select.callback = self._on_channel
        self.add_item(select)
        self.select = select

    async def _on_channel(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None:
            return await interaction.response.send_message(
                "This menu only works in a server.", ephemeral=True
            )
        channel = interaction.guild.get_channel(self.select.values[0].id)
        if channel is None:
            return await interaction.response.send_message(
                "That channel is no longer available.", ephemeral=True
            )
        for key in self.events:
            await self.cog._log_set_channel(
                interaction.guild.id, key, channel.id
            )
        await self.cog._load_logs_cache(interaction.guild.id)
        embed = discord.Embed(
            title="Log setup complete",
            color=COLORS.approve,
            description=(
                f"**{len(self.events)}** event(s) now log to {channel.mention}."
            ),
        )
        await interaction.response.edit_message(embed=embed, view=None)


class _LogsPanelView(_LogsBaseView):
    def __init__(self, ctx: Context, cog: "LogsMixin") -> None:
        super().__init__(ctx, cog, timeout=180)
        self.guild = ctx.guild
        self.selected = {
            key
            for key in cog._log_all_event_keys()
            if cog._log_get_channel(self.guild.id, key) is not None
        }
        configured = cog._logs_config.get(self.guild.id, {})
        self.channel_id = next(iter(configured.values()), ctx.channel.id)
        self.channel_explicit = False

        self.event_select = discord.ui.Select(
            placeholder="Select the events to log",
            min_values=0,
            max_values=len(cog._log_all_event_keys()),
            options=self._options(),
            row=0,
        )
        self.event_select.callback = self._on_events
        self.add_item(self.event_select)

        self.channel_select = discord.ui.ChannelSelect(
            placeholder="Channel for enabled events",
            channel_types=[discord.ChannelType.text, discord.ChannelType.news],
            min_values=1,
            max_values=1,
            row=1,
        )
        self.channel_select.callback = self._on_channel
        self.add_item(self.channel_select)

    def _options(self) -> List[discord.SelectOption]:
        return [
            discord.SelectOption(
                label=self.cog._log_human_event(key),
                value=key,
                description=category,
                default=key in self.selected,
            )
            for category, keys in self.cog._log_event_categories().items()
            for key in keys
        ]

    def _refresh(self) -> None:
        self.event_select.options = self._options()

    async def _edit(self, interaction: discord.Interaction) -> None:
        if interaction.message is not None:
            await interaction.message.edit(
                embed=self.cog._log_panel_embed(self.guild), view=self
            )

    async def _on_events(self, interaction: discord.Interaction) -> None:
        self.selected = set(self.event_select.values)
        await interaction.response.defer()
        await self._edit(interaction)

    async def _on_channel(self, interaction: discord.Interaction) -> None:
        self.channel_id = self.channel_select.values[0].id
        self.channel_explicit = True
        await interaction.response.defer()
        await self._edit(interaction)

    @discord.ui.button(label="All On", style=discord.ButtonStyle.success, row=2)
    async def all_on(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        self.selected = set(self.cog._log_all_event_keys())
        self._refresh()
        await interaction.response.defer()
        await self._edit(interaction)

    @discord.ui.button(label="All Off", style=discord.ButtonStyle.secondary, row=2)
    async def all_off(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        self.selected = set()
        self._refresh()
        await interaction.response.defer()
        await self._edit(interaction)

    @discord.ui.button(label="Save", style=discord.ButtonStyle.primary, row=2)
    async def save(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        await self.cog._log_panel_apply(
            self.guild,
            self.selected,
            self.channel_id,
            rebind=self.channel_explicit,
        )
        channel = self.guild.get_channel(self.channel_id)
        target = channel.mention if channel else f"`{self.channel_id}`"
        detail = (
            f"existing channels kept, new events use {target}"
            if not self.channel_explicit
            else f"logging to {target}"
        )
        await interaction.response.send_message(
            f"Saved. **{len(self.selected)}** event(s) enabled, {detail}.",
            ephemeral=True,
        )
        await self._edit(interaction)


class _LogsClearView(_LogsBaseView):
    def __init__(self, ctx: Context, cog: "LogsMixin") -> None:
        super().__init__(ctx, cog, timeout=60)

    @discord.ui.button(label="Confirm", style=discord.ButtonStyle.danger)
    async def confirm(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        await self.cog._logs_clear_guild(interaction.guild)
        embed = discord.Embed(
            color=COLORS.approve,
            description="Every **log setting**, ignore rule and retention value was deleted.",
        )
        await interaction.response.edit_message(embed=embed, view=None)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        embed = discord.Embed(color=COLORS.neutral, description="**Clear** cancelled.")
        await interaction.response.edit_message(embed=embed, view=None)


class _LogsUnignoreAllView(_LogsBaseView):
    def __init__(self, ctx: Context, cog: "LogsMixin") -> None:
        super().__init__(ctx, cog, timeout=60)

    @discord.ui.button(label="Confirm", style=discord.ButtonStyle.danger)
    async def confirm(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        await self.cog._logs_unignore_all(interaction.guild)
        embed = discord.Embed(
            color=COLORS.approve,
            description="Every **log ignore rule** was removed.",
        )
        await interaction.response.edit_message(embed=embed, view=None)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        embed = discord.Embed(
            color=COLORS.neutral, description="**Unignore all** cancelled."
        )
        await interaction.response.edit_message(embed=embed, view=None)


class LogsMixin:
    """Event logging commands, dispatchers and the 23 event listeners."""

    # ---------------------------------------------------------------- schema #

    async def _ensure_logs_schema(self) -> None:
        await self.bot.pool.execute(SCHEMA)
        self._logs_register_scheduler()

    def _logs_register_scheduler(self) -> None:
        scheduler = getattr(self.bot, "scheduler", None)
        if scheduler is None:
            logger.warning("Logs: scheduler is unavailable, retention ticks disabled")
            return
        scheduler.handler("logs_retention_tick")(self._logs_retention_handler)

    async def _load_logs_cache(self, guild_id: int | None = None) -> None:
        # guild_id is None for a full boot load. When an int is given only that
        # guild's four tables are refetched, so one admin command does not
        # reload every other guild's rows.
        if guild_id is None:
            config_rows = await self.bot.pool.fetch(
                "SELECT guild_id, event_key, channel_id FROM logs_config"
            )
            ignore_rows = await self.bot.pool.fetch(
                "SELECT guild_id, target_type, target_id FROM logs_ignore"
            )
            retention_rows = await self.bot.pool.fetch(
                "SELECT guild_id, days FROM logs_retention"
            )
            disabled_rows = await self.bot.pool.fetch(
                "SELECT guild_id, event_key FROM logs_disabled"
            )
        else:
            config_rows = await self.bot.pool.fetch(
                "SELECT guild_id, event_key, channel_id FROM logs_config WHERE guild_id = $1",
                guild_id,
            )
            ignore_rows = await self.bot.pool.fetch(
                "SELECT guild_id, target_type, target_id FROM logs_ignore WHERE guild_id = $1",
                guild_id,
            )
            retention_rows = await self.bot.pool.fetch(
                "SELECT guild_id, days FROM logs_retention WHERE guild_id = $1",
                guild_id,
            )
            disabled_rows = await self.bot.pool.fetch(
                "SELECT guild_id, event_key FROM logs_disabled WHERE guild_id = $1",
                guild_id,
            )
        config: Dict[int, Dict[str, int]] = {}
        for row in config_rows:
            config.setdefault(row["guild_id"], {})[row["event_key"]] = row[
                "channel_id"
            ]
        ignore: Dict[int, Dict[str, set]] = {}
        for row in ignore_rows:
            entry = ignore.setdefault(
                row["guild_id"],
                {"user": set(), "role": set(), "channel": set()},
            )
            entry.setdefault(row["target_type"], set()).add(row["target_id"])
        retention = {
            row["guild_id"]: row["days"] for row in retention_rows
        }
        disabled: Dict[int, set] = {}
        for row in disabled_rows:
            disabled.setdefault(row["guild_id"], set()).add(row["event_key"])
        if guild_id is None:
            self._logs_config = config
            self._logs_ignore = ignore
            self._logs_retention = retention
            self._logs_disabled = disabled
            return
        # Scoped refresh: replace only this guild's slice, keep everyone else.
        self._logs_config = {
            k: v for k, v in getattr(self, "_logs_config", {}).items() if k != guild_id
        } | config
        self._logs_ignore = {
            k: v for k, v in getattr(self, "_logs_ignore", {}).items() if k != guild_id
        } | ignore
        self._logs_retention = {
            k: v for k, v in getattr(self, "_logs_retention", {}).items() if k != guild_id
        } | retention
        self._logs_disabled = {
            k: v for k, v in getattr(self, "_logs_disabled", {}).items() if k != guild_id
        } | disabled

    # --------------------------------------------------------------- helpers #

    def _log_event_categories(self) -> Dict[str, List[str]]:
        return {category: list(keys) for category, keys in EVENT_CATEGORIES.items()}

    def _log_all_event_keys(self) -> List[str]:
        return [
            key
            for keys in EVENT_CATEGORIES.values()
            for key in keys
        ]

    def _log_human_event(self, event_key: str) -> str:
        return " ".join(
            _WORD_MAP.get(part, part.capitalize())
            for part in event_key.split("_")
        )

    def _log_event_arg(self, event: str) -> str:
        key = (event or "").strip().lower()
        if key not in self._log_all_event_keys():
            raise commands.BadArgument(
                f"Unknown event `{event}`. Use `logs events` to list valid keys."
            )
        return key

    def _log_is_disabled(self, guild_id: int, event_key: str) -> bool:
        return event_key in self._logs_disabled.get(guild_id, set())

    def _log_get_channel(self, guild_id: int, event_key: str) -> Optional[int]:
        if self._log_is_disabled(guild_id, event_key):
            return None
        return self._logs_config.get(guild_id, {}).get(event_key)

    def _log_should_ignore(
        self,
        guild_id: int,
        *,
        user_id: Optional[int] = None,
        role_ids: Optional[List[int]] = None,
        channel_id: Optional[int] = None,
    ) -> bool:
        rules = self._logs_ignore.get(guild_id)
        if not rules:
            return False
        if user_id is not None and user_id in rules.get("user", ()):
            return True
        if channel_id is not None and channel_id in rules.get("channel", ()):
            return True
        ignored_roles = rules.get("role")
        if ignored_roles and role_ids:
            return any(role_id in ignored_roles for role_id in role_ids)
        return False

    async def _log_set_channel(
        self, guild_id: int, event_key: str, channel_id: int
    ) -> None:
        await self.bot.pool.execute(
            "INSERT INTO logs_config (guild_id, event_key, channel_id) "
            "VALUES ($1, $2, $3) ON CONFLICT (guild_id, event_key) "
            "DO UPDATE SET channel_id = EXCLUDED.channel_id",
            guild_id,
            event_key,
            channel_id,
        )
        await self.bot.pool.execute(
            "DELETE FROM logs_disabled WHERE guild_id = $1 AND event_key = $2",
            guild_id,
            event_key,
        )

    async def _log_disable_event(self, guild_id: int, event_key: str) -> None:
        await self.bot.pool.execute(
            "INSERT INTO logs_disabled (guild_id, event_key) VALUES ($1, $2) "
            "ON CONFLICT DO NOTHING",
            guild_id,
            event_key,
        )

    async def _log_enable_event(self, guild_id: int, event_key: str) -> None:
        await self.bot.pool.execute(
            "DELETE FROM logs_disabled WHERE guild_id = $1 AND event_key = $2",
            guild_id,
            event_key,
        )

    def _log_embed(
        self,
        *,
        title: str,
        color: int = COLORS.neutral,
        fields: Optional[List[Tuple[str, str, bool]]] = None,
        footer: Optional[str] = None,
        thumbnail: Optional[str] = None,
        image: Optional[str] = None,
    ) -> discord.Embed:
        embed = discord.Embed(
            title=(title or "")[:256],
            color=color,
            timestamp=discord.utils.utcnow(),
        )
        for name, value, inline in fields or []:
            embed.add_field(
                name=(str(name)[:256] or "\u200b"),
                value=(str(value)[:1024] or "\u200b"),
                inline=inline,
            )
        if footer:
            embed.set_footer(text=str(footer)[:2048])
        if thumbnail:
            embed.set_thumbnail(url=str(thumbnail))
        if image:
            embed.set_image(url=str(image))
        return embed

    def _log_webhook_cache(self) -> Dict[int, discord.Webhook]:
        cache = getattr(self, "_logs_webhooks", None)
        if cache is None:
            cache = {}
            self._logs_webhooks = cache
        return cache

    async def _log_resolve_webhook(
        self, channel: discord.TextChannel
    ) -> Optional[discord.Webhook]:
        cache = self._log_webhook_cache()
        webhook = cache.get(channel.id)
        if webhook is not None:
            return webhook

        try:
            hooks = await channel.webhooks()
        except (discord.Forbidden, discord.HTTPException) as exc:
            logger.warning(
                f"Logs: cannot list webhooks in channel {channel.id}: {exc}"
            )
            return None

        for hook in hooks:
            if hook.name == LOG_WEBHOOK_NAME and hook.token is not None:
                cache[channel.id] = hook
                return hook

        try:
            webhook = await channel.create_webhook(name=LOG_WEBHOOK_NAME)
        except (discord.Forbidden, discord.HTTPException) as exc:
            logger.warning(
                f"Logs: cannot create webhook in channel {channel.id}: {exc}"
            )
            return None
        cache[channel.id] = webhook
        return webhook

    async def _log_webhook_send(
        self, channel: discord.TextChannel, embed: discord.Embed
    ) -> Optional[discord.WebhookMessage]:
        cache = self._log_webhook_cache()
        for attempt in range(2):
            webhook = await self._log_resolve_webhook(channel)
            if webhook is None:
                return None
            try:
                return await webhook.send(embed=embed, wait=True)
            except discord.NotFound:
                cache.pop(channel.id, None)
                if attempt:
                    logger.warning(
                        f"Logs: webhook in channel {channel.id} is invalid"
                    )
                    return None
            except (discord.Forbidden, discord.HTTPException) as exc:
                logger.warning(
                    f"Logs: webhook send failed in channel {channel.id}: {exc}"
                )
                return None
        return None

    async def _log_send(
        self,
        guild: discord.Guild,
        event_key: str,
        embed: discord.Embed,
        *,
        user_id: Optional[int] = None,
        role_ids: Optional[List[int]] = None,
        channel_id: Optional[int] = None,
    ) -> Optional[Union[discord.Message, discord.WebhookMessage]]:
        cached_id = self._log_get_channel(guild.id, event_key)
        if cached_id is None:
            return None
        if self._log_should_ignore(
            guild.id,
            user_id=user_id,
            role_ids=role_ids,
            channel_id=channel_id,
        ):
            return None

        try:
            channel = guild.get_channel(cached_id)
            if channel is None:
                try:
                    channel = await guild.fetch_channel(cached_id)
                except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                    logger.warning(
                        f"Logs: channel {cached_id} is missing in guild {guild.id}"
                    )
                    return None
            if isinstance(channel, discord.TextChannel):
                message = await self._log_webhook_send(channel, embed)
                if message is not None:
                    return message
            return await channel.send(embed=embed)
        except (discord.Forbidden, discord.HTTPException) as exc:
            logger.warning(
                f"Logs: could not send {event_key} in guild {guild.id}: {exc}"
            )
            return None
        except Exception:
            logger.exception(f"Logs: unexpected dispatch failure for {event_key}")
            return None

    def _log_guild_id_from_object(self, obj: Any) -> Optional[int]:
        if isinstance(obj, discord.Guild):
            return obj.id
        if isinstance(obj, (discord.Member, discord.User)):
            guild = getattr(obj, "guild", None)
            return getattr(guild, "id", None)
        if isinstance(obj, discord.Role):
            return obj.guild.id
        if isinstance(obj, (discord.abc.GuildChannel, discord.Thread)):
            return obj.guild.id
        if isinstance(obj, discord.Message):
            return obj.guild.id if obj.guild else None
        if isinstance(obj, discord.Invite):
            return obj.guild.id if obj.guild else None
        if isinstance(obj, discord.VoiceState):
            channel = getattr(obj, "channel", None)
            guild = getattr(channel, "guild", None)
            return getattr(guild, "id", None)
        guild = getattr(obj, "guild", None)
        return getattr(guild, "id", None)

    async def _log_audit_actor(
        self,
        guild: discord.Guild,
        action: discord.AuditLogAction,
        target_id: int,
    ) -> Optional[discord.abc.User]:
        try:
            async for entry in guild.audit_logs(limit=5, action=action):
                target = entry.target
                if target is not None and getattr(target, "id", None) == target_id:
                    return entry.user
        except (discord.Forbidden, discord.HTTPException):
            return None
        return None

    def _log_channel_text(self, channel: Optional[Any]) -> str:
        if channel is None:
            return "None"
        return getattr(channel, "mention", getattr(channel, "name", str(channel)))

    def _log_member_text(self, user: Any) -> str:
        return f"{user.mention} (`{user.id}`)"

    def _log_panel_embed(self, guild: discord.Guild) -> discord.Embed:
        config = self._logs_config.get(guild.id, {})
        disabled = self._logs_disabled.get(guild.id, set())
        enabled = [key for key in config if key not in disabled]
        channels = sorted(set(config.values()))
        embed = discord.Embed(
            title="Log panel",
            color=COLORS.neutral,
            description=(
                "Use the event menu to choose what to log, the channel menu "
                "to choose where, then **Save**."
            ),
        )
        embed.add_field(name="Enabled", value=str(len(enabled)), inline=True)
        embed.add_field(
            name="Disabled",
            value=str(len(disabled & set(config))),
            inline=True,
        )
        embed.add_field(name="Channels", value=str(len(channels)), inline=True)
        return embed

    def _log_mock_embed(
        self,
        event_key: str,
        actor: discord.abc.User,
        channel: discord.abc.GuildChannel,
    ) -> discord.Embed:
        fields = [
            ("Event", f"`{event_key}`", True),
            ("Actor", self._log_member_text(actor), True),
            ("Channel", self._log_channel_text(channel), True),
            (
                "Detail",
                "Synthetic event generated by the **logs** command.",
                False,
            ),
        ]
        return self._log_embed(
            title=self._log_human_event(event_key),
            color=COLORS.neutral,
            fields=fields,
            footer="Synthetic log event",
        )

    # ---------------------------------------------------------- team tasks #

    async def _logs_cleanup_guild(self, guild: discord.Guild) -> int:
        rules = self._logs_ignore.get(guild.id)
        if not rules:
            return 0

        resolvers = {
            "user": guild.get_member,
            "role": guild.get_role,
            "channel": guild.get_channel,
        }
        removed = 0
        for target_type in TARGET_TYPES:
            ids = rules.get(target_type)
            if not ids:
                continue
            resolver = resolvers[target_type]
            for target_id in list(ids):
                if resolver(target_id) is not None:
                    continue
                ids.discard(target_id)
                await self.bot.pool.execute(
                    "DELETE FROM logs_ignore WHERE guild_id = $1 "
                    "AND target_type = $2 AND target_id = $3",
                    guild.id,
                    target_type,
                    target_id,
                )
                removed += 1

        if removed:
            await self._load_logs_cache(guild.id)
        return removed

    async def _logs_clear_guild(self, guild: discord.Guild) -> None:
        await self.bot.pool.execute(
            "DELETE FROM logs_config WHERE guild_id = $1", guild.id
        )
        await self.bot.pool.execute(
            "DELETE FROM logs_ignore WHERE guild_id = $1", guild.id
        )
        await self.bot.pool.execute(
            "DELETE FROM logs_disabled WHERE guild_id = $1", guild.id
        )
        await self.bot.pool.execute(
            "DELETE FROM logs_retention WHERE guild_id = $1", guild.id
        )
        scheduler = getattr(self.bot, "scheduler", None)
        if scheduler is not None:
            await scheduler.cancel_by_guild(guild.id, "logs_retention_tick")
        await self._load_logs_cache(guild.id)

    async def _logs_unignore_all(self, guild: discord.Guild) -> None:
        await self.bot.pool.execute(
            "DELETE FROM logs_ignore WHERE guild_id = $1", guild.id
        )
        await self._load_logs_cache(guild.id)

    async def _log_panel_apply(
        self,
        guild: discord.Guild,
        selected: set,
        channel_id: int,
        *,
        rebind: bool = False,
    ) -> None:
        configured = set(self._logs_config.get(guild.id, {}))
        for key in self._log_all_event_keys():
            if key in selected:
                if rebind or key not in configured:
                    await self._log_set_channel(guild.id, key, channel_id)
                else:
                    await self._log_enable_event(guild.id, key)
            elif key in configured:
                await self._log_disable_event(guild.id, key)
        await self._load_logs_cache(guild.id)

    async def _logs_retention_handler(
        self, bot: Any, payload: Dict[str, Any]
    ) -> None:
        raw = payload.get("guild_id")
        guild_id = int(raw) if raw is not None else None
        guild = bot.get_guild(guild_id) if guild_id else None
        if guild is None:
            return
        await self._logs_cleanup_guild(guild)
        days = self._logs_retention.get(guild.id)
        if not days:
            return
        await bot.scheduler.schedule(
            "logs_retention_tick",
            discord.utils.utcnow() + timedelta(days=days),
            {"guild_id": guild.id},
            guild.id,
        )

    # --------------------------------------------------------------- commands #

    @commands.group(
        name="logs",
        aliases=["log", "logging"],
        invoke_without_command=True,
        description="Configure event logging.",
        example="",
    )
    @has_permissions(manage_guild=True)
    @commands.guild_only()
    async def logs(self, ctx: Context):
        return await ctx.send_help(ctx.command)

    @logs.command(
        name="setup",
        aliases=[],
        description="Run the two-step log setup.",
        example="",
    )
    @has_permissions(manage_guild=True)
    @commands.guild_only()
    async def logs_setup(self, ctx: Context):
        embed = discord.Embed(
            title="Log setup",
            color=COLORS.neutral,
            description="Select the **events** you want to log.",
        )
        return await ctx.send(embed=embed, view=_LogsSetupEventsView(ctx, self))

    @logs.command(
        name="aio",
        aliases=[],
        description="Configure every event to one channel.",
        example="#logs",
    )
    @has_permissions(manage_guild=True)
    @commands.guild_only()
    async def logs_aio(
        self, ctx: Context, channel: discord.TextChannel
    ):
        keys = self._log_all_event_keys()
        for key in keys:
            await self._log_set_channel(ctx.guild.id, key, channel.id)
        await self._load_logs_cache(ctx.guild.id)
        return await ctx.approve(
            f"All **{len(keys)} events** now log to {channel.mention}."
        )

    @logs.command(
        name="disable",
        aliases=[],
        description="Disable every event, or one event by key.",
        example="message_delete",
    )
    @has_permissions(manage_guild=True)
    @commands.guild_only()
    async def logs_disable(
        self, ctx: Context, event: Optional[str] = None
    ):
        if event is None:
            await self.bot.pool.execute(
                "DELETE FROM logs_config WHERE guild_id = $1", ctx.guild.id
            )
            await self.bot.pool.execute(
                "DELETE FROM logs_disabled WHERE guild_id = $1", ctx.guild.id
            )
            await self._load_logs_cache(ctx.guild.id)
            return await ctx.approve("Every **event log** was disabled.")

        key = self._log_event_arg(event)
        if key not in self._logs_config.get(ctx.guild.id, {}):
            return await ctx.warn("Configure with `logs add` first.")
        await self._log_disable_event(ctx.guild.id, key)
        await self._load_logs_cache(ctx.guild.id)
        return await ctx.approve(
            f"The **{self._log_human_event(key)}** event is now **disabled**."
        )

    @logs.command(
        name="reload",
        aliases=[],
        description="Reload the log cache from the database.",
        example="",
    )
    @has_permissions(manage_guild=True)
    @commands.guild_only()
    async def logs_reload(self, ctx: Context):
        await self._load_logs_cache(ctx.guild.id)
        configs = sum(len(entry) for entry in self._logs_config.values())
        ignores = sum(
            len(ids)
            for entry in self._logs_ignore.values()
            for ids in entry.values()
        )
        return await ctx.approve(
            f"Reloaded **{configs}** event configs and **{ignores}** ignore rules."
        )

    @logs.command(
        name="config",
        aliases=[],
        description="Show the log configuration summary.",
        example="",
    )
    @has_permissions(manage_guild=True)
    @commands.guild_only()
    async def logs_config(self, ctx: Context):
        config = self._logs_config.get(ctx.guild.id, {})
        rules = self._logs_ignore.get(ctx.guild.id, {})
        ignore_count = sum(len(ids) for ids in rules.values())
        days = self._logs_retention.get(ctx.guild.id, 30)
        channels = sorted(set(config.values()))
        channel_text = (
            ", ".join(
                self._log_channel_text(ctx.guild.get_channel(cid))
                for cid in channels
            )
            or "None"
        )
        embed = discord.Embed(
            title="Log configuration",
            color=COLORS.neutral,
        )
        embed.add_field(name="Events configured", value=str(len(config)), inline=True)
        embed.add_field(name="Ignore rules", value=str(ignore_count), inline=True)
        embed.add_field(name="Retention", value=f"{days} days", inline=True)
        embed.add_field(name="Channels in use", value=channel_text[:1024], inline=False)
        return await ctx.send(embed=embed)

    @logs.command(
        name="add",
        aliases=[],
        description="Log one event to a channel.",
        example="message_delete #mod-logs",
    )
    @has_permissions(manage_guild=True)
    @commands.guild_only()
    async def logs_add(
        self,
        ctx: Context,
        event: str,
        channel: discord.TextChannel,
    ):
        key = self._log_event_arg(event)
        await self._log_set_channel(ctx.guild.id, key, channel.id)
        await self._load_logs_cache(ctx.guild.id)
        return await ctx.approve(
            f"**{self._log_human_event(key)}** will now log to {channel.mention}."
        )

    @logs.command(
        name="remove",
        aliases=[],
        description="Stop logging one event.",
        example="message_delete",
    )
    @has_permissions(manage_guild=True)
    @commands.guild_only()
    async def logs_remove(self, ctx: Context, event: str):
        key = self._log_event_arg(event)
        result = await self.bot.pool.execute(
            "DELETE FROM logs_config WHERE guild_id = $1 AND event_key = $2",
            ctx.guild.id,
            key,
        )
        await self.bot.pool.execute(
            "DELETE FROM logs_disabled WHERE guild_id = $1 AND event_key = $2",
            ctx.guild.id,
            key,
        )
        await self._load_logs_cache(ctx.guild.id)
        if result == "DELETE 0":
            return await ctx.warn(
                f"**{self._log_human_event(key)}** was not configured."
            )
        return await ctx.approve(
            f"**{self._log_human_event(key)}** is no longer logged."
        )

    @logs.command(
        name="enable",
        aliases=[],
        description="Re-enable one configured event.",
        example="message_delete",
    )
    @has_permissions(manage_guild=True)
    @commands.guild_only()
    async def logs_enable(self, ctx: Context, event: str):
        key = self._log_event_arg(event)
        if key not in self._logs_config.get(ctx.guild.id, {}):
            return await ctx.warn("Configure with `logs add` first.")
        await self.bot.pool.execute(
            "DELETE FROM logs_disabled WHERE guild_id = $1 AND event_key = $2",
            ctx.guild.id,
            key,
        )
        await self._load_logs_cache(ctx.guild.id)
        return await ctx.approve(
            f"**{self._log_human_event(key)}** is now **enabled**."
        )

    @logs.command(
        name="events",
        aliases=[],
        description="List every event and its channel.",
        example="",
    )
    @has_permissions(manage_guild=True)
    @commands.guild_only()
    async def logs_events(self, ctx: Context):
        config = self._logs_config.get(ctx.guild.id, {})
        disabled = self._logs_disabled.get(ctx.guild.id, set())
        embeds = []
        for category, keys in self._log_event_categories().items():
            lines = []
            for key in keys:
                if key in disabled and key in config:
                    state = "**Disabled**"
                elif key in config:
                    channel = ctx.guild.get_channel(config[key])
                    state = self._log_channel_text(channel)
                    if channel is None:
                        state = f"`{config[key]}`"
                else:
                    state = "Not configured"
                lines.append(f"`{key}` -> {state}")
            embeds.append(
                discord.Embed(
                    title=f"{category} events",
                    color=COLORS.neutral,
                    description="\n".join(lines),
                )
            )
        return await ctx.paginate(embeds)

    @logs.command(
        name="status",
        aliases=[],
        description="Show enabled, disabled and unconfigured counts.",
        example="",
    )
    @has_permissions(manage_guild=True)
    @commands.guild_only()
    async def logs_status(self, ctx: Context):
        config = set(self._logs_config.get(ctx.guild.id, {}))
        disabled = self._logs_disabled.get(ctx.guild.id, set()) & config
        all_keys = set(self._log_all_event_keys())
        enabled = config - disabled
        not_configured = all_keys - config
        rules = self._logs_ignore.get(ctx.guild.id, {})
        ignore_count = sum(len(ids) for ids in rules.values())

        embed = discord.Embed(title="Log status", color=COLORS.neutral)
        embed.add_field(name="Enabled", value=str(len(enabled)), inline=True)
        embed.add_field(name="Disabled", value=str(len(disabled)), inline=True)
        embed.add_field(
            name="Not configured", value=str(len(not_configured)), inline=True
        )
        embed.add_field(name="Ignore rules", value=str(ignore_count), inline=True)
        return await ctx.send(embed=embed)

    @logs.command(
        name="test",
        aliases=[],
        description="Send a synthetic event to the configured channel.",
        example="message_delete",
    )
    @has_permissions(manage_guild=True)
    @commands.guild_only()
    async def logs_test(self, ctx: Context, event: str):
        key = self._log_event_arg(event)
        embed = self._log_mock_embed(key, ctx.author, ctx.channel)
        role_ids = [role.id for role in getattr(ctx.author, "roles", [])]
        message = await self._log_send(
            ctx.guild,
            key,
            embed,
            user_id=ctx.author.id,
            role_ids=role_ids,
            channel_id=ctx.channel.id,
        )
        if message is None:
            return await ctx.warn(
                "That event is **not configured**, **disabled**, ignored or "
                "the log channel is **unreachable**."
            )
        return await ctx.approve(f"Test event sent: {message.jump_url}")

    @logs.command(
        name="preview",
        aliases=[],
        description="Preview an event embed in this channel.",
        example="message_delete",
    )
    @has_permissions(manage_guild=True)
    @commands.guild_only()
    async def logs_preview(self, ctx: Context, event: str):
        key = self._log_event_arg(event)
        embed = self._log_mock_embed(key, ctx.author, ctx.channel)
        embed.set_footer(text="Preview only - not sent to the log channel")
        await ctx.send(embed=embed)
        return await ctx.approve(
            "Preview shown above. **Not sent to the log channel.**"
        )

    @logs.command(
        name="panel",
        aliases=[],
        description="Toggle events from an interactive panel.",
        example="",
    )
    @has_permissions(manage_guild=True)
    @commands.guild_only()
    async def logs_panel(self, ctx: Context):
        return await ctx.send(
            embed=self._log_panel_embed(ctx.guild),
            view=_LogsPanelView(ctx, self),
        )

    @logs.command(
        name="stats",
        aliases=[],
        description="Show log usage statistics from cache.",
        example="",
    )
    @has_permissions(manage_guild=True)
    @commands.guild_only()
    async def logs_stats(self, ctx: Context):
        config = self._logs_config.get(ctx.guild.id, {})
        disabled = self._logs_disabled.get(ctx.guild.id, set()) & set(config)
        channels = set(config.values())
        rules = self._logs_ignore.get(ctx.guild.id, {})
        ignore_count = sum(len(ids) for ids in rules.values())

        global_counts: Counter = Counter()
        for guild_config in self._logs_config.values():
            global_counts.update(guild_config.keys())
        top = global_counts.most_common(5)
        top_text = (
            "\n".join(
                f"`{key}`: {count} guild(s)" for key, count in top
            )
            or "None"
        )

        embed = discord.Embed(title="Log statistics", color=COLORS.neutral)
        embed.add_field(
            name="Events configured", value=str(len(config)), inline=True
        )
        embed.add_field(name="Disabled", value=str(len(disabled)), inline=True)
        embed.add_field(
            name="Unique channels", value=str(len(channels)), inline=True
        )
        embed.add_field(name="Ignore rules", value=str(ignore_count), inline=True)
        embed.add_field(name="Top events", value=top_text[:1024], inline=False)
        return await ctx.send(embed=embed)

    @logs.command(
        name="retention",
        aliases=[],
        description="Set the cache-cleanup interval in days.",
        example="30",
    )
    @has_permissions(manage_guild=True)
    @commands.guild_only()
    async def logs_retention(self, ctx: Context, days: int):
        if not 1 <= days <= 365:
            return await ctx.warn("Use a **retention** between 1 and 365 days.")
        scheduler = getattr(self.bot, "scheduler", None)
        if scheduler is None:
            return await ctx.warn("The **scheduler** is unavailable.")

        await self.bot.pool.execute(
            "INSERT INTO logs_retention (guild_id, days) VALUES ($1, $2) "
            "ON CONFLICT (guild_id) DO UPDATE SET days = EXCLUDED.days",
            ctx.guild.id,
            days,
        )
        await self._load_logs_cache(ctx.guild.id)
        await scheduler.cancel_by_guild(ctx.guild.id, "logs_retention_tick")
        task_id = await scheduler.schedule(
            "logs_retention_tick",
            discord.utils.utcnow() + timedelta(days=days),
            {"guild_id": ctx.guild.id},
            ctx.guild.id,
        )
        return await ctx.approve(
            f"Retention is **{days} days**. Cleanup task `{task_id}` queued."
        )

    @logs.command(
        name="cleanup",
        aliases=[],
        description="Remove ignore rules for deleted targets.",
        example="",
    )
    @has_permissions(manage_guild=True)
    @commands.guild_only()
    async def logs_cleanup(self, ctx: Context):
        removed = await self._logs_cleanup_guild(ctx.guild)
        return await ctx.approve(
            f"**{removed}** stale ignore entr{'y' if removed == 1 else 'ies'} removed."
        )

    @logs.command(
        name="clear",
        aliases=[],
        description="Delete every log setting for this server.",
        example="",
    )
    @has_permissions(manage_guild=True)
    @commands.guild_only()
    async def logs_clear(self, ctx: Context):
        embed = discord.Embed(
            title="Clear log settings",
            color=COLORS.warn,
            description=(
                "This deletes **every event channel**, ignore rule and "
                "retention value for this server."
            ),
        )
        return await ctx.send(embed=embed, view=_LogsClearView(ctx, self))

    @logs.group(
        name="ignore",
        invoke_without_command=True,
        description="Ignore a user, role or channel in logs.",
        example="",
    )
    @has_permissions(manage_guild=True)
    @commands.guild_only()
    async def logs_ignore(self, ctx: Context):
        return await ctx.send_help(ctx.command)

    @logs_ignore.command(
        name="user",
        aliases=[],
        description="Ignore a member in logs.",
        example="@voby",
    )
    @has_permissions(manage_guild=True)
    @commands.guild_only()
    async def logs_ignore_user(
        self, ctx: Context, member: discord.Member
    ):
        result = await self.bot.pool.execute(
            "INSERT INTO logs_ignore (guild_id, target_type, target_id) "
            "VALUES ($1, 'user', $2) ON CONFLICT DO NOTHING",
            ctx.guild.id,
            member.id,
        )
        await self._load_logs_cache(ctx.guild.id)
        if result.split()[-1] == "0":
            return await ctx.warn(f"{member.mention} is already ignored.")
        return await ctx.approve(f"{member.mention} is now ignored in logs.")

    @logs_ignore.command(
        name="role",
        aliases=[],
        description="Ignore a role in logs.",
        example="@Moderator",
    )
    @has_permissions(manage_guild=True)
    @commands.guild_only()
    async def logs_ignore_role(self, ctx: Context, role: discord.Role):
        result = await self.bot.pool.execute(
            "INSERT INTO logs_ignore (guild_id, target_type, target_id) "
            "VALUES ($1, 'role', $2) ON CONFLICT DO NOTHING",
            ctx.guild.id,
            role.id,
        )
        await self._load_logs_cache(ctx.guild.id)
        if result.split()[-1] == "0":
            return await ctx.warn(f"{role.mention} is already ignored.")
        return await ctx.approve(f"{role.mention} is now ignored in logs.")

    @logs_ignore.command(
        name="channel",
        aliases=[],
        description="Ignore a channel in logs.",
        example="#general",
    )
    @has_permissions(manage_guild=True)
    @commands.guild_only()
    async def logs_ignore_channel(
        self, ctx: Context, channel: discord.TextChannel
    ):
        result = await self.bot.pool.execute(
            "INSERT INTO logs_ignore (guild_id, target_type, target_id) "
            "VALUES ($1, 'channel', $2) ON CONFLICT DO NOTHING",
            ctx.guild.id,
            channel.id,
        )
        await self._load_logs_cache(ctx.guild.id)
        if result.split()[-1] == "0":
            return await ctx.warn(f"{channel.mention} is already ignored.")
        return await ctx.approve(f"{channel.mention} is now ignored in logs.")

    @logs_ignore.command(
        name="list",
        aliases=[],
        description="List ignored users, roles and channels.",
        example="",
    )
    @has_permissions(manage_guild=True)
    @commands.guild_only()
    async def logs_ignore_list(self, ctx: Context):
        rules = self._logs_ignore.get(ctx.guild.id, {})
        sections = []
        for target_type in TARGET_TYPES:
            ids = rules.get(target_type)
            if not ids:
                continue
            lines = []
            for target_id in sorted(ids):
                if target_type == "user":
                    obj = ctx.guild.get_member(target_id)
                elif target_type == "role":
                    obj = ctx.guild.get_role(target_id)
                else:
                    obj = ctx.guild.get_channel(target_id)
                label = (
                    obj.mention if obj is not None else f"`{target_id}`"
                )
                lines.append(f"- {label} (`{target_id}`)")
            sections.append((target_type.upper(), lines))

        if not sections:
            return await ctx.warn("There are no **log ignore rules**.")

        embeds = []
        for title, lines in sections:
            for chunk in _chunks(lines, 15):
                embeds.append(
                    discord.Embed(
                        title=f"Ignored {title.lower()}",
                        color=COLORS.neutral,
                        description="\n".join(chunk),
                    )
                )
        return await ctx.paginate(embeds)

    @logs.group(
        name="unignore",
        invoke_without_command=True,
        description="Remove log ignore rules.",
        example="",
    )
    @has_permissions(manage_guild=True)
    @commands.guild_only()
    async def logs_unignore(self, ctx: Context):
        return await ctx.send_help(ctx.command)

    @logs_unignore.command(
        name="user",
        aliases=[],
        description="Stop ignoring a member in logs.",
        example="@voby",
    )
    @has_permissions(manage_guild=True)
    @commands.guild_only()
    async def logs_unignore_user(
        self, ctx: Context, member: discord.Member
    ):
        result = await self.bot.pool.execute(
            "DELETE FROM logs_ignore WHERE guild_id = $1 "
            "AND target_type = 'user' AND target_id = $2",
            ctx.guild.id,
            member.id,
        )
        await self._load_logs_cache(ctx.guild.id)
        if result == "DELETE 0":
            return await ctx.warn(f"{member.mention} is not ignored.")
        return await ctx.approve(f"{member.mention} is no longer ignored in logs.")

    @logs_unignore.command(
        name="role",
        aliases=[],
        description="Stop ignoring a role in logs.",
        example="@Moderator",
    )
    @has_permissions(manage_guild=True)
    @commands.guild_only()
    async def logs_unignore_role(self, ctx: Context, role: discord.Role):
        result = await self.bot.pool.execute(
            "DELETE FROM logs_ignore WHERE guild_id = $1 "
            "AND target_type = 'role' AND target_id = $2",
            ctx.guild.id,
            role.id,
        )
        await self._load_logs_cache(ctx.guild.id)
        if result == "DELETE 0":
            return await ctx.warn(f"{role.mention} is not ignored.")
        return await ctx.approve(f"{role.mention} is no longer ignored in logs.")

    @logs_unignore.command(
        name="channel",
        aliases=[],
        description="Stop ignoring a channel in logs.",
        example="#general",
    )
    @has_permissions(manage_guild=True)
    @commands.guild_only()
    async def logs_unignore_channel(
        self, ctx: Context, channel: discord.TextChannel
    ):
        result = await self.bot.pool.execute(
            "DELETE FROM logs_ignore WHERE guild_id = $1 "
            "AND target_type = 'channel' AND target_id = $2",
            ctx.guild.id,
            channel.id,
        )
        await self._load_logs_cache(ctx.guild.id)
        if result == "DELETE 0":
            return await ctx.warn(f"{channel.mention} is not ignored.")
        return await ctx.approve(
            f"{channel.mention} is no longer ignored in logs."
        )

    @logs_unignore.command(
        name="all",
        aliases=[],
        description="Remove every log ignore rule.",
        example="",
    )
    @has_permissions(manage_guild=True)
    @commands.guild_only()
    async def logs_unignore_all_cmd(self, ctx: Context):
        embed = discord.Embed(
            title="Remove all ignore rules",
            color=COLORS.warn,
            description="This removes **every** ignored user, role and channel.",
        )
        return await ctx.send(embed=embed, view=_LogsUnignoreAllView(ctx, self))

    # -------------------------------------------------------------- listeners #

    @commands.Cog.listener(name="on_message_delete")
    async def _logs_listener_message_delete(
        self, message: discord.Message
    ) -> None:
        try:
            guild = message.guild
            if guild is None or message.author.bot:
                return
            if self._log_get_channel(guild.id, "message_delete") is None:
                return
            content = discord.utils.escape_mentions(message.content or "")[:1000]
            embed = self._log_embed(
                title="Message Deleted",
                color=COLORS.deny,
                fields=[
                    ("Author", self._log_member_text(message.author), True),
                    ("Channel", message.channel.mention, True),
                    ("Content", content or "`No text content.`", False),
                ],
                thumbnail=message.author.display_avatar.url,
            )
            role_ids = [
                role.id for role in getattr(message.author, "roles", [])
            ]
            await self._log_send(
                guild,
                "message_delete",
                embed,
                user_id=message.author.id,
                role_ids=role_ids,
                channel_id=message.channel.id,
            )
        except Exception:
            logger.exception("Logs: on_message_delete failed")

    @commands.Cog.listener(name="on_bulk_message_delete")
    async def _logs_listener_bulk_delete(
        self, messages: List[discord.Message]
    ) -> None:
        try:
            if len(messages) < 2:
                return
            guild = messages[0].guild
            if guild is None:
                return
            if self._log_get_channel(guild.id, "message_bulk_delete") is None:
                return
            counter = Counter(message.author for message in messages)
            top = "\n".join(
                f"{author.mention}: {count}"
                for author, count in counter.most_common(5)
            )
            embed = self._log_embed(
                title="Bulk Message Delete",
                color=COLORS.deny,
                fields=[
                    ("Channel", messages[0].channel.mention, True),
                    ("Count", str(len(messages)), True),
                    ("Top authors", top or "None", False),
                ],
            )
            await self._log_send(
                guild,
                "message_bulk_delete",
                embed,
                channel_id=messages[0].channel.id,
            )
        except Exception:
            logger.exception("Logs: on_bulk_message_delete failed")

    @commands.Cog.listener(name="on_message_edit")
    async def _logs_listener_message_edit(
        self, before: discord.Message, after: discord.Message
    ) -> None:
        try:
            guild = before.guild
            if guild is None or before.author.bot:
                return
            if before.content == after.content:
                return
            if self._log_get_channel(guild.id, "message_edit") is None:
                return
            old = discord.utils.escape_mentions(before.content or "")[:1000]
            new = discord.utils.escape_mentions(after.content or "")[:1000]
            embed = self._log_embed(
                title="Message Edited",
                color=COLORS.warn,
                fields=[
                    ("Author", self._log_member_text(before.author), True),
                    ("Channel", before.channel.mention, True),
                    ("Before", old or "`No text content.`", False),
                    ("After", new or "`No text content.`", False),
                ],
            )
            role_ids = [
                role.id for role in getattr(before.author, "roles", [])
            ]
            await self._log_send(
                guild,
                "message_edit",
                embed,
                user_id=before.author.id,
                role_ids=role_ids,
                channel_id=before.channel.id,
            )
        except Exception:
            logger.exception("Logs: on_message_edit failed")

    @commands.Cog.listener(name="on_message")
    async def _logs_listener_message_pin(
        self, message: discord.Message
    ) -> None:
        try:
            guild = message.guild
            if guild is None:
                return
            if self._log_get_channel(guild.id, "message_pin") is None:
                return

            pin_types = {discord.MessageType.pins_add}
            remove_type = getattr(discord.MessageType, "pins_remove", None)
            if remove_type is not None:
                pin_types.add(remove_type)
            if message.type not in pin_types:
                return

            if remove_type is not None and message.type == remove_type:
                action = "Unpinned"
            else:
                action = (
                    "Unpinned"
                    if "unpin" in (message.content or "").lower()
                    else "Pinned"
                )

            embed = self._log_embed(
                title=f"Message {action}",
                color=COLORS.approve,
                fields=[
                    ("Actor", self._log_member_text(message.author), True),
                    ("Channel", message.channel.mention, True),
                    ("Action", action, True),
                ],
            )
            role_ids = [
                role.id for role in getattr(message.author, "roles", [])
            ]
            await self._log_send(
                guild,
                "message_pin",
                embed,
                user_id=message.author.id,
                role_ids=role_ids,
                channel_id=message.channel.id,
            )
        except Exception:
            logger.exception("Logs: on_message pin listener failed")

    @commands.Cog.listener(name="on_member_join")
    async def _logs_listener_member_join(
        self, member: discord.Member
    ) -> None:
        try:
            if member.bot:
                return
            guild = member.guild
            if self._log_get_channel(guild.id, "member_join") is None:
                return
            count = guild.member_count or len(guild.members)
            embed = self._log_embed(
                title="Member Joined",
                color=COLORS.approve,
                fields=[
                    ("Member", self._log_member_text(member), False),
                    ("Account created", format_dt(member.created_at, "R"), True),
                    ("Member count", str(count), True),
                ],
                thumbnail=member.display_avatar.url,
            )
            role_ids = [role.id for role in member.roles]
            await self._log_send(
                guild,
                "member_join",
                embed,
                user_id=member.id,
                role_ids=role_ids,
            )
        except Exception:
            logger.exception("Logs: on_member_join failed")

    @commands.Cog.listener(name="on_member_remove")
    async def _logs_listener_member_remove(
        self, member: discord.Member
    ) -> None:
        try:
            if member.bot:
                return
            guild = member.guild
            if self._log_get_channel(guild.id, "member_leave") is None:
                return
            joined = (
                format_dt(member.joined_at, "R")
                if member.joined_at
                else "Unknown"
            )
            roles = ", ".join(
                role.name
                for role in member.roles
                if role != guild.default_role
            ) or "None"
            embed = self._log_embed(
                title="Member Left",
                color=COLORS.deny,
                fields=[
                    ("Member", self._log_member_text(member), False),
                    ("Joined", joined, True),
                    ("Roles", roles[:1024], False),
                ],
                thumbnail=member.display_avatar.url,
            )
            role_ids = [role.id for role in member.roles]
            await self._log_send(
                guild,
                "member_leave",
                embed,
                user_id=member.id,
                role_ids=role_ids,
            )
        except Exception:
            logger.exception("Logs: on_member_remove failed")

    @commands.Cog.listener(name="on_member_ban")
    async def _logs_listener_member_ban(
        self, guild: discord.Guild, user: discord.User
    ) -> None:
        try:
            if self._log_get_channel(guild.id, "member_ban") is None:
                return
            moderator = await self._log_audit_actor(
                guild, discord.AuditLogAction.ban, user.id
            )
            embed = self._log_embed(
                title="Member Banned",
                color=COLORS.deny,
                fields=[
                    ("User", self._log_member_text(user), False),
                    (
                        "Moderator",
                        moderator.mention if moderator else "Unknown",
                        True,
                    ),
                ],
                thumbnail=user.display_avatar.url,
            )
            await self._log_send(
                guild,
                "member_ban",
                embed,
                user_id=user.id,
            )
        except Exception:
            logger.exception("Logs: on_member_ban failed")

    @commands.Cog.listener(name="on_member_unban")
    async def _logs_listener_member_unban(
        self, guild: discord.Guild, user: discord.User
    ) -> None:
        try:
            if self._log_get_channel(guild.id, "member_unban") is None:
                return
            moderator = await self._log_audit_actor(
                guild, discord.AuditLogAction.unban, user.id
            )
            embed = self._log_embed(
                title="Member Unbanned",
                color=COLORS.approve,
                fields=[
                    ("User", self._log_member_text(user), False),
                    (
                        "Moderator",
                        moderator.mention if moderator else "Unknown",
                        True,
                    ),
                ],
                thumbnail=user.display_avatar.url,
            )
            await self._log_send(
                guild,
                "member_unban",
                embed,
                user_id=user.id,
            )
        except Exception:
            logger.exception("Logs: on_member_unban failed")

    @commands.Cog.listener(name="on_member_update")
    async def _logs_listener_member_update(
        self, before: discord.Member, after: discord.Member
    ) -> None:
        try:
            guild = after.guild
            if self._log_get_channel(guild.id, "member_update") is None:
                return
            if (
                before.nick == after.nick
                and before.roles == after.roles
                and before.timed_out_until == after.timed_out_until
            ):
                return

            fields: List[Tuple[str, str, bool]] = []
            if before.nick != after.nick:
                fields.append(
                    (
                        "Nickname",
                        f"`{before.nick}` -> `{after.nick}`",
                        False,
                    )
                )

            before_roles = {
                role.id: role
                for role in before.roles
                if role != guild.default_role
            }
            after_roles = {
                role.id: role
                for role in after.roles
                if role != guild.default_role
            }
            added = [
                role.mention
                for role_id, role in after_roles.items()
                if role_id not in before_roles
            ]
            removed = [
                role.mention
                for role_id, role in before_roles.items()
                if role_id not in after_roles
            ]
            if added or removed:
                fields.append(
                    (
                        "Roles",
                        f"Added: {', '.join(added) or 'None'}\n"
                        f"Removed: {', '.join(removed) or 'None'}",
                        False,
                    )
                )

            if before.timed_out_until != after.timed_out_until:
                old = (
                    format_dt(before.timed_out_until, "R")
                    if before.timed_out_until
                    else "None"
                )
                new = (
                    format_dt(after.timed_out_until, "R")
                    if after.timed_out_until
                    else "None"
                )
                fields.append(("Timeout", f"{old} -> {new}", False))

            if not fields:
                return

            embed = self._log_embed(
                title="Member Updated",
                color=COLORS.warn,
                fields=[("Member", self._log_member_text(after), False)]
                + fields,
                thumbnail=after.display_avatar.url,
            )
            role_ids = [role.id for role in after.roles]
            await self._log_send(
                guild,
                "member_update",
                embed,
                user_id=after.id,
                role_ids=role_ids,
            )
        except Exception:
            logger.exception("Logs: on_member_update failed")

    @commands.Cog.listener(name="on_guild_channel_create")
    async def _logs_listener_channel_create(
        self, channel: discord.abc.GuildChannel
    ) -> None:
        try:
            guild = channel.guild
            if self._log_get_channel(guild.id, "channel_create") is None:
                return
            category = getattr(channel, "category", None)
            embed = self._log_embed(
                title="Channel Created",
                color=COLORS.approve,
                fields=[
                    ("Channel", channel.mention, True),
                    ("Type", str(channel.type), True),
                    (
                        "Category",
                        category.name if category else "None",
                        True,
                    ),
                ],
            )
            await self._log_send(
                guild,
                "channel_create",
                embed,
                channel_id=channel.id,
            )
        except Exception:
            logger.exception("Logs: on_guild_channel_create failed")

    @commands.Cog.listener(name="on_guild_channel_delete")
    async def _logs_listener_channel_delete(
        self, channel: discord.abc.GuildChannel
    ) -> None:
        try:
            guild = channel.guild
            if self._log_get_channel(guild.id, "channel_delete") is None:
                return
            category = getattr(channel, "category", None)
            embed = self._log_embed(
                title="Channel Deleted",
                color=COLORS.deny,
                fields=[
                    ("Channel", channel.name, True),
                    ("Type", str(channel.type), True),
                    (
                        "Category",
                        category.name if category else "None",
                        True,
                    ),
                ],
            )
            await self._log_send(
                guild,
                "channel_delete",
                embed,
                channel_id=channel.id,
            )
        except Exception:
            logger.exception("Logs: on_guild_channel_delete failed")

    @commands.Cog.listener(name="on_guild_channel_update")
    async def _logs_listener_channel_update(
        self,
        before: discord.abc.GuildChannel,
        after: discord.abc.GuildChannel,
    ) -> None:
        try:
            guild = after.guild
            if self._log_get_channel(guild.id, "channel_update") is None:
                return

            before_category = getattr(before, "category", None)
            after_category = getattr(after, "category", None)
            if (
                before.name == after.name
                and getattr(before, "topic", None)
                == getattr(after, "topic", None)
                and getattr(before, "slowmode_delay", 0)
                == getattr(after, "slowmode_delay", 0)
                and getattr(before, "nsfw", False)
                == getattr(after, "nsfw", False)
                and getattr(before_category, "id", None)
                == getattr(after_category, "id", None)
                and before.position == after.position
            ):
                return

            fields: List[Tuple[str, str, bool]] = []
            if before.name != after.name:
                fields.append(
                    ("Name", f"`{before.name}` -> `{after.name}`", True)
                )
            if getattr(before, "topic", None) != getattr(after, "topic", None):
                fields.append(
                    (
                        "Topic",
                        f"{getattr(before, 'topic', None)} -> "
                        f"{getattr(after, 'topic', None)}",
                        False,
                    )
                )
            if getattr(before, "slowmode_delay", 0) != getattr(
                after, "slowmode_delay", 0
            ):
                fields.append(
                    (
                        "Slowmode",
                        f"{getattr(before, 'slowmode_delay', 0)}s -> "
                        f"{getattr(after, 'slowmode_delay', 0)}s",
                        True,
                    )
                )
            if getattr(before, "nsfw", False) != getattr(
                after, "nsfw", False
            ):
                fields.append(
                    (
                        "NSFW",
                        f"{getattr(before, 'nsfw', False)} -> "
                        f"{getattr(after, 'nsfw', False)}",
                        True,
                    )
                )
            if getattr(before_category, "id", None) != getattr(
                after_category, "id", None
            ):
                fields.append(
                    (
                        "Category",
                        f"{before_category.name if before_category else 'None'} -> "
                        f"{after_category.name if after_category else 'None'}",
                        True,
                    )
                )
            if before.position != after.position:
                fields.append(
                    (
                        "Position",
                        f"{before.position} -> {after.position}",
                        True,
                    )
                )

            if not fields:
                return

            embed = self._log_embed(
                title="Channel Updated",
                color=COLORS.warn,
                fields=[
                    ("Channel", after.mention, True),
                ]
                + fields,
            )
            await self._log_send(
                guild,
                "channel_update",
                embed,
                channel_id=after.id,
            )
        except Exception:
            logger.exception("Logs: on_guild_channel_update failed")

    @commands.Cog.listener(name="on_guild_role_create")
    async def _logs_listener_role_create(
        self, role: discord.Role
    ) -> None:
        try:
            guild = role.guild
            if self._log_get_channel(guild.id, "role_create") is None:
                return
            embed = self._log_embed(
                title="Role Created",
                color=COLORS.approve,
                fields=[
                    ("Role", role.mention, True),
                    ("Name", role.name, True),
                    ("Color", str(role.color), True),
                ],
            )
            await self._log_send(
                guild,
                "role_create",
                embed,
                role_ids=[role.id],
            )
        except Exception:
            logger.exception("Logs: on_guild_role_create failed")

    @commands.Cog.listener(name="on_guild_role_delete")
    async def _logs_listener_role_delete(
        self, role: discord.Role
    ) -> None:
        try:
            guild = role.guild
            if self._log_get_channel(guild.id, "role_delete") is None:
                return
            embed = self._log_embed(
                title="Role Deleted",
                color=COLORS.deny,
                fields=[
                    ("Role", role.name, True),
                    ("Members affected", str(len(role.members)), True),
                ],
            )
            await self._log_send(
                guild,
                "role_delete",
                embed,
                role_ids=[role.id],
            )
        except Exception:
            logger.exception("Logs: on_guild_role_delete failed")

    @commands.Cog.listener(name="on_guild_role_update")
    async def _logs_listener_role_update(
        self, before: discord.Role, after: discord.Role
    ) -> None:
        try:
            guild = after.guild
            if self._log_get_channel(guild.id, "role_update") is None:
                return

            added_perms = [
                name
                for name, value in after.permissions
                if value and not getattr(before.permissions, name)
            ]
            removed_perms = [
                name
                for name, value in before.permissions
                if value and not getattr(after.permissions, name)
            ]
            if (
                before.name == after.name
                and before.color == after.color
                and before.hoist == after.hoist
                and before.mentionable == after.mentionable
                and not added_perms
                and not removed_perms
            ):
                return

            fields: List[Tuple[str, str, bool]] = []
            if before.name != after.name:
                fields.append(
                    ("Name", f"`{before.name}` -> `{after.name}`", True)
                )
            if before.color != after.color:
                fields.append(
                    (
                        "Color",
                        f"`{before.color}` -> `{after.color}`",
                        True,
                    )
                )
            if before.hoist != after.hoist:
                fields.append(
                    ("Hoist", f"{before.hoist} -> {after.hoist}", True)
                )
            if before.mentionable != after.mentionable:
                fields.append(
                    (
                        "Mentionable",
                        f"{before.mentionable} -> {after.mentionable}",
                        True,
                    )
                )
            if added_perms or removed_perms:
                fields.append(
                    (
                        "Permissions",
                        f"Added: {', '.join(added_perms[:5]) or 'None'}\n"
                        f"Removed: {', '.join(removed_perms[:5]) or 'None'}",
                        False,
                    )
                )

            if not fields:
                return

            embed = self._log_embed(
                title="Role Updated",
                color=COLORS.warn,
                fields=[("Role", after.mention, True)] + fields,
            )
            await self._log_send(
                guild,
                "role_update",
                embed,
                role_ids=[after.id],
            )
        except Exception:
            logger.exception("Logs: on_guild_role_update failed")

    @commands.Cog.listener(name="on_guild_update")
    async def _logs_listener_guild_update(
        self, before: discord.Guild, after: discord.Guild
    ) -> None:
        try:
            if self._log_get_channel(after.id, "guild_update") is None:
                return

            def asset_url(asset: Optional[discord.Asset]) -> Optional[str]:
                return asset.url if asset else None

            checks = [
                ("Name", before.name, after.name, True),
                (
                    "Icon",
                    asset_url(before.icon),
                    asset_url(after.icon),
                    True,
                ),
                (
                    "Banner",
                    asset_url(before.banner),
                    asset_url(after.banner),
                    True,
                ),
                (
                    "Splash",
                    asset_url(before.splash),
                    asset_url(after.splash),
                    True,
                ),
                (
                    "Vanity URL",
                    before.vanity_url_code,
                    after.vanity_url_code,
                    True,
                ),
                (
                    "AFK channel",
                    before.afk_channel.name if before.afk_channel else None,
                    after.afk_channel.name if after.afk_channel else None,
                    True,
                ),
                ("AFK timeout", before.afk_timeout, after.afk_timeout, True),
                (
                    "Verification",
                    str(before.verification_level),
                    str(after.verification_level),
                    True,
                ),
            ]
            fields = [
                (label, f"{old} -> {new}", inline)
                for label, old, new, inline in checks
                if old != new
            ]
            if not fields:
                return

            icon_changed = asset_url(before.icon) != asset_url(after.icon)
            embed = self._log_embed(
                title="Server Updated",
                color=COLORS.warn,
                fields=fields,
                thumbnail=asset_url(after.icon) if icon_changed else None,
            )
            await self._log_send(after, "guild_update", embed)
        except Exception:
            logger.exception("Logs: on_guild_update failed")

    @commands.Cog.listener(name="on_guild_emojis_update")
    async def _logs_listener_emoji_update(
        self,
        guild: discord.Guild,
        before: List[discord.Emoji],
        after: List[discord.Emoji],
    ) -> None:
        try:
            if self._log_get_channel(guild.id, "emoji_update") is None:
                return
            before_ids = {emoji.id for emoji in before}
            after_ids = {emoji.id for emoji in after}
            added = [emoji for emoji in after if emoji.id not in before_ids]
            removed = [emoji for emoji in before if emoji.id not in after_ids]
            if not added and not removed:
                return

            fields: List[Tuple[str, str, bool]] = []
            if added:
                fields.append(
                    (
                        "Added",
                        "\n".join(f"{emoji.name} {emoji}" for emoji in added),
                        False,
                    )
                )
            if removed:
                fields.append(
                    (
                        "Removed",
                        "\n".join(emoji.name for emoji in removed),
                        False,
                    )
                )
            embed = self._log_embed(
                title="Emoji Updated",
                color=COLORS.warn,
                fields=fields,
            )
            await self._log_send(guild, "emoji_update", embed)
        except Exception:
            logger.exception("Logs: on_guild_emojis_update failed")

    @commands.Cog.listener(name="on_voice_state_update")
    async def _logs_listener_voice_state(
        self,
        member: discord.Member,
        before: discord.VoiceState,
        after: discord.VoiceState,
    ) -> None:
        try:
            guild = member.guild
            if self._log_get_channel(guild.id, "voice_state") is None:
                return
            if (
                before.channel == after.channel
                and before.self_mute == after.self_mute
                and before.self_deaf == after.self_deaf
                and before.mute == after.mute
                and before.deaf == after.deaf
            ):
                return

            actions = []
            if before.channel != after.channel:
                if before.channel is None and after.channel is not None:
                    actions.append(f"joined {after.channel.mention}")
                elif after.channel is None and before.channel is not None:
                    actions.append(f"left {before.channel.mention}")
                else:
                    actions.append(
                        f"moved {before.channel.mention} -> "
                        f"{after.channel.mention}"
                    )
            if before.mute != after.mute:
                actions.append(
                    "server muted" if after.mute else "server unmuted"
                )
            if before.deaf != after.deaf:
                actions.append(
                    "server deafened" if after.deaf else "server undeafened"
                )
            if before.self_mute != after.self_mute:
                actions.append("self-muted" if after.self_mute else "self-unmuted")
            if before.self_deaf != after.self_deaf:
                actions.append(
                    "self-deafened" if after.self_deaf else "self-undeafened"
                )

            embed = self._log_embed(
                title="Voice State Updated",
                color=COLORS.warn,
                fields=[
                    ("Member", self._log_member_text(member), False),
                    ("Action", "\n".join(actions) or "Unknown", False),
                ],
                thumbnail=member.display_avatar.url,
            )
            channel = after.channel or before.channel
            role_ids = [role.id for role in member.roles]
            await self._log_send(
                guild,
                "voice_state",
                embed,
                user_id=member.id,
                role_ids=role_ids,
                channel_id=channel.id if channel else None,
            )
        except Exception:
            logger.exception("Logs: on_voice_state_update failed")

    @commands.Cog.listener(name="on_invite_create")
    async def _logs_listener_invite_create(
        self, invite: discord.Invite
    ) -> None:
        try:
            guild = invite.guild
            if guild is None:
                return
            if self._log_get_channel(guild.id, "invite_create") is None:
                return
            code = getattr(
                invite, "url", f"https://discord.gg/{invite.code}"
            )
            channel = invite.channel
            expires = (
                format_dt(invite.expires_at, "R")
                if invite.expires_at
                else "Never"
            )
            embed = self._log_embed(
                title="Invite Created",
                color=COLORS.approve,
                fields=[
                    ("Code", code, True),
                    ("Channel", self._log_channel_text(channel), True),
                    (
                        "Inviter",
                        invite.inviter.mention if invite.inviter else "Unknown",
                        True,
                    ),
                    (
                        "Max uses",
                        str(invite.max_uses or "Unlimited"),
                        True,
                    ),
                    ("Expires", expires, True),
                ],
            )
            await self._log_send(
                guild,
                "invite_create",
                embed,
                channel_id=channel.id if channel else None,
            )
        except Exception:
            logger.exception("Logs: on_invite_create failed")

    @commands.Cog.listener(name="on_invite_delete")
    async def _logs_listener_invite_delete(
        self, invite: discord.Invite
    ) -> None:
        try:
            guild = invite.guild
            if guild is None:
                return
            if self._log_get_channel(guild.id, "invite_delete") is None:
                return
            channel = invite.channel
            embed = self._log_embed(
                title="Invite Deleted",
                color=COLORS.deny,
                fields=[
                    ("Code", invite.code, True),
                    ("Channel", self._log_channel_text(channel), True),
                ],
            )
            await self._log_send(
                guild,
                "invite_delete",
                embed,
                channel_id=channel.id if channel else None,
            )
        except Exception:
            logger.exception("Logs: on_invite_delete failed")

    @commands.Cog.listener(name="on_thread_create")
    async def _logs_listener_thread_create(
        self, thread: discord.Thread
    ) -> None:
        try:
            guild = thread.guild
            if self._log_get_channel(guild.id, "thread_create") is None:
                return
            owner = (
                thread.owner.mention
                if thread.owner
                else f"`{thread.owner_id}`"
            )
            embed = self._log_embed(
                title="Thread Created",
                color=COLORS.approve,
                fields=[
                    ("Thread", thread.mention, True),
                    ("Parent", self._log_channel_text(thread.parent), True),
                    ("Owner", owner, True),
                ],
            )
            await self._log_send(
                guild,
                "thread_create",
                embed,
                channel_id=thread.parent_id,
            )
        except Exception:
            logger.exception("Logs: on_thread_create failed")

    @commands.Cog.listener(name="on_thread_delete")
    async def _logs_listener_thread_delete(
        self, thread: discord.Thread
    ) -> None:
        try:
            guild = thread.guild
            if self._log_get_channel(guild.id, "thread_delete") is None:
                return
            embed = self._log_embed(
                title="Thread Deleted",
                color=COLORS.deny,
                fields=[
                    ("Thread", thread.name, True),
                    ("Parent", self._log_channel_text(thread.parent), True),
                ],
            )
            await self._log_send(
                guild,
                "thread_delete",
                embed,
                channel_id=thread.parent_id,
            )
        except Exception:
            logger.exception("Logs: on_thread_delete failed")

    @commands.Cog.listener(name="on_thread_update")
    async def _logs_listener_thread_update(
        self, before: discord.Thread, after: discord.Thread
    ) -> None:
        try:
            guild = after.guild
            if self._log_get_channel(guild.id, "thread_update") is None:
                return
            if (
                before.name == after.name
                and before.archived == after.archived
                and before.locked == after.locked
            ):
                return

            fields: List[Tuple[str, str, bool]] = []
            if before.name != after.name:
                fields.append(
                    ("Name", f"`{before.name}` -> `{after.name}`", True)
                )
            if before.archived != after.archived:
                fields.append(
                    ("Archived", f"{before.archived} -> {after.archived}", True)
                )
            if before.locked != after.locked:
                fields.append(
                    ("Locked", f"{before.locked} -> {after.locked}", True)
                )
            if not fields:
                return

            embed = self._log_embed(
                title="Thread Updated",
                color=COLORS.warn,
                fields=[("Thread", after.mention, True)] + fields,
            )
            await self._log_send(
                guild,
                "thread_update",
                embed,
                channel_id=after.parent_id,
            )
        except Exception:
            logger.exception("Logs: on_thread_update failed")
