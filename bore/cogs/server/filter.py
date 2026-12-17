"""Hybrid message filter: Discord Automod plus client-side detection.

Filters split into two backends:

* automod - word, invites, spam, mentions. Discord evaluates these and applies
  the rule action itself. The bot only reflects configuration into ``[bore]``
  owned rules and logs ``on_automod_action`` events.
* client  - caps, emoji, walloftext and (by default) links. Python evaluates
  every message and applies the configured punishment.

``links`` can be moved between backends with ``filter links backend automod``.
Discord's keyword trigger has no domain whitelist, so whitelisting only applies
to the client backend.

This is a mixin merged into the Server cog
(Server(PingOnJoinMixin, WebhookMixin, FilterMixin, CogMeta)). The owning cog
calls ``_bind_filter_commands``, ``_ensure_filter_schema`` and
``_load_filter_cache`` from its own ``cog_load``; the mixin defines no
``__init__``, ``cog_load`` or ``cog_unload``.

Rule ownership is enforced by name. The bot only ever edits or deletes rules
whose name starts with ``[bore] ``. A database reference that points at a
foreign rule is discarded rather than edited.
"""

from __future__ import annotations

import asyncio
import json
import re
from datetime import timedelta
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

import discord
from discord.ext import commands
from loguru import logger

from base.config import COLORS
from base.context import Context
from base.managers.predicates import has_permissions
from cogs.engagement.utils import parse_duration

FILTER_KEYS = (
    "links",
    "invites",
    "spam",
    "caps",
    "mentions",
    "emoji",
    "walloftext",
    "word",
)
AUTOMOD_KEYS = ("word", "spam", "mentions", "invites")
CLIENT_KEYS = ("caps", "emoji", "walloftext")
CLIENT_SCAN_KEYS = ("caps", "emoji", "walloftext", "links")
PUNISHMENTS = ("delete", "warn", "timeout", "kick", "ban")
AUTOMOD_PUNISHMENTS = ("delete", "timeout")
TARGET_TYPES = ("role", "channel", "user")
TARGET_LABELS = {"role": "Role", "channel": "Channel", "user": "Member"}

BORE_RULE_PREFIX = "[bore] "
BORE_RULE_SUFFIX = " filter"
MAX_AUTOMOD_TIMEOUT = 28 * 24 * 60 * 60
MAX_AUTOMOD_KEYWORDS = 1000
RULE_SLEEP = 0.6

FILTER_INFO = {
    "links": ("Links", "Blocks URLs that are not whitelisted."),
    "invites": ("Invites", "Blocks Discord invite links."),
    "spam": ("Spam", "Blocks messages Discord considers spam."),
    "caps": ("Caps", "Punishes messages written mostly in capital letters."),
    "mentions": ("Mentions", "Blocks messages with too many user mentions."),
    "emoji": ("Emoji", "Punishes messages with too many emoji."),
    "walloftext": ("Wall of text", "Punishes messages with too many lines."),
    "word": ("Word", "Blocks messages that contain a blocked word."),
}

DEFAULT_THRESHOLDS = {
    "links": {"whitelist": []},
    "invites": {},
    "spam": {"count": 5, "seconds": 5},
    "caps": {"percent": 70, "min_length": 10},
    "mentions": {"count": 5},
    "emoji": {"count": 10},
    "walloftext": {"lines": 15},
    "word": {},
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS filter_config (
    guild_id BIGINT NOT NULL,
    filter_key TEXT NOT NULL,
    enabled BOOL NOT NULL DEFAULT FALSE,
    punishment TEXT NOT NULL DEFAULT 'delete',
    duration_s INT,
    threshold JSONB NOT NULL DEFAULT '{}',
    PRIMARY KEY (guild_id, filter_key)
);

CREATE TABLE IF NOT EXISTS filter_exempt (
    guild_id BIGINT NOT NULL,
    filter_key TEXT NOT NULL,
    target_type TEXT NOT NULL,
    target_id BIGINT NOT NULL,
    PRIMARY KEY (guild_id, filter_key, target_type, target_id)
);

CREATE TABLE IF NOT EXISTS filter_words (
    guild_id BIGINT NOT NULL,
    word TEXT NOT NULL,
    PRIMARY KEY (guild_id, word)
);

CREATE TABLE IF NOT EXISTS filter_logs (
    guild_id BIGINT PRIMARY KEY,
    channel_id BIGINT NOT NULL
);

CREATE TABLE IF NOT EXISTS filter_rule_meta (
    guild_id BIGINT NOT NULL,
    filter_key TEXT NOT NULL,
    rule_id BIGINT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (guild_id, filter_key)
);

ALTER TABLE filter_config ADD COLUMN IF NOT EXISTS backend TEXT NOT NULL DEFAULT 'client';
ALTER TABLE filter_config ADD COLUMN IF NOT EXISTS automod_rule_id BIGINT;

CREATE INDEX IF NOT EXISTS filter_rule_meta_rule ON filter_rule_meta (guild_id, rule_id);
"""

_URL_RE = re.compile(r"https?://[^\s]+", re.IGNORECASE)
_INVITE_KEYWORDS = (
    "discord.gg/",
    "discord.com/invite/",
    "discordapp.com/invite/",
)
_LINK_KEYWORDS = ("http://", "https://", "www.")
_CUSTOM_EMOJI_RE = re.compile(r"<a?:\w+:\d+>")
_UNICODE_EMOJI_RE = re.compile(
    "[\U0001F000-\U0001FAFF\U00002600-\U000027BF\U00002B00-\U00002BFF\U00002190-\U000021FF]"
)

try:
    import emoji as _emoji
except ImportError:  # optional dependency
    _emoji = None

_UNSET = object()

_TRIGGER_TYPES = {
    "word": discord.AutoModRuleTriggerType.keyword,
    "invites": discord.AutoModRuleTriggerType.keyword,
    "links": discord.AutoModRuleTriggerType.keyword,
    "spam": discord.AutoModRuleTriggerType.spam,
    "mentions": discord.AutoModRuleTriggerType.mention_spam,
}


# --------------------------------------------------------------------- helpers #


def _json_value(value: Any, default: Any) -> Any:
    if value is None:
        return default
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return default
    return value


def _normalize_domain(value: str) -> Optional[str]:
    raw = value.strip().lower()
    if not raw:
        return None
    parsed = urlparse(raw if "//" in raw else f"//{raw}")
    host = (parsed.hostname or "").strip(".")
    return host or None


def _chunks(items: List[str], size: int):
    for index in range(0, len(items), size):
        yield items[index : index + size]


def _default_backend(filter_key: str) -> str:
    if filter_key in AUTOMOD_KEYS:
        return "automod"
    return "client"


def _normalize_backend(filter_key: str, backend: Optional[str]) -> str:
    if filter_key != "links":
        return _default_backend(filter_key)
    return backend if backend in ("client", "automod") else "client"


def _rule_name(filter_key: str) -> str:
    return f"{BORE_RULE_PREFIX}{filter_key}{BORE_RULE_SUFFIX}"


def _key_from_rule_name(name: str) -> Optional[str]:
    if not name.startswith(BORE_RULE_PREFIX) or not name.endswith(BORE_RULE_SUFFIX):
        return None
    key = name[len(BORE_RULE_PREFIX) : -len(BORE_RULE_SUFFIX)]
    return key if key in FILTER_KEYS else None


def _backend_explanation(filter_key: str) -> str:
    label = FILTER_INFO[filter_key][0].lower()
    if filter_key in CLIENT_KEYS:
        return (
            f"Discord Automod has no **{label}** trigger, so "
            f"`filter {filter_key} backend automod` is impossible; this filter "
            "always runs **client-side**."
        )
    if filter_key in AUTOMOD_KEYS:
        return (
            f"The **{label}** filter always runs on **Discord Automod**; "
            f"`filter {filter_key} backend client` is not supported."
        )
    return ""


async def _guild_only(ctx: Context) -> bool:
    if ctx.guild is None:
        await ctx.warn("This command can only be used in a **server**.")
        return False
    return True


def _admin(func):
    func = commands.check(_guild_only)(func)
    func = has_permissions(manage_guild=True)(func)
    return func


def _make_command(key: str, name: str, callback, description: str, example: str = ""):
    callback.__name__ = name
    callback.__qualname__ = f"_FilterLeaf.{key}_{name}"
    callback = _admin(callback)
    return commands.Command(
        callback, name=name, aliases=[], description=description, example=example
    )


def _make_group(
    key: str,
    name: str,
    callback,
    description: str,
    example: str = "",
    invoke_without_command: bool = True,
):
    callback.__name__ = name
    callback.__qualname__ = f"_FilterGroup.{key}_{name}"
    callback = _admin(callback)
    return commands.Group(
        callback,
        name=name,
        aliases=[],
        invoke_without_command=invoke_without_command,
        description=description,
        example=example,
    )


# ----------------------------------------------------------------------- views #


class _FilterView(discord.ui.View):
    def __init__(self, ctx: Context, cog: "FilterMixin") -> None:
        super().__init__(timeout=180)
        self.ctx = ctx
        self.cog = cog

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.ctx.author.id:
            await interaction.response.send_message(
                "Only the **command author** can use this menu.", ephemeral=True
            )
            return False
        return True


class _FilterSetupSelectView(_FilterView):
    def __init__(self, ctx: Context, cog: "FilterMixin") -> None:
        super().__init__(ctx, cog)
        self.selected: List[str] = []
        select = discord.ui.Select(
            placeholder="Select the filters to enable",
            min_values=1,
            max_values=len(FILTER_KEYS),
            options=[
                discord.SelectOption(
                    label=label, value=key, description=description[:100]
                )
                for key, (label, description) in FILTER_INFO.items()
            ],
        )
        select.callback = self._on_filters
        self.add_item(select)
        self.select = select

    async def _on_filters(self, interaction: discord.Interaction) -> None:
        self.selected = list(self.select.values)
        view = _FilterSetupPunishmentView(self.ctx, self.cog, self.selected)
        await interaction.response.edit_message(embed=view.embed, view=view)


class _FilterSetupPunishmentView(_FilterView):
    def __init__(self, ctx: Context, cog: "FilterMixin", filters: List[str]) -> None:
        super().__init__(ctx, cog)
        self.filters = filters
        self.uses_automod = any(
            cog._filter_backend_of(key, ctx.guild.id) == "automod" for key in filters
        )
        names = ", ".join(f"**{FILTER_INFO[key][0]}**" for key in filters)
        choices = PUNISHMENTS if not self.uses_automod else AUTOMOD_PUNISHMENTS
        note = (
            "\nAutomod-backed filters only support `delete` and `timeout`."
            if self.uses_automod
            else ""
        )
        self.embed = discord.Embed(
            title="Filter setup",
            color=COLORS.neutral,
            description=(
                f"Selected: {names}.\nChoose the **punishment** to apply.{note}"
            ),
        )
        select = discord.ui.Select(
            placeholder="Select the punishment",
            min_values=1,
            max_values=1,
            options=[
                discord.SelectOption(label=punishment, value=punishment)
                for punishment in choices
            ],
        )
        select.callback = self._on_punishment
        self.add_item(select)
        self.select = select

    async def _on_punishment(self, interaction: discord.Interaction) -> None:
        punishment = self.select.values[0]
        duration_s = 600 if punishment == "timeout" else None
        guild = self.ctx.guild
        applied: List[str] = []
        failed: List[Tuple[str, str]] = []

        for key in self.filters:
            await self.cog._filter_upsert(
                guild.id,
                key,
                enabled=True,
                punishment=punishment,
                duration_s=duration_s,
            )
            if self.cog._filter_backend_of(key, guild.id) != "automod":
                applied.append(key)
                continue

            config = self.cog._filter_get_config(guild.id, key) or {}
            await self.cog._filter_ensure_automod_rule(guild, key, config)
            status = self.cog._filter_last_rule_status.get((guild.id, key))
            if status in ("error", "skipped"):
                await self.cog._filter_upsert(guild.id, key, enabled=False)
                reason = self.cog._filter_last_rule_reason.get(
                    (guild.id, key), "Discord rejected the rule."
                )
                failed.append((key, reason))
            else:
                applied.append(key)
            await asyncio.sleep(RULE_SLEEP)

        suffix = " for `10m`" if punishment == "timeout" else ""
        lines = []
        if applied:
            names = ", ".join(f"**{FILTER_INFO[key][0]}**" for key in applied)
            lines.append(f"{names} are now **enabled** with `{punishment}`{suffix}.")
        for key, reason in failed:
            lines.append(f"**{FILTER_INFO[key][0]}** was not enabled: {reason}")

        embed = discord.Embed(
            title="Filter setup complete",
            color=COLORS.approve if not failed else COLORS.warn,
            description="\n".join(lines) or "No filters were changed.",
        )
        await interaction.response.edit_message(embed=embed, view=None)


class _FilterPanelView(_FilterView):
    def __init__(self, ctx: Context, cog: "FilterMixin") -> None:
        super().__init__(ctx, cog)
        self.buttons: Dict[str, discord.ui.Button] = {}
        for index, key in enumerate(FILTER_KEYS):
            button = discord.ui.Button(
                label=FILTER_INFO[key][0],
                style=discord.ButtonStyle.secondary,
                row=index // 5,
            )
            button.callback = self._callback(key)
            self.add_item(button)
            self.buttons[key] = button
        self._refresh()

    def _refresh(self) -> None:
        for key, button in self.buttons.items():
            config = self.cog._filter_get_config(self.ctx.guild.id, key) or {}
            button.style = (
                discord.ButtonStyle.success
                if config.get("enabled")
                else discord.ButtonStyle.secondary
            )

    def _callback(self, key: str):
        async def callback(interaction: discord.Interaction) -> None:
            current = self.cog._filter_get_config(self.ctx.guild.id, key) or {}
            enabled = not bool(current.get("enabled"))
            ok, error = await self.cog._filter_set_enabled(
                self.ctx.guild, key, enabled
            )
            self._refresh()
            embed = self.cog._filter_panel_embed(self.ctx.guild)
            if not ok and error:
                embed.description = error
            await interaction.response.edit_message(embed=embed, view=self)

        return callback


class _FilterConfirmView(_FilterView):
    def __init__(
        self,
        ctx: Context,
        cog: "FilterMixin",
        *,
        title: str,
        description: str,
        confirm_label: str,
        on_confirm,
    ) -> None:
        super().__init__(ctx, cog)
        self.timeout = 60
        self._title = title
        self._on_confirm = on_confirm

        confirm = discord.ui.Button(
            label=confirm_label, style=discord.ButtonStyle.danger
        )
        confirm.callback = self._confirm
        cancel = discord.ui.Button(
            label="Cancel", style=discord.ButtonStyle.secondary
        )
        cancel.callback = self._cancel
        self.add_item(confirm)
        self.add_item(cancel)

        self.embed = discord.Embed(
            title=title, color=COLORS.warn, description=description
        )

    async def _confirm(self, interaction: discord.Interaction) -> None:
        message = await self._on_confirm(interaction)
        embed = discord.Embed(
            title=self._title, color=COLORS.approve, description=message
        )
        await interaction.response.edit_message(embed=embed, view=None)

    async def _cancel(self, interaction: discord.Interaction) -> None:
        embed = discord.Embed(
            title=self._title, color=COLORS.neutral, description="**Cancelled**."
        )
        await interaction.response.edit_message(embed=embed, view=None)


# ------------------------------------------------------------------- factories #


def _build_filter_group(key: str) -> commands.Group:
    label, description = FILTER_INFO[key]

    async def group_cb(self, ctx: Context) -> None:
        await ctx.send(embed=await self._filter_status_embed(ctx.guild, key))

    async def enable(self, ctx: Context) -> None:
        ok, error = await self._filter_set_enabled(ctx.guild, key, True)
        if not ok:
            return await ctx.warn(error or "The filter could not be enabled.")
        backend = self._filter_backend_of(key, ctx.guild.id)
        await ctx.approve(
            f"The **{label.lower()}** filter is now **enabled** on the "
            f"`{backend}` backend."
        )

    async def disable(self, ctx: Context) -> None:
        ok, error = await self._filter_set_enabled(ctx.guild, key, False)
        if not ok:
            return await ctx.warn(error or "The filter could not be disabled.")
        await ctx.approve(f"The **{label.lower()}** filter is now **disabled**.")

    async def status(self, ctx: Context) -> None:
        await ctx.send(embed=await self._filter_status_embed(ctx.guild, key))

    async def punishment(
        self, ctx: Context, action: str, duration: Optional[str] = None
    ) -> None:
        action = action.lower()
        if action not in PUNISHMENTS:
            return await ctx.warn(
                f"Pick a punishment from {', '.join(f'`{item}`' for item in PUNISHMENTS)}."
            )

        backend = self._filter_backend_of(key, ctx.guild.id)
        if backend == "automod" and action not in AUTOMOD_PUNISHMENTS:
            return await ctx.warn(
                f"The **{label.lower()}** filter runs on **Discord Automod**, "
                "which only supports `delete` and `timeout`. "
                f"`{action}` is unavailable for this filter."
            )

        duration_s = None
        if action == "timeout":
            if duration is None:
                return await ctx.warn(
                    "A **timeout** punishment needs a duration, such as `10m`."
                )
            seconds = parse_duration(duration)
            if seconds is None:
                return await ctx.warn(f"`{duration}` is not a valid **duration**.")
            if seconds > MAX_AUTOMOD_TIMEOUT:
                return await ctx.warn(
                    "Discord limits timeouts to **28 days** or less."
                )
            duration_s = int(seconds)

        await self._filter_upsert(
            ctx.guild.id, key, punishment=action, duration_s=duration_s
        )
        if backend == "automod" and self._filter_is_enabled(ctx.guild.id, key):
            config = self._filter_get_config(ctx.guild.id, key) or {}
            await self._filter_ensure_automod_rule(ctx.guild, key, config)
            status = self._filter_last_rule_status.get((ctx.guild.id, key))
            if status == "error":
                reason = self._filter_last_rule_reason.get(
                    (ctx.guild.id, key), "Discord rejected the rule."
                )
                return await ctx.warn(
                    f"The punishment was saved, but the Automod rule failed: {reason}"
                )
            await asyncio.sleep(RULE_SLEEP)

        suffix = f" for `{duration}`" if action == "timeout" else ""
        await ctx.approve(
            f"The **{label.lower()}** punishment is now `{action}`{suffix}."
        )

    async def backend(self, ctx: Context, value: Optional[str] = None) -> None:
        current = self._filter_backend_of(key, ctx.guild.id)
        if key != "links":
            explanation = _backend_explanation(key)
            if value is None:
                return await ctx.send(
                    embed=discord.Embed(
                        title=f"{label} backend",
                        color=COLORS.neutral,
                        description=(
                            f"This filter uses the `{current}` backend.\n\n"
                            f"{explanation}"
                        ),
                    )
                )
            return await ctx.warn(explanation)

        if value is None:
            note = (
                "Discord's keyword trigger has no domain whitelist; whitelisted "
                "domains are ignored on the `automod` backend."
                if current == "automod"
                else "Whitelisted domains are honoured on the `client` backend."
            )
            return await ctx.send(
                embed=discord.Embed(
                    title="Links backend",
                    color=COLORS.neutral,
                    description=f"Current backend: `{current}`.\n{note}",
                )
            )

        value = value.lower()
        if value not in ("client", "automod"):
            return await ctx.warn("Pick either `client` or `automod`.")
        if value == current:
            return await ctx.warn(f"The **links** filter already uses `{value}`.")

        await self._filter_upsert(ctx.guild.id, key, backend=value)
        if value == "automod" and self._filter_is_enabled(ctx.guild.id, key):
            config = self._filter_get_config(ctx.guild.id, key) or {}
            await self._filter_ensure_automod_rule(ctx.guild, key, config)
            status = self._filter_last_rule_status.get((ctx.guild.id, key))
            if status == "error":
                reason = self._filter_last_rule_reason.get(
                    (ctx.guild.id, key), "Discord rejected the rule."
                )
                await self._filter_upsert(ctx.guild.id, key, backend=current)
                return await ctx.warn(f"The backend was not changed: {reason}")
            await asyncio.sleep(RULE_SLEEP)
        elif value == "client":
            await self._filter_delete_rule_for(ctx.guild, key)

        note = (
            " Discord's keyword trigger cannot enforce the domain whitelist, so "
            "`filter links whitelist` is ignored while Automod is active."
            if value == "automod"
            else ""
        )
        await ctx.approve(f"The **links** filter now uses `{value}`.{note}")

    async def exempt(self, ctx: Context, target: Optional[str] = None) -> None:
        if target is None:
            return await ctx.send_help(ctx.command)
        ok, error = await self._filter_add_exemption(ctx, key, target)
        if not ok:
            return await ctx.warn(error or "Could not add the exemption.")
        await ctx.approve(
            f"{error} is now **exempt** from the {label.lower()} filter."
        )

    async def unexempt(self, ctx: Context, target: str) -> None:
        target_type, obj = await self._filter_resolve_target(ctx, target)
        removed = await self._filter_remove_exemption(
            ctx.guild, key, target_type, obj.id
        )
        if not removed:
            return await ctx.warn(
                f"{obj.mention} is not **exempt** from the {label.lower()} filter."
            )
        await ctx.approve(
            f"{obj.mention} is no longer **exempt** from the {label.lower()} filter."
        )

    async def exempt_list(self, ctx: Context) -> None:
        embeds = self._filter_exempt_embeds(ctx.guild, key)
        if not embeds:
            return await ctx.warn(
                f"There are no **exemptions** for the {label.lower()} filter."
            )
        return await ctx.paginate(embeds)

    group = _make_group(
        key,
        key,
        group_cb,
        f"Configure the {label.lower()} filter.",
        example="status",
    )
    group.add_command(
        _make_command(key, "enable", enable, f"Enable the {label.lower()} filter.")
    )
    group.add_command(
        _make_command(key, "disable", disable, f"Disable the {label.lower()} filter.")
    )
    group.add_command(
        _make_command(
            key, "status", status, f"Show the {label.lower()} filter configuration."
        )
    )
    group.add_command(
        _make_command(
            key,
            "punishment",
            punishment,
            f"Set the {label.lower()} punishment and optional timeout duration.",
            example="timeout 10m",
        )
    )
    group.add_command(
        _make_command(
            key,
            "backend",
            backend,
            f"Show or change the backend used by the {label.lower()} filter.",
            example="automod",
        )
    )
    exempt_group = _make_group(
        key,
        "exempt",
        exempt,
        f"Exempt a role, channel or member from the {label.lower()} filter.",
        example="@Moderator",
    )
    exempt_group.add_command(
        _make_command(
            key, "list", exempt_list, f"List the {label.lower()} exemptions."
        )
    )
    group.add_command(exempt_group)
    group.add_command(
        _make_command(
            key,
            "unexempt",
            unexempt,
            f"Remove a {label.lower()} exemption.",
            example="@Moderator",
        )
    )

    if key == "spam":

        async def threshold(self, ctx: Context, count: int, seconds: int) -> None:
            if count < 1 or seconds < 1:
                return await ctx.warn("Use a **count** and **window** of at least 1.")
            values = self._filter_threshold(ctx.guild.id, key)
            values.update({"count": count, "seconds": seconds})
            await self._filter_upsert(ctx.guild.id, key, threshold=values)
            await ctx.approve(
                f"**Spam** is now recorded as **{count}** messages in "
                f"**{seconds}** seconds. Discord Automod makes the final spam "
                "decision; this value is kept for reference."
            )

        group.add_command(
            _make_command(
                key,
                "threshold",
                threshold,
                "Set the reference spam message count and window.",
                example="5 5",
            )
        )

    elif key == "caps":

        async def threshold(
            self, ctx: Context, percent: int, min_length: int = 10
        ) -> None:
            if not 1 <= percent <= 100:
                return await ctx.warn("The **percent** must be between 1 and 100.")
            if min_length < 1:
                return await ctx.warn("The **minimum length** must be at least 1.")
            values = self._filter_threshold(ctx.guild.id, key)
            values.update({"percent": percent, "min_length": min_length})
            await self._filter_upsert(ctx.guild.id, key, threshold=values)
            await ctx.approve(
                f"**Caps** now triggers above **{percent}%** capitals on messages "
                f"of at least **{min_length}** letters."
            )

        group.add_command(
            _make_command(
                key,
                "threshold",
                threshold,
                "Set the caps percentage and minimum length.",
                example="70 10",
            )
        )

    elif key in ("mentions", "emoji"):

        async def threshold(self, ctx: Context, count: int) -> None:
            if count < 1:
                return await ctx.warn("The **count** must be at least 1.")
            if key == "mentions" and count > 100:
                return await ctx.warn(
                    "Discord Automod caps the mention limit at **100**."
                )
            values = self._filter_threshold(ctx.guild.id, key)
            values["count"] = count
            await self._filter_upsert(ctx.guild.id, key, threshold=values)
            if key == "mentions" and self._filter_is_enabled(ctx.guild.id, key):
                config = self._filter_get_config(ctx.guild.id, key) or {}
                await self._filter_ensure_automod_rule(ctx.guild, key, config)
                await asyncio.sleep(RULE_SLEEP)
            await ctx.approve(
                f"**{label}** now triggers above **{count}** {key} per message."
            )

        group.add_command(
            _make_command(
                key,
                "threshold",
                threshold,
                f"Set the {label.lower()} count.",
                example="5",
            )
        )

    elif key == "walloftext":

        async def limit(self, ctx: Context, lines: int) -> None:
            if lines < 1:
                return await ctx.warn("The **line limit** must be at least 1.")
            values = self._filter_threshold(ctx.guild.id, key)
            values["lines"] = lines
            await self._filter_upsert(ctx.guild.id, key, threshold=values)
            await ctx.approve(
                f"**Wall of text** now triggers above **{lines}** lines."
            )

        group.add_command(
            _make_command(
                key,
                "limit",
                limit,
                "Set the maximum number of lines.",
                example="15",
            )
        )

    elif key == "links":

        async def whitelist(self, ctx: Context, domain: Optional[str] = None) -> None:
            if domain is None:
                return await ctx.send_help(ctx.command)
            normalized = _normalize_domain(domain)
            if normalized is None:
                return await ctx.warn(f"`{domain}` is not a valid **domain**.")
            values = self._filter_threshold(ctx.guild.id, key)
            domains = list(values.get("whitelist") or [])
            if normalized in domains:
                return await ctx.warn(f"`{normalized}` is already **whitelisted**.")
            domains.append(normalized)
            values["whitelist"] = domains
            await self._filter_upsert(ctx.guild.id, key, threshold=values)
            note = (
                " Automod cannot enforce this whitelist; switch to the `client` "
                "backend to apply it."
                if self._filter_backend_of(key, ctx.guild.id) == "automod"
                else ""
            )
            await ctx.approve(
                f"`{normalized}` was added to the **link whitelist**.{note}"
            )

        async def unwhitelist(self, ctx: Context, domain: str) -> None:
            normalized = _normalize_domain(domain)
            if normalized is None:
                return await ctx.warn(f"`{domain}` is not a valid **domain**.")
            values = self._filter_threshold(ctx.guild.id, key)
            domains = list(values.get("whitelist") or [])
            if normalized not in domains:
                return await ctx.warn(f"`{normalized}` is not **whitelisted**.")
            domains.remove(normalized)
            values["whitelist"] = domains
            await self._filter_upsert(ctx.guild.id, key, threshold=values)
            await ctx.approve(
                f"`{normalized}` was removed from the **link whitelist**."
            )

        async def whitelist_list(self, ctx: Context) -> None:
            values = self._filter_threshold(ctx.guild.id, key)
            domains = sorted(values.get("whitelist") or [])
            if not domains:
                return await ctx.warn("The **link whitelist** is empty.")
            embed = discord.Embed(
                title="Link whitelist",
                color=COLORS.neutral,
                description="\n".join(f"- `{domain}`" for domain in domains),
            )
            return await ctx.send(embed=embed)

        whitelist_group = _make_group(
            key,
            "whitelist",
            whitelist,
            "Whitelist a domain so links to it are ignored.",
            example="example.com",
        )
        whitelist_group.add_command(
            _make_command(
                key, "list", whitelist_list, "List the whitelisted domains."
            )
        )
        group.add_command(whitelist_group)
        group.add_command(
            _make_command(
                key,
                "unwhitelist",
                unwhitelist,
                "Remove a domain from the link whitelist.",
                example="example.com",
            )
        )

    elif key == "word":

        async def add(self, ctx: Context, word: str) -> None:
            normalized = word.strip().lower()
            if not normalized:
                return await ctx.warn("Provide a **word** to add.")
            if len(normalized) > 60:
                return await ctx.warn(
                    "Discord Automod keywords must be **60 characters** or fewer."
                )
            if len(self._filter_words_list(ctx.guild.id)) >= MAX_AUTOMOD_KEYWORDS:
                return await ctx.warn(
                    f"Discord Automod only enforces **{MAX_AUTOMOD_KEYWORDS}** "
                    "blocked words. Remove one with `filter word remove` first."
                )
            result = await self.bot.pool.execute(
                "INSERT INTO filter_words (guild_id, word) VALUES ($1, $2) "
                "ON CONFLICT DO NOTHING",
                ctx.guild.id,
                normalized,
            )
            self._filter_words.setdefault(ctx.guild.id, set()).add(normalized)
            if result.endswith("0"):
                return await ctx.warn(
                    f"`{normalized}` is already in the **word list**."
                )
            if self._filter_is_enabled(ctx.guild.id, key):
                config = self._filter_get_config(ctx.guild.id, key) or {}
                await self._filter_ensure_automod_rule(ctx.guild, key, config)
                await asyncio.sleep(RULE_SLEEP)
            await ctx.approve(f"`{normalized}` was added to the **word list**.")

        async def remove(self, ctx: Context, word: str) -> None:
            normalized = word.strip().lower()
            result = await self.bot.pool.execute(
                "DELETE FROM filter_words WHERE guild_id = $1 AND word = $2",
                ctx.guild.id,
                normalized,
            )
            self._filter_words.get(ctx.guild.id, set()).discard(normalized)
            if not result.endswith("1"):
                return await ctx.warn(
                    f"`{normalized}` is not in the **word list**."
                )
            if self._filter_is_enabled(ctx.guild.id, key):
                config = self._filter_get_config(ctx.guild.id, key) or {}
                await self._filter_ensure_automod_rule(ctx.guild, key, config)
                await asyncio.sleep(RULE_SLEEP)
            await ctx.approve(f"`{normalized}` was removed from the **word list**.")

        async def list_words(self, ctx: Context) -> None:
            words = self._filter_words_list(ctx.guild.id)
            if not words:
                return await ctx.warn("The **word list** is empty.")
            embeds = [
                discord.Embed(
                    title="Blocked words",
                    color=COLORS.neutral,
                    description="\n".join(f"- `{word}`" for word in chunk),
                )
                for chunk in _chunks(words, 20)
            ]
            return await ctx.paginate(embeds)

        group.add_command(
            _make_command(
                key,
                "add",
                add,
                "Add a word to the blocked word list.",
                example="badword",
            )
        )
        group.add_command(
            _make_command(
                key,
                "remove",
                remove,
                "Remove a word from the blocked word list.",
                example="badword",
            )
        )
        group.add_command(
            _make_command(key, "list", list_words, "List the blocked words.")
        )

    return group


_FILTER_GROUPS = {key: _build_filter_group(key) for key in FILTER_KEYS}


# ----------------------------------------------------------------------- mixin #


class FilterMixin:
    """Hybrid filter configuration, Automod sync and client-side listener."""

    # -------------------------------------------------------------------- setup #

    def _bind_filter_commands(self) -> None:
        # Nested commands built by the factory are not class attributes, so
        # Cog._inject never sets their cog. Without it, invoke passes only ctx
        # and the bound-callback shape is wrong.
        self.filter.cog = self
        for command in self.filter.walk_commands():
            command.cog = self

    async def _ensure_filter_schema(self) -> None:
        await self.bot.pool.execute(SCHEMA)

    async def _load_filter_cache(self, guild_id: int | None = None) -> None:
        # guild_id is None for a full boot load. When given, only that guild's
        # slices are refetched and merged into the existing dicts.
        if guild_id is None:
            config_rows = await self.bot.pool.fetch(
                "SELECT guild_id, filter_key, enabled, punishment, duration_s, "
                "threshold, backend, automod_rule_id FROM filter_config"
            )
            exempt_rows = await self.bot.pool.fetch(
                "SELECT guild_id, filter_key, target_type, target_id FROM filter_exempt"
            )
            word_rows = await self.bot.pool.fetch("SELECT guild_id, word FROM filter_words")
            log_rows = await self.bot.pool.fetch(
                "SELECT guild_id, channel_id FROM filter_logs"
            )
            meta_rows = await self.bot.pool.fetch(
                "SELECT guild_id, filter_key, rule_id FROM filter_rule_meta"
            )
        else:
            config_rows = await self.bot.pool.fetch(
                "SELECT guild_id, filter_key, enabled, punishment, duration_s, "
                "threshold, backend, automod_rule_id FROM filter_config WHERE guild_id = $1",
                guild_id,
            )
            exempt_rows = await self.bot.pool.fetch(
                "SELECT guild_id, filter_key, target_type, target_id FROM filter_exempt WHERE guild_id = $1",
                guild_id,
            )
            word_rows = await self.bot.pool.fetch(
                "SELECT guild_id, word FROM filter_words WHERE guild_id = $1", guild_id
            )
            log_rows = await self.bot.pool.fetch(
                "SELECT guild_id, channel_id FROM filter_logs WHERE guild_id = $1", guild_id
            )
            meta_rows = await self.bot.pool.fetch(
                "SELECT guild_id, filter_key, rule_id FROM filter_rule_meta WHERE guild_id = $1",
                guild_id,
            )
        config: Dict[int, Dict[str, dict]] = {}
        for row in config_rows:
            config.setdefault(row["guild_id"], {})[row["filter_key"]] = {
                "enabled": row["enabled"],
                "punishment": row["punishment"],
                "duration_s": row["duration_s"],
                "threshold": _json_value(row["threshold"], {}),
                "backend": row["backend"] or _default_backend(row["filter_key"]),
                "automod_rule_id": row["automod_rule_id"],
            }
        exempt: Dict[int, Dict[str, Dict[str, set]]] = {}
        for row in exempt_rows:
            entry = exempt.setdefault(row["guild_id"], {}).setdefault(
                row["filter_key"],
                {"role": set(), "channel": set(), "user": set()},
            )
            entry.setdefault(row["target_type"], set()).add(row["target_id"])
        words: Dict[int, set] = {}
        for row in word_rows:
            words.setdefault(row["guild_id"], set()).add(row["word"].lower())
        logs = {row["guild_id"]: row["channel_id"] for row in log_rows}
        meta = {
            (row["guild_id"], row["rule_id"]): row["filter_key"] for row in meta_rows
        }
        if guild_id is None:
            merged_config = config
            merged_exempt = exempt
            merged_words = words
            merged_logs = logs
            merged_lookup = meta
            for gid, filters in config.items():
                for filter_key, entry in filters.items():
                    rule_id = entry.get("automod_rule_id")
                    if rule_id:
                        merged_lookup.setdefault((gid, rule_id), filter_key)
        else:
            merged_config = {
                k: v for k, v in getattr(self, "_filter_config", {}).items() if k != guild_id
            } | config
            merged_exempt = {
                k: v for k, v in getattr(self, "_filter_exempt", {}).items() if k != guild_id
            } | exempt
            merged_words = {
                k: v for k, v in getattr(self, "_filter_words", {}).items() if k != guild_id
            } | words
            merged_logs = {
                k: v for k, v in getattr(self, "_filter_logs", {}).items() if k != guild_id
            } | logs
            merged_lookup = {
                k: v for k, v in getattr(self, "_filter_rule_lookup", {}).items() if k[0] != guild_id
            } | meta
            for filter_key, entry in merged_config.get(guild_id, {}).items():
                rule_id = entry.get("automod_rule_id")
                if rule_id:
                    merged_lookup.setdefault((guild_id, rule_id), filter_key)
        self._filter_config = merged_config
        spam_windows = [
            int((entry.get("threshold") or {}).get("seconds", 5))
            for filters in merged_config.values()
            for spam_key, entry in filters.items()
            if spam_key == "spam"
        ]
        self._filter_spam_window = max(spam_windows, default=5)
        self._filter_exempt = merged_exempt
        self._filter_words = merged_words
        self._filter_logs = merged_logs
        self._filter_rule_lookup = merged_lookup

        if not hasattr(self.bot, "_filter_spam_cache"):
            self.bot._filter_spam_cache = {}
        self._filter_no_delete = getattr(self, "_filter_no_delete", set())
        self._filter_last_rule_status = {}
        self._filter_last_rule_reason = {}

    # ------------------------------------------------------------------- config #

    def _filter_get_config(self, guild_id: int, filter_key: str) -> Optional[dict]:
        return getattr(self, "_filter_config", {}).get(guild_id, {}).get(filter_key)

    def _filter_is_enabled(self, guild_id: int, filter_key: str) -> bool:
        config = self._filter_get_config(guild_id, filter_key)
        return bool(config and config.get("enabled"))

    def _filter_threshold(self, guild_id: int, filter_key: str) -> dict:
        config = self._filter_get_config(guild_id, filter_key) or {}
        stored = config.get("threshold") or {}
        return {**DEFAULT_THRESHOLDS[filter_key], **stored}

    def _filter_backend_of(
        self, filter_key: str, guild_id: Optional[int] = None
    ) -> str:
        if filter_key in AUTOMOD_KEYS:
            return "automod"
        if filter_key in CLIENT_KEYS:
            return "client"
        if guild_id is None:
            return "client"
        config = self._filter_get_config(guild_id, "links") or {}
        backend = config.get("backend")
        return backend if backend in ("client", "automod") else "client"

    def _filter_words_list(self, guild_id: int) -> List[str]:
        return sorted(getattr(self, "_filter_words", {}).get(guild_id, set()))

    def _filter_is_exempt(
        self,
        guild_id: int,
        filter_key: str,
        *,
        user_id: Optional[int] = None,
        role_ids: Tuple[int, ...] = (),
        channel_id: Optional[int] = None,
    ) -> bool:
        exempt = getattr(self, "_filter_exempt", {}).get(guild_id, {}).get(filter_key)
        if not exempt:
            return False
        if user_id is not None and user_id in exempt.get("user", ()):
            return True
        if channel_id is not None and channel_id in exempt.get("channel", ()):
            return True
        roles = exempt.get("role")
        return bool(roles and any(role_id in roles for role_id in role_ids))

    def _filter_exempt_count(self, guild_id: int, filter_key: str) -> int:
        data = getattr(self, "_filter_exempt", {}).get(guild_id, {}).get(filter_key)
        if not data:
            return 0
        return sum(len(data.get(target_type, ())) for target_type in TARGET_TYPES)

    async def _filter_upsert(
        self,
        guild_id: int,
        filter_key: str,
        *,
        enabled: Optional[bool] = None,
        punishment: Optional[str] = None,
        duration_s: Any = _UNSET,
        threshold: Optional[dict] = None,
        backend: Optional[str] = None,
    ) -> None:
        if filter_key not in FILTER_KEYS:
            raise ValueError(f"Unknown filter key: {filter_key}")

        row = await self.bot.pool.fetchrow(
            "SELECT enabled, punishment, duration_s, threshold, backend, "
            "automod_rule_id FROM filter_config "
            "WHERE guild_id = $1 AND filter_key = $2",
            guild_id,
            filter_key,
        )
        if row:
            new_enabled = row["enabled"] if enabled is None else enabled
            new_punishment = row["punishment"] if punishment is None else punishment
            new_duration = row["duration_s"] if duration_s is _UNSET else duration_s
            new_threshold = (
                _json_value(row["threshold"], {}) if threshold is None else threshold
            )
            new_backend = (
                row["backend"] or _default_backend(filter_key)
                if backend is None
                else backend
            )
            rule_id = row["automod_rule_id"]
        else:
            new_enabled = bool(enabled)
            new_punishment = punishment or "delete"
            new_duration = None if duration_s is _UNSET else duration_s
            new_threshold = (
                threshold
                if threshold is not None
                else dict(DEFAULT_THRESHOLDS[filter_key])
            )
            new_backend = backend or _default_backend(filter_key)
            rule_id = None

        new_backend = _normalize_backend(filter_key, new_backend)
        if new_punishment != "timeout":
            new_duration = None
        elif new_duration is None:
            new_duration = 600
        if new_backend == "automod" and new_punishment not in AUTOMOD_PUNISHMENTS:
            new_punishment = "delete"
            new_duration = None

        await self.bot.pool.execute(
            "INSERT INTO filter_config "
            "(guild_id, filter_key, enabled, punishment, duration_s, threshold, "
            "backend, automod_rule_id) "
            "VALUES ($1, $2, $3, $4, $5, $6::jsonb, $7, $8) "
            "ON CONFLICT (guild_id, filter_key) DO UPDATE SET "
            "enabled = EXCLUDED.enabled, punishment = EXCLUDED.punishment, "
            "duration_s = EXCLUDED.duration_s, threshold = EXCLUDED.threshold, "
            "backend = EXCLUDED.backend",
            guild_id,
            filter_key,
            new_enabled,
            new_punishment,
            new_duration,
            json.dumps(new_threshold),
            new_backend,
            rule_id,
        )

        if not hasattr(self, "_filter_config"):
            self._filter_config = {}
        self._filter_config.setdefault(guild_id, {})[filter_key] = {
            "enabled": new_enabled,
            "punishment": new_punishment,
            "duration_s": new_duration,
            "threshold": dict(new_threshold),
            "backend": new_backend,
            "automod_rule_id": rule_id,
        }

    async def _filter_reset(self, guild_id: int) -> None:
        await self.bot.pool.execute(
            "DELETE FROM filter_config WHERE guild_id = $1", guild_id
        )
        await self.bot.pool.execute(
            "DELETE FROM filter_exempt WHERE guild_id = $1", guild_id
        )
        await self.bot.pool.execute(
            "DELETE FROM filter_words WHERE guild_id = $1", guild_id
        )
        await self.bot.pool.execute(
            "DELETE FROM filter_rule_meta WHERE guild_id = $1", guild_id
        )
        await self.bot.pool.execute(
            "DELETE FROM filter_logs WHERE guild_id = $1", guild_id
        )
        self._filter_config.pop(guild_id, None)
        self._filter_exempt.pop(guild_id, None)
        self._filter_words.pop(guild_id, None)
        self._filter_logs.pop(guild_id, None)
        self._filter_rule_lookup = {
            key: value
            for key, value in getattr(self, "_filter_rule_lookup", {}).items()
            if key[0] != guild_id
        }

    async def _filter_resolve_target(
        self, ctx: Context, target: str
    ) -> Tuple[str, Any]:
        converters = (
            ("role", commands.RoleConverter()),
            ("channel", commands.TextChannelConverter()),
            ("user", commands.MemberConverter()),
        )
        for target_type, converter in converters:
            try:
                obj = await converter.convert(ctx, target)
            except commands.BadArgument:
                continue
            return target_type, obj
        raise commands.BadArgument(
            "Could not resolve a **role**, **channel** or **member** from that input."
        )

    # --------------------------------------------------------------- exemptions #

    async def _filter_add_exemption(
        self, ctx: Context, filter_key: str, target: str
    ) -> Tuple[bool, Optional[str]]:
        target_type, obj = await self._filter_resolve_target(ctx, target)
        backend = self._filter_backend_of(filter_key, ctx.guild.id)
        if backend == "automod" and target_type == "user":
            return (
                False,
                "Discord Automod cannot exempt individual **members**. "
                "Exempt a **role** or **channel** instead.",
            )

        await self.bot.pool.execute(
            "INSERT INTO filter_exempt "
            "(guild_id, filter_key, target_type, target_id) "
            "VALUES ($1, $2, $3, $4) ON CONFLICT DO NOTHING",
            ctx.guild.id,
            filter_key,
            target_type,
            obj.id,
        )
        self._filter_exempt.setdefault(ctx.guild.id, {}).setdefault(
            filter_key, {"role": set(), "channel": set(), "user": set()}
        ).setdefault(target_type, set()).add(obj.id)

        if backend == "automod" and self._filter_is_enabled(ctx.guild.id, filter_key):
            config = self._filter_get_config(ctx.guild.id, filter_key) or {}
            await self._filter_ensure_automod_rule(ctx.guild, filter_key, config)
            await asyncio.sleep(RULE_SLEEP)
        return True, obj.mention

    async def _filter_remove_exemption(
        self, guild: discord.Guild, filter_key: str, target_type: str, target_id: int
    ) -> bool:
        result = await self.bot.pool.execute(
            "DELETE FROM filter_exempt WHERE guild_id = $1 AND filter_key = $2 "
            "AND target_type = $3 AND target_id = $4",
            guild.id,
            filter_key,
            target_type,
            target_id,
        )
        if not result.endswith("1"):
            return False

        data = self._filter_exempt.get(guild.id, {}).get(filter_key)
        if data:
            data.get(target_type, set()).discard(target_id)

        backend = self._filter_backend_of(filter_key, guild.id)
        if backend == "automod" and self._filter_is_enabled(guild.id, filter_key):
            config = self._filter_get_config(guild.id, filter_key) or {}
            await self._filter_ensure_automod_rule(guild, filter_key, config)
            await asyncio.sleep(RULE_SLEEP)
        return True

    def _filter_exempt_embeds(
        self, guild: discord.Guild, filter_key: str
    ) -> List[discord.Embed]:
        data = self._filter_exempt.get(guild.id, {}).get(filter_key)
        if not data:
            return []

        lines = []
        for target_type in TARGET_TYPES:
            for target_id in sorted(data.get(target_type, ())):
                if target_type == "role":
                    obj = guild.get_role(target_id)
                elif target_type == "channel":
                    obj = guild.get_channel(target_id)
                else:
                    obj = guild.get_member(target_id)
                label = f"{obj.mention} (`{target_id}`)" if obj else f"`{target_id}`"
                lines.append(f"**{TARGET_LABELS[target_type]}** {label}")

        return [
            discord.Embed(
                title=f"{FILTER_INFO[filter_key][0]} exemptions",
                color=COLORS.neutral,
                description="\n".join(chunk),
            )
            for chunk in _chunks(lines, 15)
        ]

    # ------------------------------------------------------------------ automod #

    def _filter_build_trigger(
        self, guild: discord.Guild, filter_key: str
    ) -> Optional[discord.AutoModTrigger]:
        threshold = self._filter_threshold(guild.id, filter_key)
        if filter_key == "word":
            words = [word[:60] for word in self._filter_words_list(guild.id)]
            if not words:
                return None
            return discord.AutoModTrigger(keyword_filter=words[:MAX_AUTOMOD_KEYWORDS])
        if filter_key == "invites":
            return discord.AutoModTrigger(keyword_filter=list(_INVITE_KEYWORDS))
        if filter_key == "links":
            return discord.AutoModTrigger(keyword_filter=list(_LINK_KEYWORDS))
        if filter_key == "spam":
            return discord.AutoModTrigger(
                type=discord.AutoModRuleTriggerType.spam
            )
        if filter_key == "mentions":
            count = int(threshold.get("count", 5))
            return discord.AutoModTrigger(
                mention_limit=max(1, min(100, count))
            )
        return None

    def _filter_rule_exemptions(
        self, guild: discord.Guild, filter_key: str
    ) -> Tuple[List[int], List[int]]:
        data = self._filter_exempt.get(guild.id, {}).get(filter_key) or {}
        roles = [
            role_id
            for role_id in sorted(data.get("role", ()))
            if guild.get_role(role_id) is not None
        ][:20]
        channels = [
            channel_id
            for channel_id in sorted(data.get("channel", ()))
            if guild.get_channel(channel_id) is not None
        ][:50]
        return roles, channels

    async def _filter_ensure_automod_rule(
        self,
        guild: discord.Guild,
        filter_key: str,
        config: Optional[dict] = None,
    ) -> Optional[int]:
        rule_id, status, reason = await self._filter_ensure_automod_rule_impl(
            guild, filter_key, config or {}
        )
        if not hasattr(self, "_filter_last_rule_status"):
            self._filter_last_rule_status = {}
            self._filter_last_rule_reason = {}
        self._filter_last_rule_status[(guild.id, filter_key)] = status
        self._filter_last_rule_reason[(guild.id, filter_key)] = reason
        return rule_id

    async def _filter_ensure_automod_rule_impl(
        self, guild: discord.Guild, filter_key: str, config: dict
    ) -> Tuple[Optional[int], str, Optional[str]]:
        backend = self._filter_backend_of(filter_key, guild.id)
        if backend != "automod":
            return None, "not_applicable", None

        existing: Optional[discord.AutoModRule] = None
        stored = config.get("automod_rule_id")
        if stored:
            try:
                existing = await guild.fetch_automod_rule(stored)
            except discord.NotFound:
                await self._filter_forget_rule(guild.id, filter_key)
                existing = None
            except discord.Forbidden:
                return (
                    None,
                    "error",
                    "The bot is missing **Manage Server** to read Automod rules.",
                )
            except discord.HTTPException as exc:
                return (
                    None,
                    "error",
                    f"Discord returned an error while fetching the rule "
                    f"(`{getattr(exc, 'status', 'unknown')}`).",
                )

        if existing is not None and not existing.name.startswith(BORE_RULE_PREFIX):
            await self._filter_forget_rule(guild.id, filter_key)
            existing = None

        if not config.get("enabled"):
            if existing is not None:
                try:
                    await existing.delete()
                except discord.NotFound:
                    logger.debug(
                        f"Filter: rule {existing.id} already gone in guild {guild.id}"
                    )
                except discord.Forbidden:
                    return (
                        None,
                        "error",
                        "The bot is missing **Manage Server** to delete the rule.",
                    )
                except discord.HTTPException as exc:
                    return (
                        None,
                        "error",
                        f"Discord rejected the rule deletion "
                        f"(`{getattr(exc, 'status', 'unknown')}`).",
                    )
                await self._filter_forget_rule(guild.id, filter_key)
            return None, "disabled", None

        trigger = self._filter_build_trigger(guild, filter_key)
        if trigger is None:
            if existing is not None:
                try:
                    await existing.delete()
                except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                    logger.warning(
                        f"Filter: could not delete empty word rule in guild {guild.id}"
                    )
                await self._filter_forget_rule(guild.id, filter_key)
            return (
                None,
                "skipped",
                "The **word** filter has no blocked words yet.",
            )

        actions = [
            discord.AutoModRuleAction(
                type=discord.AutoModRuleActionType.block_message
            )
        ]
        punishment = config.get("punishment", "delete")
        duration_s = config.get("duration_s")
        if punishment == "timeout":
            seconds = max(60, min(MAX_AUTOMOD_TIMEOUT, int(duration_s or 600)))
            actions.append(
                discord.AutoModRuleAction(
                    type=discord.AutoModRuleActionType.timeout,
                    duration=timedelta(seconds=seconds),
                )
            )

        exempt_roles, exempt_channels = self._filter_rule_exemptions(guild, filter_key)
        name = _rule_name(filter_key)
        event = discord.AutoModRuleEventType.message_send

        try:
            if existing is None:
                rule = await guild.create_automod_rule(
                    name=name,
                    event_type=event,
                    trigger=trigger,
                    actions=actions,
                    enabled=True,
                    exempt_roles=exempt_roles,
                    exempt_channels=exempt_channels,
                    reason="bore filter sync",
                )
                status = "created"
            else:
                rule = await existing.edit(
                    name=name,
                    event_type=event,
                    trigger=trigger,
                    actions=actions,
                    enabled=True,
                    exempt_roles=exempt_roles,
                    exempt_channels=exempt_channels,
                    reason="bore filter sync",
                )
                status = "updated"
        except discord.Forbidden:
            return (
                None,
                "error",
                "The bot is missing **Manage Server** to manage Automod rules.",
            )
        except discord.HTTPException as exc:
            detail = getattr(exc, "text", None) or "no details"
            return (
                None,
                "error",
                f"Discord rejected the Automod rule "
                f"(`{getattr(exc, 'status', 'unknown')}`): {detail}",
            )

        await self._filter_store_rule(guild.id, filter_key, rule.id)
        return rule.id, status, None

    async def _filter_sync_automod_rules(
        self, guild: discord.Guild
    ) -> Dict[str, str]:
        results: Dict[str, str] = {}
        keys = list(AUTOMOD_KEYS)
        if self._filter_backend_of("links", guild.id) == "automod":
            keys.append("links")

        for filter_key in keys:
            config = self._filter_get_config(guild.id, filter_key) or {}
            await self._filter_ensure_automod_rule(guild, filter_key, config)
            status = self._filter_last_rule_status.get(
                (guild.id, filter_key), "unknown"
            )
            reason = self._filter_last_rule_reason.get((guild.id, filter_key))
            results[filter_key] = f"{status}: {reason}" if reason else status
            await asyncio.sleep(RULE_SLEEP)

        return results

    async def _filter_delete_automod_rules(
        self, guild: discord.Guild, filter_key: Optional[str] = None
    ) -> int:
        try:
            rules = await guild.fetch_automod_rules()
        except discord.Forbidden:
            logger.warning(
                f"Filter: missing Manage Server while listing rules in guild {guild.id}"
            )
            return -1
        except discord.HTTPException:
            logger.exception(
                f"Filter: failed to list Automod rules in guild {guild.id}"
            )
            return -1

        target_name = _rule_name(filter_key) if filter_key else None
        deleted = 0
        for rule in rules:
            if not rule.name.startswith(BORE_RULE_PREFIX):
                continue
            if target_name is not None and rule.name != target_name:
                continue
            try:
                await rule.delete()
            except discord.NotFound:
                logger.debug(f"Filter: rule {rule.id} already gone in {guild.id}")
            except discord.Forbidden:
                logger.warning(
                    f"Filter: missing Manage Server to delete rule {rule.id} "
                    f"in guild {guild.id}"
                )
                continue
            except discord.HTTPException:
                logger.exception(
                    f"Filter: failed to delete rule {rule.id} in guild {guild.id}"
                )
                continue

            await self._filter_forget_rule_by_id(guild.id, rule.id)
            deleted += 1
            await asyncio.sleep(RULE_SLEEP)

        return deleted

    async def _filter_delete_rule_for(
        self, guild: discord.Guild, filter_key: str
    ) -> bool:
        config = self._filter_get_config(guild.id, filter_key) or {}
        rule_id = config.get("automod_rule_id")
        if not rule_id:
            return False

        try:
            rule = await guild.fetch_automod_rule(rule_id)
        except discord.NotFound:
            await self._filter_forget_rule(guild.id, filter_key)
            return False
        except discord.HTTPException:
            logger.exception(
                f"Filter: failed to fetch rule {rule_id} in guild {guild.id}"
            )
            return False

        if not rule.name.startswith(BORE_RULE_PREFIX) or rule.name != _rule_name(
            filter_key
        ):
            await self._filter_forget_rule(guild.id, filter_key)
            return False

        try:
            await rule.delete()
        except discord.NotFound:
            await self._filter_forget_rule(guild.id, filter_key)
            return False
        except discord.HTTPException:
            logger.exception(
                f"Filter: failed to delete rule {rule.id} in guild {guild.id}"
            )
            return False

        await self._filter_forget_rule(guild.id, filter_key)
        return True

    async def _filter_fetch_bore_rules(
        self, guild: discord.Guild
    ) -> Optional[List[discord.AutoModRule]]:
        try:
            rules = await guild.fetch_automod_rules()
        except discord.Forbidden:
            logger.warning(
                f"Filter: missing Manage Server while listing rules in guild {guild.id}"
            )
            return None
        except discord.HTTPException:
            logger.exception(
                f"Filter: failed to list Automod rules in guild {guild.id}"
            )
            return None
        return [rule for rule in rules if rule.name.startswith(BORE_RULE_PREFIX)]

    async def _filter_store_rule(
        self, guild_id: int, filter_key: str, rule_id: int
    ) -> None:
        await self.bot.pool.execute(
            "INSERT INTO filter_rule_meta (guild_id, filter_key, rule_id) "
            "VALUES ($1, $2, $3) "
            "ON CONFLICT (guild_id, filter_key) DO UPDATE SET "
            "rule_id = EXCLUDED.rule_id, created_at = NOW()",
            guild_id,
            filter_key,
            rule_id,
        )
        await self.bot.pool.execute(
            "UPDATE filter_config SET automod_rule_id = $3 "
            "WHERE guild_id = $1 AND filter_key = $2",
            guild_id,
            filter_key,
            rule_id,
        )
        entry = self._filter_config.setdefault(guild_id, {}).setdefault(
            filter_key, {}
        )
        entry["automod_rule_id"] = rule_id
        self._filter_rule_lookup[(guild_id, rule_id)] = filter_key

    async def _filter_forget_rule(self, guild_id: int, filter_key: str) -> None:
        rule_id = (self._filter_get_config(guild_id, filter_key) or {}).get(
            "automod_rule_id"
        )
        await self.bot.pool.execute(
            "DELETE FROM filter_rule_meta WHERE guild_id = $1 AND filter_key = $2",
            guild_id,
            filter_key,
        )
        await self.bot.pool.execute(
            "UPDATE filter_config SET automod_rule_id = NULL "
            "WHERE guild_id = $1 AND filter_key = $2",
            guild_id,
            filter_key,
        )
        entry = self._filter_config.get(guild_id, {}).get(filter_key)
        if entry is not None:
            entry["automod_rule_id"] = None
        if rule_id is not None:
            self._filter_rule_lookup.pop((guild_id, rule_id), None)

    async def _filter_forget_rule_by_id(self, guild_id: int, rule_id: int) -> None:
        row = await self.bot.pool.fetchrow(
            "DELETE FROM filter_rule_meta WHERE guild_id = $1 AND rule_id = $2 "
            "RETURNING filter_key",
            guild_id,
            rule_id,
        )
        filter_key = row["filter_key"] if row else self._filter_rule_lookup.get(
            (guild_id, rule_id)
        )
        if filter_key is not None:
            await self.bot.pool.execute(
                "UPDATE filter_config SET automod_rule_id = NULL "
                "WHERE guild_id = $1 AND filter_key = $2 AND automod_rule_id = $3",
                guild_id,
                filter_key,
                rule_id,
            )
            entry = self._filter_config.get(guild_id, {}).get(filter_key)
            if entry is not None and entry.get("automod_rule_id") == rule_id:
                entry["automod_rule_id"] = None
        self._filter_rule_lookup.pop((guild_id, rule_id), None)

    async def _filter_set_enabled(
        self, guild: discord.Guild, filter_key: str, enabled: bool
    ) -> Tuple[bool, Optional[str]]:
        backend = self._filter_backend_of(filter_key, guild.id)
        if enabled and backend == "automod" and filter_key == "word":
            if not self._filter_words_list(guild.id):
                return (
                    False,
                    "The **word** filter has no blocked words yet. Add one with "
                    "`filter word add`.",
                )

        await self._filter_upsert(guild.id, filter_key, enabled=enabled)
        if backend != "automod":
            return True, None

        config = self._filter_get_config(guild.id, filter_key) or {}
        await self._filter_ensure_automod_rule(guild, filter_key, config)
        status = self._filter_last_rule_status.get((guild.id, filter_key))
        reason = self._filter_last_rule_reason.get((guild.id, filter_key))
        if enabled and status == "error":
            await self._filter_upsert(guild.id, filter_key, enabled=False)
            return False, reason or "Discord rejected the Automod rule."
        return True, None

    # --------------------------------------------------------------- detection #

    def _filter_detect_links(self, content: str, threshold: dict) -> bool:
        whitelist = [
            domain.lower() for domain in (threshold.get("whitelist") or [])
        ]
        for match in _URL_RE.finditer(content):
            host = (urlparse(match.group(0)).hostname or "").lower()
            if not host:
                continue
            allowed = any(
                host == domain or host.endswith(f".{domain}") for domain in whitelist
            )
            if not allowed:
                return True
        return False

    def _filter_detect_caps(self, content: str, threshold: dict) -> bool:
        letters = [char for char in content if char.isalpha()]
        if len(letters) < int(threshold.get("min_length", 10)):
            return False
        upper = sum(1 for char in letters if char.isupper())
        return upper / len(letters) * 100 > int(threshold.get("percent", 70))

    def _filter_detect_emoji(self, content: str, threshold: dict) -> bool:
        custom = len(_CUSTOM_EMOJI_RE.findall(content))
        if _emoji is not None:
            unicode_count = len(_emoji.emoji_list(content))
        else:
            unicode_count = len(_UNICODE_EMOJI_RE.findall(content))
        return custom + unicode_count > int(threshold.get("count", 10))

    def _filter_detect_walloftext(self, content: str, threshold: dict) -> bool:
        return content.count("\n") + 1 > int(threshold.get("lines", 15))

    # ------------------------------------------------------------- punishment #

    async def _filter_punish_client(
        self,
        message: discord.Message,
        member: discord.Member,
        filter_key: str,
        punishment: str,
        duration_s: Optional[int],
        reason: str,
    ) -> bool:
        guild = message.guild
        me = guild.me
        if member.id == guild.owner_id or (
            me is not None and member.top_role >= me.top_role
        ):
            logger.warning(
                f"Filter: skipping {punishment} for {member.id} in guild "
                f"{guild.id}, hierarchy check"
            )
            return True

        if punishment == "delete":
            return True

        try:
            if punishment == "warn":
                try:
                    await member.send(
                        f"You were warned in **{guild.name}**: {reason}"
                    )
                except (discord.Forbidden, discord.HTTPException):
                    logger.debug(
                        f"Filter: could not DM warn to {member.id} in guild {guild.id}"
                    )
            elif punishment == "timeout":
                await member.timeout(
                    timedelta(seconds=int(duration_s or 600)), reason=reason
                )
            elif punishment == "kick":
                await member.kick(reason=reason)
            elif punishment == "ban":
                await member.ban(reason=reason, delete_message_days=0)
        except (discord.Forbidden, discord.HTTPException):
            logger.warning(
                f"Filter: could not apply {punishment} to {member.id} in guild "
                f"{guild.id}"
            )

        return True

    async def _filter_delete(self, message: discord.Message) -> None:
        guild = message.guild
        me = guild.me
        if me is None or not message.channel.permissions_for(me).manage_messages:
            if guild.id not in self._filter_no_delete:
                self._filter_no_delete.add(guild.id)
                logger.warning(
                    f"Filter: missing manage_messages in guild {guild.id}, "
                    "cannot delete messages"
                )
            return
        try:
            await message.delete()
        except (discord.NotFound, discord.Forbidden):
            logger.debug(
                f"Filter: could not delete message {message.id} in guild {guild.id}"
            )

    async def _filter_log(
        self,
        guild_id: int,
        member: Optional[discord.Member],
        channel: Optional[discord.abc.GuildChannel],
        filter_key: str,
        punishment: str,
        content_excerpt: str,
        via_automod: bool = False,
        *,
        matched: Optional[str] = None,
        action: Optional[str] = None,
        jump_url: Optional[str] = None,
        user_id: Optional[int] = None,
    ) -> None:
        channel_id = getattr(self, "_filter_logs", {}).get(guild_id)
        if channel_id is None:
            return

        guild = self.bot.get_guild(guild_id)
        if guild is None:
            return
        log_channel = guild.get_channel(channel_id)
        if log_channel is None:
            try:
                log_channel = await guild.fetch_channel(channel_id)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                return

        excerpt = discord.utils.escape_mentions((content_excerpt or "").strip())[:200]
        member_value = "`unknown`"
        if member is not None:
            member_value = f"{member.mention} (`{member.id}`)"
        elif user_id is not None:
            member_value = f"`{user_id}`"

        embed = discord.Embed(
            title=f"Filter triggered: {FILTER_INFO[filter_key][0]}",
            color=COLORS.warn,
            timestamp=discord.utils.utcnow(),
        )
        embed.add_field(name="Member", value=member_value, inline=False)
        embed.add_field(
            name="Channel",
            value=channel.mention if channel is not None else "`unknown`",
            inline=True,
        )
        embed.add_field(name="Punishment", value=f"`{punishment}`", inline=True)
        embed.add_field(
            name="Content", value=excerpt or "`No text content.`", inline=False
        )
        if matched:
            embed.add_field(
                name="Matched",
                value=discord.utils.escape_mentions(matched)[:200],
                inline=False,
            )
        if action:
            embed.add_field(name="Action", value=f"`{action}`", inline=True)
        if jump_url:
            embed.add_field(
                name="Message", value=f"[Jump]({jump_url})", inline=True
            )
        embed.set_footer(
            text="via Automod" if via_automod else "via client-side"
        )

        try:
            await log_channel.send(embed=embed)
        except (discord.Forbidden, discord.HTTPException):
            logger.debug(
                f"Filter: could not send log to {log_channel.id} in guild {guild.id}"
            )

    # ------------------------------------------------------------------ embeds #

    async def _filter_status_embed(
        self, guild: discord.Guild, filter_key: str
    ) -> discord.Embed:
        label = FILTER_INFO[filter_key][0]
        config = self._filter_get_config(guild.id, filter_key) or {}
        enabled = bool(config.get("enabled"))
        backend = self._filter_backend_of(filter_key, guild.id)
        punishment = config.get("punishment", "delete")
        duration = config.get("duration_s")
        threshold = self._filter_threshold(guild.id, filter_key)

        if filter_key == "word":
            threshold_text = (
                f"{len(self._filter_words_list(guild.id))} blocked words"
            )
        elif filter_key == "links":
            threshold_text = (
                f"{len(threshold.get('whitelist') or [])} whitelisted domains"
            )
        elif filter_key == "invites":
            threshold_text = "Any invite link"
        elif filter_key == "spam":
            threshold_text = (
                f"reference {threshold.get('count', 5)} messages in "
                f"{threshold.get('seconds', 5)} seconds"
            )
        elif filter_key == "mentions":
            threshold_text = f"more than {threshold.get('count', 5)} mentions"
        else:
            threshold_text = ", ".join(
                f"{name} `{value}`" for name, value in threshold.items()
            )

        punishment_text = f"`{punishment}`"
        if punishment == "timeout" and duration:
            punishment_text += f" for `{duration}s`"

        embed = discord.Embed(
            title=f"{label} filter",
            color=COLORS.approve if enabled else COLORS.neutral,
        )
        embed.add_field(
            name="State",
            value="**Enabled**" if enabled else "**Disabled**",
            inline=True,
        )
        embed.add_field(name="Backend", value=f"`{backend}`", inline=True)
        embed.add_field(name="Punishment", value=punishment_text, inline=True)
        embed.add_field(
            name="Threshold", value=threshold_text or "`none`", inline=False
        )
        embed.add_field(
            name="Exemptions",
            value=f"{self._filter_exempt_count(guild.id, filter_key)} configured",
            inline=False,
        )

        if backend == "automod":
            rule_id = config.get("automod_rule_id")
            rule_value = "**missing**"
            if rule_id:
                try:
                    rule = await guild.fetch_automod_rule(rule_id)
                except discord.NotFound:
                    rule_value = "**missing** (stale reference)"
                except discord.HTTPException:
                    rule_value = "`unknown` (Discord error)"
                else:
                    expected = _TRIGGER_TYPES.get(filter_key)
                    trigger = rule.trigger.type
                    mismatch = expected is not None and trigger != expected
                    rule_value = (
                        f"`{rule.id}` · trigger `{trigger.name}`"
                        + (" · **mismatched**" if mismatch else "")
                    )
            embed.add_field(name="Automod rule", value=rule_value, inline=False)

        return embed

    def _filter_overview_embed(self, guild: discord.Guild) -> discord.Embed:
        embed = discord.Embed(title="Filter configuration", color=COLORS.neutral)
        for key, (label, _) in FILTER_INFO.items():
            config = self._filter_get_config(guild.id, key) or {}
            backend = self._filter_backend_of(key, guild.id)
            state = "enabled" if config.get("enabled") else "disabled"
            punishment = config.get("punishment", "delete")
            embed.add_field(
                name=label,
                value=f"`{backend}` · **{state}** · `{punishment}`",
                inline=True,
            )
        return embed

    def _filter_panel_embed(self, guild: discord.Guild) -> discord.Embed:
        embed = self._filter_overview_embed(guild)
        embed.title = "Filter panel"
        embed.description = "Use the buttons below to **toggle** a filter."
        return embed

    async def _filter_stats_embed(self, guild: discord.Guild) -> discord.Embed:
        enabled_automod = [
            key for key in AUTOMOD_KEYS if self._filter_is_enabled(guild.id, key)
        ]
        if self._filter_backend_of("links", guild.id) == "automod":
            enabled_automod.append("links")
        enabled_client = [
            key
            for key in CLIENT_SCAN_KEYS
            if self._filter_backend_of(key, guild.id) == "client"
            and self._filter_is_enabled(guild.id, key)
        ]

        rules = await self._filter_fetch_bore_rules(guild)
        rule_count = "`unknown`" if rules is None else f"`{len(rules)}`"
        exempt_total = sum(
            self._filter_exempt_count(guild.id, key) for key in FILTER_KEYS
        )
        log_channel = self._filter_logs.get(guild.id)
        log_value = f"<#{log_channel}>" if log_channel else "`not set`"

        embed = discord.Embed(title="Filter statistics", color=COLORS.neutral)
        embed.add_field(
            name="Automod filters",
            value=(
                ", ".join(f"`{key}`" for key in enabled_automod)
                if enabled_automod
                else "`none`"
            ),
            inline=False,
        )
        embed.add_field(
            name="Client filters",
            value=(
                ", ".join(f"`{key}`" for key in enabled_client)
                if enabled_client
                else "`none`"
            ),
            inline=False,
        )
        embed.add_field(name="Bore Automod rules", value=rule_count, inline=True)
        embed.add_field(
            name="Blocked words",
            value=f"`{len(self._filter_words_list(guild.id))}`",
            inline=True,
        )
        embed.add_field(name="Exemptions", value=f"`{exempt_total}`", inline=True)
        embed.add_field(name="Log channel", value=log_value, inline=True)
        return embed

    async def _filter_automod_status_embed(
        self, guild: discord.Guild
    ) -> discord.Embed:
        rules = await self._filter_fetch_bore_rules(guild)
        embed = discord.Embed(title="Automod rule status", color=COLORS.neutral)
        if rules is None:
            embed.description = (
                "Could not read Automod rules. The bot needs **Manage Server**."
            )
            return embed

        by_name = {rule.name: rule for rule in rules}
        keys = list(AUTOMOD_KEYS)
        if self._filter_backend_of("links", guild.id) == "automod":
            keys.append("links")

        for key in keys:
            config = self._filter_get_config(guild.id, key) or {}
            enabled = bool(config.get("enabled"))
            rule = by_name.get(_rule_name(key))
            if rule is None:
                value = "**missing**" if enabled else "no rule (disabled)"
            else:
                expected = _TRIGGER_TYPES.get(key)
                mismatch = (
                    expected is not None and rule.trigger.type != expected
                )
                value = (
                    f"`{rule.id}` · trigger `{rule.trigger.type.name}`"
                    + (" · **mismatched**" if mismatch else "")
                    + ("" if rule.enabled else " · disabled in Discord")
                )
            embed.add_field(name=FILTER_INFO[key][0], value=value, inline=False)

        known = {_rule_name(key) for key in keys}
        stale = sorted(rule.name for rule in rules if rule.name not in known)
        if stale:
            embed.add_field(
                name="Unrecognised rules",
                value="\n".join(f"`{name}`" for name in stale),
                inline=False,
            )
        return embed

    # -------------------------------------------------------------- listener #

    @commands.Cog.listener()
    async def on_automod_action(self, execution: discord.AutoModAction) -> None:
        try:
            await self._filter_on_automod_action(execution)
        except Exception:
            logger.exception("Filter: on_automod_action failed")

    async def _filter_on_automod_action(
        self, execution: discord.AutoModAction
    ) -> None:
        guild = self.bot.get_guild(execution.guild_id)
        if guild is None:
            return

        filter_key: Optional[str] = None
        try:
            rule = await execution.fetch_rule()
        except discord.HTTPException:
            rule = None
        if rule is not None:
            filter_key = _key_from_rule_name(rule.name)
        else:
            filter_key = getattr(self, "_filter_rule_lookup", {}).get(
                (execution.guild_id, execution.rule_id)
            )
        if filter_key is None:
            return

        if self._filter_backend_of(filter_key, guild.id) != "automod":
            return
        if not self._filter_is_enabled(guild.id, filter_key):
            return

        member = guild.get_member(execution.user_id)
        channel = (
            guild.get_channel(execution.channel_id)
            if execution.channel_id
            else None
        )
        action_name = (
            "timeout"
            if execution.action.type == discord.AutoModRuleActionType.timeout
            else "delete"
        )
        matched = execution.matched_keyword or execution.matched_content
        jump_url = None
        if execution.channel_id and execution.message_id:
            jump_url = (
                f"https://discord.com/channels/{guild.id}/"
                f"{execution.channel_id}/{execution.message_id}"
            )

        await self._filter_log(
            guild.id,
            member,
            channel,
            filter_key,
            action_name,
            execution.content or "",
            True,
            matched=matched,
            action=action_name,
            jump_url=jump_url,
            user_id=execution.user_id,
        )

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if message.guild is None or message.author.bot:
            return
        if not hasattr(message.author, "roles"):
            return

        try:
            await self._filter_process_client_side(message)
        except Exception:
            logger.exception("Filter: client-side on_message failed")

    async def _filter_process_client_side(
        self, message: discord.Message
    ) -> None:
        guild = message.guild
        guild_id = guild.id
        member = message.author
        role_ids = tuple(role.id for role in member.roles)

        for key in CLIENT_SCAN_KEYS:
            if self._filter_backend_of(key, guild_id) != "client":
                continue
            config = self._filter_get_config(guild_id, key)
            if not config or not config.get("enabled"):
                continue
            if self._filter_is_exempt(
                guild_id,
                key,
                user_id=member.id,
                role_ids=role_ids,
                channel_id=message.channel.id,
            ):
                continue

            threshold = self._filter_threshold(guild_id, key)
            if key == "links":
                hit = self._filter_detect_links(message.content, threshold)
            elif key == "caps":
                hit = self._filter_detect_caps(message.content, threshold)
            elif key == "emoji":
                hit = self._filter_detect_emoji(message.content, threshold)
            else:
                hit = self._filter_detect_walloftext(message.content, threshold)
            if not hit:
                continue

            punishment = config.get("punishment", "delete")
            duration_s = config.get("duration_s")
            reason = f"{FILTER_INFO[key][0]} filter triggered"
            should_delete = await self._filter_punish_client(
                message, member, key, punishment, duration_s, reason
            )
            if should_delete:
                await self._filter_delete(message)
            await self._filter_log(
                guild_id,
                member,
                message.channel,
                key,
                punishment,
                message.content,
            )
            return

    # --------------------------------------------------------------- commands #

    @commands.group(
        name="filter",
        aliases=["automod", "automoderator"],
        invoke_without_command=True,
        description="Configure the message filter.",
        example="setup",
    )
    @has_permissions(manage_guild=True)
    @commands.guild_only()
    async def filter(self, ctx: Context):
        return await ctx.send_help(ctx.command)

    @filter.command(
        name="setup",
        aliases=[],
        description="Run the interactive filter setup.",
        example="",
    )
    @has_permissions(manage_guild=True)
    @commands.guild_only()
    async def filter_setup(self, ctx: Context):
        embed = discord.Embed(
            title="Filter setup",
            color=COLORS.neutral,
            description="Select the filters you want to **enable**.",
        )
        return await ctx.send(embed=embed, view=_FilterSetupSelectView(ctx, self))

    @filter.command(
        name="panel",
        aliases=[],
        description="Toggle filters from an interactive panel.",
        example="",
    )
    @has_permissions(manage_guild=True)
    @commands.guild_only()
    async def filter_panel(self, ctx: Context):
        return await ctx.send(
            embed=self._filter_panel_embed(ctx.guild),
            view=_FilterPanelView(ctx, self),
        )

    @filter.command(
        name="logs",
        aliases=[],
        description="Set the channel filter logs are sent to.",
        example="#mod-logs",
    )
    @has_permissions(manage_guild=True)
    @commands.guild_only()
    async def filter_logs(
        self, ctx: Context, channel: Optional[discord.TextChannel] = None
    ):
        current = self._filter_logs.get(ctx.guild.id)
        if channel is None:
            if current is None:
                return await ctx.warn("No **filter log channel** is set.")
            target = ctx.guild.get_channel(current)
            mention = target.mention if target else f"`{current}`"
            return await ctx.approve(f"Filter logs are sent to {mention}.")

        await self.bot.pool.execute(
            "INSERT INTO filter_logs (guild_id, channel_id) VALUES ($1, $2) "
            "ON CONFLICT (guild_id) DO UPDATE SET channel_id = EXCLUDED.channel_id",
            ctx.guild.id,
            channel.id,
        )
        self._filter_logs[ctx.guild.id] = channel.id
        return await ctx.approve(f"Filter logs will be sent to {channel.mention}.")

    @filter.command(
        name="list",
        aliases=[],
        description="Show every filter and its current state.",
        example="",
    )
    @has_permissions(manage_guild=True)
    @commands.guild_only()
    async def filter_list(self, ctx: Context):
        return await ctx.send(embed=self._filter_overview_embed(ctx.guild))

    @filter.command(
        name="stats",
        aliases=[],
        description="Show filter usage and rule statistics.",
        example="",
    )
    @has_permissions(manage_guild=True)
    @commands.guild_only()
    async def filter_stats(self, ctx: Context):
        return await ctx.send(embed=await self._filter_stats_embed(ctx.guild))

    @filter.command(
        name="reset",
        aliases=[],
        description="Delete every filter setting for this server.",
        example="",
    )
    @has_permissions(manage_guild=True)
    @commands.guild_only()
    async def filter_reset(self, ctx: Context):
        async def on_confirm(interaction: discord.Interaction) -> str:
            deleted = await self._filter_delete_automod_rules(ctx.guild)
            await self._filter_reset(ctx.guild.id)
            if deleted < 0:
                return (
                    "Filter settings were reset, but the Automod rules could not "
                    "be listed. Run `filter automod reset` to retry."
                )
            return (
                "Every **filter setting** was reset for this server and "
                f"**{deleted}** Automod rule(s) were deleted."
            )

        view = _FilterConfirmView(
            ctx,
            self,
            title="Reset filter settings",
            description=(
                "This deletes **every filter**, exemption, blocked word and "
                "`[bore]` Automod rule for this server."
            ),
            confirm_label="Reset everything",
            on_confirm=on_confirm,
        )
        return await ctx.send(embed=view.embed, view=view)

    @filter.group(
        name="automod",
        aliases=[],
        invoke_without_command=True,
        description="Inspect and repair the Automod rules owned by the bot.",
        example="status",
    )
    @has_permissions(manage_guild=True)
    @commands.guild_only()
    async def filter_automod(self, ctx: Context):
        return await ctx.send_help(ctx.command)

    @filter_automod.command(
        name="status",
        aliases=[],
        description="Compare the configuration with the live Automod rules.",
        example="",
    )
    @has_permissions(manage_guild=True)
    @commands.guild_only()
    async def filter_automod_status(self, ctx: Context):
        return await ctx.send(
            embed=await self._filter_automod_status_embed(ctx.guild)
        )

    @filter_automod.command(
        name="sync",
        aliases=[],
        description="Create, update or remove the bot's Automod rules.",
        example="",
    )
    @has_permissions(manage_guild=True)
    @commands.guild_only()
    async def filter_automod_sync(self, ctx: Context):
        results = await self._filter_sync_automod_rules(ctx.guild)
        if not results:
            return await ctx.warn(
                "No filter uses the **Automod** backend, so there is nothing to sync."
            )
        lines = [
            f"**{FILTER_INFO[key][0]}**: `{status}`"
            for key, status in results.items()
        ]
        failed = any("error" in status for status in results.values())
        embed = discord.Embed(
            title="Automod sync",
            color=COLORS.warn if failed else COLORS.approve,
            description="\n".join(lines),
        )
        return await ctx.send(embed=embed)

    @filter_automod.command(
        name="reset",
        aliases=[],
        description="Delete every Automod rule owned by the bot.",
        example="",
    )
    @has_permissions(manage_guild=True)
    @commands.guild_only()
    async def filter_automod_reset(self, ctx: Context):
        async def on_confirm(interaction: discord.Interaction) -> str:
            deleted = await self._filter_delete_automod_rules(ctx.guild)
            await self.bot.pool.execute(
                "UPDATE filter_config SET automod_rule_id = NULL "
                "WHERE guild_id = $1",
                ctx.guild.id,
            )
            await self.bot.pool.execute(
                "DELETE FROM filter_rule_meta WHERE guild_id = $1",
                ctx.guild.id,
            )
            for entry in self._filter_config.get(ctx.guild.id, {}).values():
                entry["automod_rule_id"] = None
            self._filter_rule_lookup = {
                key: value
                for key, value in getattr(self, "_filter_rule_lookup", {}).items()
                if key[0] != ctx.guild.id
            }
            if deleted < 0:
                return (
                    "Could not list the Automod rules. The bot needs "
                    "**Manage Server**."
                )
            return (
                f"Deleted **{deleted}** `[bore]` Automod rule(s). Filter "
                "settings were left untouched."
            )

        view = _FilterConfirmView(
            ctx,
            self,
            title="Reset Automod rules",
            description=(
                "This deletes every `[bore]` Automod rule in this server. "
                "Rules created by other apps are never touched."
            ),
            confirm_label="Delete rules",
            on_confirm=on_confirm,
        )
        return await ctx.send(embed=view.embed, view=view)

    # The key groups are only reachable through filter, so they are attached
    # here instead of being class attributes (which CogMeta would register as
    # top-level commands).
    for _key in FILTER_KEYS:
        filter.add_command(_FILTER_GROUPS[_key])
    del _key
