from __future__ import annotations

import asyncio
import html
import io
import os
import re
import secrets
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

import discord
from discord.ext import commands
from discord.ext.commands import BucketType, cooldown

from base.config import COLORS, TRANSCRIPT_DIR, TRANSCRIPT_RETENTION_DAYS, TRANSCRIPT_URL_BASE
from base.context import Context
from base.managers.predicates import has_permissions
from base.managers.types import CogMeta
from loguru import logger

_TICKETS_SCHEMA = """
CREATE TABLE IF NOT EXISTS ticket_panels (
    id                BIGSERIAL PRIMARY KEY,
    guild_id          BIGINT      NOT NULL,
    channel_id        BIGINT      NOT NULL,
    message_id        BIGINT      UNIQUE,
    category_id       BIGINT      NOT NULL,
    support_role_id   BIGINT,
    log_channel_id    BIGINT,
    title             TEXT        NOT NULL DEFAULT 'Support',
    description       TEXT,
    emoji             TEXT        NOT NULL DEFAULT '🎫',
    enabled           BOOLEAN     NOT NULL DEFAULT TRUE,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS ticket_panels_guild ON ticket_panels(guild_id);

CREATE TABLE IF NOT EXISTS tickets (
    id                      BIGSERIAL PRIMARY KEY,
    guild_id                BIGINT      NOT NULL,
    panel_id                BIGINT      NOT NULL REFERENCES ticket_panels(id) ON DELETE CASCADE,
    channel_id              BIGINT      UNIQUE,
    user_id                 BIGINT      NOT NULL,
    claimed_by              BIGINT,
    status                  TEXT        NOT NULL DEFAULT 'open',
    reason                  TEXT,
    closed_by               BIGINT,
    closed_at               TIMESTAMPTZ,
    transcript_channel_id   BIGINT,
    transcript_message_id   BIGINT,
    created_at              TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS tickets_guild_status ON tickets(guild_id, status);
CREATE INDEX IF NOT EXISTS tickets_user ON tickets(user_id);
CREATE INDEX IF NOT EXISTS tickets_channel ON tickets(channel_id);
CREATE UNIQUE INDEX IF NOT EXISTS tickets_one_open_per_user_per_panel
    ON tickets(panel_id, user_id) WHERE status = 'open';

CREATE TABLE IF NOT EXISTS ticket_transcripts (
    token          TEXT PRIMARY KEY,
    ticket_id      BIGINT NOT NULL,
    guild_id       BIGINT NOT NULL,
    message_count  INT NOT NULL DEFAULT 0,
    truncated      BOOLEAN NOT NULL DEFAULT FALSE,
    views          INT NOT NULL DEFAULT 0,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    expires_at     TIMESTAMPTZ NOT NULL
);
CREATE INDEX IF NOT EXISTS ticket_transcripts_ticket
    ON ticket_transcripts(ticket_id);
CREATE INDEX IF NOT EXISTS ticket_transcripts_expires
    ON ticket_transcripts(expires_at);

ALTER TABLE tickets ADD COLUMN IF NOT EXISTS transcript_token TEXT;
"""


def _sanitize_channel_name(raw: str, fallback_id: int) -> str:
    name = (raw or "").lower()
    name = re.sub(r"[^a-z0-9-]", "-", name)
    name = re.sub(r"-{2,}", "-", name)
    name = name.strip("-")
    name = name[:90].strip("-")
    if not name:
        name = f"ticket-{fallback_id}"
    return name


class PanelTextModal(discord.ui.Modal):
    def __init__(
        self,
        wizard: "PanelWizardView",
        title: str,
        description: Optional[str],
        emoji: str,
    ) -> None:
        super().__init__(title="Edit panel text")
        self.wizard = wizard
        self.title_input = discord.ui.TextInput(
            label="Title",
            required=False,
            max_length=100,
            placeholder=title,
        )
        self.desc_input = discord.ui.TextInput(
            label="Description",
            required=False,
            max_length=1000,
            style=discord.TextStyle.paragraph,
            placeholder=description or "Click the button below to open a private ticket.",
        )
        self.emoji_input = discord.ui.TextInput(
            label="Emoji",
            required=False,
            max_length=32,
            placeholder=emoji,
        )
        self.add_item(self.title_input)
        self.add_item(self.desc_input)
        self.add_item(self.emoji_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        title = str(self.title_input.value).strip() if self.title_input.value else ""
        desc = str(self.desc_input.value).strip() if self.desc_input.value else ""
        emoji = str(self.emoji_input.value).strip() if self.emoji_input.value else ""
        if title:
            self.wizard.title = title
        if desc:
            self.wizard.description = desc
        if emoji:
            self.wizard.emoji = emoji
        await interaction.response.send_message("Panel text updated.", ephemeral=True)


class PanelWizardView(discord.ui.View):
    def __init__(
        self,
        cog: "Tickets",
        ctx: Context,
        target_channel: discord.TextChannel,
    ) -> None:
        super().__init__(timeout=300)
        self.cog = cog
        self.ctx = ctx
        self.channel = target_channel
        self.category_id: Optional[int] = None
        self.support_role_id: Optional[int] = None
        self.log_channel_id: Optional[int] = None
        self.title: str = "Support"
        self.description: Optional[str] = None
        self.emoji: str = "🎫"
        self.done: bool = False

        guild = ctx.guild
        categories = list(guild.categories)[:25] if guild else []
        cat_options = [
            discord.SelectOption(label=c.name[:100], value=str(c.id))
            for c in categories
        ]
        self.category_select = discord.ui.Select(
            placeholder="Ticket category",
            options=cat_options,
            min_values=1,
            max_values=1,
        )
        self.category_select.callback = self._on_category
        self.add_item(self.category_select)

        roles = [r for r in guild.roles if r.id != guild.id] if guild else []
        role_options = [
            discord.SelectOption(label="No support role", value="none", description="Tickets are open to all staff")
        ]
        for role in roles[:24]:
            role_options.append(
                discord.SelectOption(label=role.name[:100], value=str(role.id))
            )
        self.role_select = discord.ui.Select(
            placeholder="Support role",
            options=role_options,
            min_values=1,
            max_values=1,
        )
        self.role_select.callback = self._on_role
        self.add_item(self.role_select)

        text_channels = [c for c in guild.text_channels] if guild else []
        log_options = [
            discord.SelectOption(label="No log channel", value="none", description="Transcripts are not logged")
        ]
        for channel in text_channels[:24]:
            log_options.append(
                discord.SelectOption(label=f"#{channel.name}"[:100], value=str(channel.id))
            )
        self.log_select = discord.ui.Select(
            placeholder="Log channel",
            options=log_options,
            min_values=1,
            max_values=1,
        )
        self.log_select.callback = self._on_log
        self.add_item(self.log_select)

        self.create_button = discord.ui.Button(
            label="Create panel",
            style=discord.ButtonStyle.success,
            disabled=True,
        )
        self.create_button.callback = self._on_create
        self.add_item(self.create_button)

        edit_button = discord.ui.Button(label="Edit text", style=discord.ButtonStyle.secondary)
        edit_button.callback = self._on_edit_text
        self.add_item(edit_button)

        cancel_button = discord.ui.Button(label="Cancel", style=discord.ButtonStyle.danger)
        cancel_button.callback = self._on_cancel
        self.add_item(cancel_button)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.ctx.author.id:
            await interaction.response.send_message("Only the creator can use this wizard.", ephemeral=True)
            return False
        return True

    def _refresh_create_button(self) -> None:
        self.create_button.disabled = self.category_id is None

    async def _on_edit_text(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(
            PanelTextModal(self, self.title, self.description, self.emoji)
        )

    async def _on_cancel(self, interaction: discord.Interaction) -> None:
        self.done = True
        self.stop()
        await interaction.response.send_message("Wizard cancelled.", ephemeral=True)

    async def _on_category(self, interaction: discord.Interaction) -> None:
        self.category_id = int(interaction.data["values"][0])
        self._refresh_create_button()
        await self._ack(interaction)

    async def _on_role(self, interaction: discord.Interaction) -> None:
        value = interaction.data["values"][0]
        self.support_role_id = None if value == "none" else int(value)
        await self._ack(interaction)

    async def _on_log(self, interaction: discord.Interaction) -> None:
        value = interaction.data["values"][0]
        self.log_channel_id = None if value == "none" else int(value)
        await self._ack(interaction)

    async def _ack(self, interaction: discord.Interaction) -> None:
        """Acknowledge the interaction AND re-render the view.

        `defer()` alone leaves the original message untouched, so the
        enable/disable state change would never appear in Discord.
        """
        await interaction.response.defer()
        try:
            await interaction.edit_original_response(view=self)
        except discord.HTTPException:
            logger.warning("Failed to refresh wizard view")  # type: ignore[name-defined]

    async def _on_create(self, interaction: discord.Interaction) -> None:
        if self.done:
            return
        self.done = True
        guild = self.ctx.guild
        assert guild is not None
        try:
            kind, detail = await self.cog._create_panel_from_wizard(
                self, guild, self.channel, self.ctx.author
            )
        except Exception:
            logger.exception("Panel creation failed in guild {} channel {}", guild.id, self.channel.id)
            if not interaction.response.is_done():
                await interaction.response.send_message("Panel creation failed. Check the logs.", ephemeral=True)
            else:
                await interaction.followup.send("Panel creation failed. Check the logs.", ephemeral=True)
            self.stop()
            return
        if kind != "ok":
            self.done = False
            if not interaction.response.is_done():
                await interaction.response.send_message(detail, ephemeral=True)
            else:
                await interaction.followup.send(detail, ephemeral=True)
            return
        self.stop()
        try:
            await interaction.response.send_message(
                f"Panel created in {self.channel.mention}. Click the button to open a ticket.",
                ephemeral=True,
            )
        except discord.HTTPException:
            logger.warning("Failed to confirm panel creation in guild {}", guild.id)


class TicketOpenView(discord.ui.View):
    def __init__(self, cog: "Tickets", panel_id: int) -> None:
        super().__init__(timeout=None)
        self.cog = cog
        self.panel_id = panel_id
        button = discord.ui.Button(
            label="Open ticket",
            emoji="🎫",
            style=discord.ButtonStyle.primary,
            custom_id=f"tickets:open:{panel_id}",
        )
        button.callback = self._on_open
        self.add_item(button)

    async def _on_open(self, interaction: discord.Interaction) -> None:
        await self.cog._ticket_open_flow(interaction, self.panel_id)


class TicketControlView(discord.ui.View):
    def __init__(self, cog: "Tickets") -> None:
        super().__init__(timeout=None)
        self.cog = cog
        claim_btn = discord.ui.Button(
            label="Claim",
            style=discord.ButtonStyle.secondary,
            custom_id="tickets:claim",
        )
        claim_btn.callback = self._on_claim
        self.add_item(claim_btn)
        unclaim_btn = discord.ui.Button(
            label="Unclaim",
            style=discord.ButtonStyle.secondary,
            custom_id="tickets:unclaim",
        )
        unclaim_btn.callback = self._on_unclaim
        self.add_item(unclaim_btn)
        close_btn = discord.ui.Button(
            label="Close",
            style=discord.ButtonStyle.danger,
            custom_id="tickets:close",
        )
        close_btn.callback = self._on_close
        self.add_item(close_btn)

    async def _ticket_for(self, interaction: discord.Interaction) -> Optional[dict[str, Any]]:
        channel_id = interaction.channel.id if interaction.channel else None
        if not channel_id:
            return None
        return await self.cog.bot.pool.fetchrow(
            "SELECT * FROM tickets WHERE channel_id = $1 AND status = 'open'", channel_id
        )

    async def _on_claim(self, interaction: discord.Interaction) -> None:
        ticket = await self._ticket_for(interaction)
        if not ticket:
            await interaction.response.send_message("This isn't an open ticket channel.", ephemeral=True)
            return
        panel = await self.cog._get_panel(ticket["panel_id"])
        ok = await self.cog._is_staff(interaction.guild, interaction.user, panel) if interaction.guild else False
        if not ok:
            await interaction.response.send_message("Only staff can use that here.", ephemeral=True)
            return
        result = await self.cog._atomic_claim(ticket, interaction.user)
        if result == "ok":
            await interaction.response.send_message(f"You are now handling this ticket.")
            await self._send_system_embed(interaction.channel, f"{interaction.user.mention} is now handling this ticket.", COLORS.approve)
        elif result == "already_you":
            await interaction.response.send_message("You are already handling this ticket.", ephemeral=True)
        else:
            claimer = ticket.get("claimed_by")
            mention = f"<@{claimer}>" if claimer else "Someone"
            await interaction.response.send_message(f"{mention} is already handling this ticket.", ephemeral=True)

    async def _on_unclaim(self, interaction: discord.Interaction) -> None:
        ticket = await self._ticket_for(interaction)
        if not ticket:
            await interaction.response.send_message("This isn't an open ticket channel.", ephemeral=True)
            return
        user = interaction.user
        allowed = False
        if ticket.get("claimed_by") == user.id:
            allowed = True
        elif interaction.guild:
            member = interaction.guild.get_member(user.id)
            if member and member.guild_permissions.manage_messages:
                allowed = True
        if not allowed:
            await interaction.response.send_message("Only the claimer or staff can unclaim this ticket.", ephemeral=True)
            return
        await self.cog.bot.pool.execute(
            "UPDATE tickets SET claimed_by = NULL WHERE channel_id = $1 AND status = 'open'",
            interaction.channel.id,
        )
        await interaction.response.send_message(f"Ticket is no longer claimed.")
        await self._send_system_embed(interaction.channel, f"{user.mention} released this ticket.", COLORS.neutral)

    async def _on_close(self, interaction: discord.Interaction) -> None:
        ticket = await self._ticket_for(interaction)
        if not ticket:
            await interaction.response.send_message("This isn't an open ticket channel.", ephemeral=True)
            return
        panel = await self.cog._get_panel(ticket["panel_id"])
        ok, why = await self.cog._is_close_allowed(interaction.guild, interaction.user, ticket, panel)
        if not ok:
            await interaction.response.send_message(why or "You cannot close this ticket.", ephemeral=True)
            return
        view = ConfirmCloseView(self.cog, ticket, panel, interaction.user.id, None)
        await interaction.response.send_message(
            "Are you sure you want to close this ticket?\n\n"
            "A transcript will be saved to the log channel before the channel is deleted.",
            view=view,
        )

    async def _send_system_embed(self, channel: Optional[discord.abc.GuildChannel], text: str, color: int) -> None:
        if not isinstance(channel, discord.TextChannel):
            return
        try:
            await channel.send(embed=discord.Embed(description=text, color=color), allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException:
            logger.warning("Failed to send system embed in {}", channel.id)


class ConfirmCloseView(discord.ui.View):
    def __init__(
        self,
        cog: "Tickets",
        ticket: dict[str, Any],
        panel: Optional[dict[str, Any]],
        closed_by: int,
        reason: Optional[str],
    ) -> None:
        super().__init__(timeout=60)
        self.cog = cog
        self.ticket = ticket
        self.panel = panel
        self.closed_by = closed_by
        self.reason = reason
        self.result: Optional[bool] = None
        self.yes_button = discord.ui.Button(
            label="Yes",
            style=discord.ButtonStyle.success,
            custom_id="tickets:close_confirm",
        )
        self.yes_button.callback = self._on_yes
        self.add_item(self.yes_button)
        self.no_button = discord.ui.Button(
            label="No",
            style=discord.ButtonStyle.danger,
            custom_id="tickets:close_cancel",
        )
        self.no_button.callback = self._on_no
        self.add_item(self.no_button)

    async def _on_yes(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.closed_by:
            await interaction.response.send_message("Only the person who started this can confirm.", ephemeral=True)
            return
        self.result = True
        await interaction.response.defer()
        try:
            await interaction.edit_original_response(content="Closing and generating transcript…", view=None)
        except discord.HTTPException:
            pass
        self.stop()
        await self.cog._perform_close(self.ticket, self.panel, self.closed_by, self.reason)

    async def _on_no(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.closed_by:
            await interaction.response.send_message("Only the person who started this can confirm.", ephemeral=True)
            return
        self.result = False
        await interaction.response.defer()
        self.stop()


class Tickets(CogMeta):
    def __init__(self, bot) -> None:
        super().__init__(bot)

    async def cog_load(self) -> None:
        try:
            Path(TRANSCRIPT_DIR).mkdir(parents=True, exist_ok=True)
        except OSError:
            # Never block the cog on transcript storage; _store_transcript
            # logs the real failure per-ticket and returns None.
            logger.warning("Could not create transcript dir {}; transcripts will be unavailable until fixed", TRANSCRIPT_DIR)
        await self.bot.pool.execute(_TICKETS_SCHEMA)
        # Both persistent views MUST be re-registered here with bot.add_view.
        # Without this, buttons on panel messages and ticket control panels
        # stop working after every restart.
        try:
            rows = await self.bot.pool.fetch(
                "SELECT id, message_id FROM ticket_panels WHERE message_id IS NOT NULL AND enabled = TRUE"
            )
        except Exception:
            logger.exception("Failed to load ticket panels for persistent views")
            rows = []
        for row in rows:
            self.bot.add_view(TicketOpenView(self, row["id"]), message_id=row["message_id"])
        self.bot.add_view(TicketControlView(self))
        self.bot.scheduler._handlers["tickets_transcript_cleanup"] = self._handle_transcript_cleanup
        now = datetime.now(timezone.utc)
        next_run = now.replace(hour=3, minute=0, second=0, microsecond=0)
        if next_run <= now:
            next_run += timedelta(days=1)
        await self.bot.scheduler.schedule("tickets_transcript_cleanup", next_run, {}, guild_id=None)
        await super().cog_load()

    async def cog_unload(self) -> None:
        self.bot.scheduler._handlers.pop("tickets_transcript_cleanup", None)
        await super().cog_unload()

    @commands.Cog.listener()
    async def on_guild_channel_delete(self, channel: discord.abc.GuildChannel) -> None:
        """Mark tickets whose channel was deleted out of band as closed."""
        if not isinstance(channel, discord.TextChannel):
            return
        try:
            await self.bot.pool.execute(
                "UPDATE tickets SET status = 'closed', closed_at = NOW() "
                "WHERE channel_id = $1 AND status = 'open'",
                channel.id,
            )
        except Exception:
            logger.exception("ticket orphan cleanup failed for channel {}", channel.id)

    @commands.group(
        name="tickets",
        aliases=["ticket", "tix"],
        invoke_without_command=True,
        example="panel create #support",
        description="Button-based support tickets",
    )
    async def tickets(self, ctx: Context) -> None:
        """Button-based support tickets"""
        await ctx.send_help(ctx.command)

    @tickets.group(
        name="panel",
        invoke_without_command=True,
        example="create #support",
        description="Manage ticket panels",
    )
    @has_permissions(manage_guild=True)
    async def tickets_panel(self, ctx: Context) -> None:
        """Manage ticket panels"""
        await ctx.send_help(ctx.command)

    @tickets_panel.command(
        name="create",
        example="#support",
        description="Create a ticket panel",
    )
    @commands.bot_has_permissions(manage_channels=True)
    async def tickets_panel_create(self, ctx: Context, channel: Optional[discord.TextChannel] = None) -> None:
        """Create a ticket panel"""
        if ctx.guild is None:
            return await ctx.warn("This command can only be used in a server.")
        target = channel or ctx.channel
        if not isinstance(target, discord.TextChannel):
            return await ctx.warn("The panel channel must be a text channel.")
        view = PanelWizardView(self, ctx, target)
        embed = discord.Embed(
            color=COLORS.neutral,
            title="Create a ticket panel",
            description=(
                "1. Choose the **category** where tickets will be created.\n"
                "2. Choose the **support role** that can see tickets.\n"
                "3. Choose an optional **log channel** for transcripts.\n"
                "4. Use **Edit text** to change the title, description, or emoji.\n"
                "5. Press **Create panel**."
            ),
        )
        await ctx.send(embed=embed, view=view)

    @tickets_panel.command(
        name="list",
        example="",
        description="List all ticket panels",
    )
    async def tickets_panel_list(self, ctx: Context) -> None:
        """List all ticket panels"""
        if ctx.guild is None:
            return await ctx.warn("This command can only be used in a server.")
        rows = await self.bot.pool.fetch(
            "SELECT * FROM ticket_panels WHERE guild_id = $1 ORDER BY id", ctx.guild.id
        )
        if not rows:
            return await ctx.warn("No ticket panels exist in this server.")
        lines: list[str] = []
        for row in rows:
            channel = ctx.guild.get_channel(row["channel_id"]) if ctx.guild else None
            channel_mention = channel.mention if channel else f"<#{row['channel_id']}>"
            category = ctx.guild.get_channel(row["category_id"]) if ctx.guild else None
            category_name = category.name if category else "deleted"
            role_mention = f"<@&{row['support_role_id']}>" if row["support_role_id"] else "none"
            log_channel = ctx.guild.get_channel(row["log_channel_id"]) if row["log_channel_id"] else None
            log_text = log_channel.mention if log_channel else ("none" if not row["log_channel_id"] else f"<#{row['log_channel_id']}>")
            lines.append(
                f"**#{row['id']}** · {row['title']} · {channel_mention} · category `{category_name}` · role {role_mention} · log {log_text}"
            )
        embeds: list[discord.Embed] = []
        for i in range(0, len(lines), 10):
            chunk = lines[i : i + 10]
            page = i // 10 + 1
            pages = (len(lines) + 9) // 10
            embeds.append(
                discord.Embed(
                    color=COLORS.neutral,
                    title="Ticket panels",
                    description="\n".join(chunk),
                ).set_footer(text=f"Page {page}/{pages} • {len(lines)} panel(s)")
            )
        await ctx.paginate(embeds)

    @tickets_panel.command(
        name="remove",
        example="1 --force",
        description="Remove a ticket panel",
        flags=[commands.Flag(name="force", default=False)],
    )
    @commands.bot_has_permissions(manage_channels=True)
    async def tickets_panel_remove(
        self,
        ctx: Context,
        panel_id: int,
        *,
        force: bool = False,
    ) -> None:
        """Remove a ticket panel"""
        if ctx.guild is None:
            return await ctx.warn("This command can only be used in a server.")
        row = await self.bot.pool.fetchrow(
            "SELECT * FROM ticket_panels WHERE id = $1 AND guild_id = $2", panel_id, ctx.guild.id
        )
        if not row:
            return await ctx.warn("No such panel in this server.")
        open_count: int = await self.bot.pool.fetchval(
            "SELECT COUNT(*) FROM tickets WHERE panel_id = $1 AND status = 'open'", panel_id
        )
        if open_count and not force:
            return await ctx.warn(
                f"This panel has {open_count} open tickets. Close them first, or re-run with `--force` to close them."
            )
        if open_count and force:
            open_tickets = await self.bot.pool.fetch(
                "SELECT * FROM tickets WHERE panel_id = $1 AND status = 'open'", panel_id
            )
            for ticket in open_tickets:
                channel = ctx.guild.get_channel(ticket["channel_id"]) if ticket["channel_id"] else None
                if isinstance(channel, discord.TextChannel):
                    await self._perform_close(dict(ticket), dict(row), ctx.author.id, None)
                else:
                    await self.bot.pool.execute(
                        "UPDATE tickets SET status = 'closed', closed_by = $1, closed_at = NOW() "
                        "WHERE id = $2",
                        ctx.author.id,
                        ticket["id"],
                    )
        if row["message_id"]:
            channel = ctx.guild.get_channel(row["channel_id"])
            if isinstance(channel, discord.TextChannel):
                try:
                    message = await channel.fetch_message(row["message_id"])
                    await message.delete()
                except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                    logger.warning("Failed to delete panel message {} in {}", row["message_id"], row["channel_id"])
        await self.bot.pool.execute("DELETE FROM ticket_panels WHERE id = $1", panel_id)
        await ctx.approve("Panel removed.")

    @tickets_panel.command(
        name="resend",
        example="1",
        description="Re-post a ticket panel message",
    )
    @commands.bot_has_permissions(manage_channels=True)
    async def tickets_panel_resend(self, ctx: Context, panel_id: int) -> None:
        """Re-post a ticket panel message"""
        if ctx.guild is None:
            return await ctx.warn("This command can only be used in a server.")
        row = await self.bot.pool.fetchrow(
            "SELECT * FROM ticket_panels WHERE id = $1 AND guild_id = $2", panel_id, ctx.guild.id
        )
        if not row:
            return await ctx.warn("No such panel in this server.")
        channel = ctx.guild.get_channel(row["channel_id"])
        if not isinstance(channel, discord.TextChannel):
            return await ctx.warn("The panel channel no longer exists.")
        try:
            message = await channel.send(embed=self._panel_embed(row), view=TicketOpenView(self, row["id"]))
        except discord.HTTPException:
            logger.exception("Failed to resend panel {} in {}", row["id"], row["channel_id"])
            return await ctx.warn("I couldn't post the panel message. Check my permissions.")
        await self.bot.pool.execute(
            "UPDATE ticket_panels SET message_id = $1, enabled = TRUE WHERE id = $2",
            message.id,
            row["id"],
        )
        await ctx.approve(f"Panel re-posted in {channel.mention}.")

    # ------------------------------------------------------------------
    # Panel creation helper
    # ------------------------------------------------------------------

    def _panel_embed(self, row: dict[str, Any]) -> discord.Embed:
        title = row.get("title") or "Support"
        description = row.get("description") or "Click the button below to open a private ticket."
        embed = discord.Embed(
            color=COLORS.neutral,
            title=title,
            description=description,
        )
        embed.set_footer(text=f"Panel #{row['id']}")
        return embed

    async def _create_panel_from_wizard(
        self,
        wizard: PanelWizardView,
        guild: discord.Guild,
        target_channel: discord.TextChannel,
        author: Any,
    ) -> tuple[str, str]:
        bot_member = guild.me
        if bot_member is None or not bot_member.guild_permissions.manage_channels or not bot_member.guild_permissions.manage_roles:
            return "error", "I need **manage_channels** and **manage_roles** permissions in this server."
        category = guild.get_channel(wizard.category_id)
        if not isinstance(category, discord.CategoryChannel):
            return "error", "The chosen category no longer exists."
        if not category.permissions_for(bot_member).manage_channels:
            return "error", "I can't manage channels in that category."
        if wizard.log_channel_id:
            log_channel = guild.get_channel(wizard.log_channel_id)
            if not isinstance(log_channel, discord.TextChannel):
                return "error", "The chosen log channel no longer exists."
            perms = log_channel.permissions_for(bot_member)
            if not perms.send_messages or not perms.attach_files:
                return "error", "I need send_messages and attach_files in the log channel."
        if wizard.support_role_id:
            role = guild.get_role(wizard.support_role_id)
            if role is None:
                return "error", "The chosen support role no longer exists."
            if role.id == guild.id:
                return "error", "The support role cannot be `@everyone`."

        panel = await self.bot.pool.fetchrow(
            """
            INSERT INTO ticket_panels
                (guild_id, channel_id, message_id, category_id, support_role_id,
                 log_channel_id, title, description, emoji, enabled)
            VALUES ($1, $2, NULL, $3, $4, $5, $6, $7, $8, TRUE)
            RETURNING *
            """,
            guild.id,
            target_channel.id,
            wizard.category_id,
            wizard.support_role_id,
            wizard.log_channel_id,
            wizard.title,
            wizard.description,
            wizard.emoji,
        )
        try:
            message = await target_channel.send(
                embed=self._panel_embed(panel),
                view=TicketOpenView(self, panel["id"]),
            )
        except discord.HTTPException:
            logger.exception("Failed to post panel {} in {}", panel["id"], target_channel.id)
            await self.bot.pool.execute("DELETE FROM ticket_panels WHERE id = $1", panel["id"])
            return "error", "I couldn't post the panel message. Check my permissions."
        await self.bot.pool.execute(
            "UPDATE ticket_panels SET message_id = $1 WHERE id = $2", message.id, panel["id"]
        )
        try:
            await self.ctx_send_approve(target_channel, author, f"Panel created in {target_channel.mention}. Click the button to open a ticket.")
        except Exception:
            pass
        return "ok", ""

    async def ctx_send_approve(self, channel: discord.TextChannel, author: Any, text: str) -> None:
        await channel.send(
            embed=discord.Embed(color=COLORS.approve, description=f"{author.mention}: {text}"),
            allowed_mentions=discord.AllowedMentions.none(),
        )

    # ------------------------------------------------------------------
    # Open flow (button)
    # ------------------------------------------------------------------

    async def _ticket_open_flow(self, interaction: discord.Interaction, panel_id: int) -> None:
        try:
            await interaction.response.defer(ephemeral=True, thinking=True)
        except Exception:
            return
        guild = interaction.guild
        if guild is None:
            await interaction.followup.send("This button can only be used in a server.", ephemeral=True)
            return
        panel = await self.bot.pool.fetchrow(
            "SELECT * FROM ticket_panels WHERE id = $1 AND enabled = TRUE", panel_id
        )
        if not panel:
            await interaction.followup.send("This panel is no longer active.", ephemeral=True)
            return
        existing = await self.bot.pool.fetchrow(
            "SELECT id, channel_id FROM tickets WHERE panel_id = $1 AND user_id = $2 AND status = 'open'",
            panel_id,
            interaction.user.id,
        )
        if existing:
            if existing["channel_id"] and guild.get_channel(existing["channel_id"]):
                await interaction.followup.send(f"You already have an open ticket: <#{existing['channel_id']}>", ephemeral=True)
                return
            await self.bot.pool.execute(
                "UPDATE tickets SET status = 'closed', closed_at = NOW() WHERE id = $1",
                existing["id"],
            )
        category = guild.get_channel(panel["category_id"])
        if not isinstance(category, discord.CategoryChannel):
            await interaction.followup.send("Ticket category no longer exists. Please contact an admin.", ephemeral=True)
            return

        ticket = await self.bot.pool.fetchrow(
            "INSERT INTO tickets (guild_id, panel_id, user_id, status) "
            "VALUES ($1, $2, $3, 'open') RETURNING *",
            guild.id,
            panel_id,
            interaction.user.id,
        )

        base_name = f"ticket-{interaction.user.name}"
        name = _sanitize_channel_name(base_name, interaction.user.id)
        if any(c.name == name for c in category.channels):
            name = f"{name}-{ticket['id']}"[:90].strip("-")
            if not name:
                name = f"ticket-{ticket['id']}"

        member = guild.get_member(interaction.user.id)
        overwrites: dict[discord.PermissionOverwrite | Any, discord.PermissionOverwrite] = {
            guild.default_role: discord.PermissionOverwrite(view_channel=False)
        }
        member_overwrite = discord.PermissionOverwrite(
            view_channel=True,
            send_messages=True,
            read_message_history=True,
            attach_files=True,
            embed_links=True,
        )
        if member is not None:
            overwrites[member] = member_overwrite
        support_role = guild.get_role(panel["support_role_id"]) if panel["support_role_id"] else None
        if support_role is not None:
            overwrites[support_role] = member_overwrite
        if guild.me is not None:
            overwrites[guild.me] = discord.PermissionOverwrite(
                view_channel=True,
                send_messages=True,
                manage_channels=True,
                manage_messages=True,
                read_message_history=True,
                embed_links=True,
                attach_files=True,
            )

        try:
            channel = await guild.create_text_channel(
                name=name,
                category=category,
                overwrites=overwrites,
                reason=f"Ticket by {interaction.user}",
            )
        except discord.Forbidden:
            await self.bot.pool.execute(
                "UPDATE tickets SET status = 'closed', closed_at = NOW() WHERE id = $1", ticket["id"]
            )
            await interaction.followup.send(
                "I don't have permission to create a channel in that category.", ephemeral=True
            )
            return
        except discord.HTTPException:
            logger.exception("Failed to create ticket channel in guild {} for ticket {}", guild.id, ticket["id"])
            await self.bot.pool.execute(
                "UPDATE tickets SET status = 'closed', closed_at = NOW() WHERE id = $1", ticket["id"]
            )
            await interaction.followup.send(
                "I don't have permission to create a channel in that category.", ephemeral=True
            )
            return

        await self.bot.pool.execute("UPDATE tickets SET channel_id = $1 WHERE id = $2", channel.id, ticket["id"])
        embed = discord.Embed(
            color=COLORS.neutral,
            title=f"Ticket #{ticket['id']}",
            description=f"**Opened by** {interaction.user.mention}\n**Panel** {panel['title']}\n\nA staff member will be with you shortly.",
        )
        embed.set_footer(text=f"Ticket #{ticket['id']} · Panel #{panel['id']}")
        content = f"<@&{panel['support_role_id']}>" if panel["support_role_id"] else None
        allowed = discord.AllowedMentions(roles=True) if content else discord.AllowedMentions.none()
        try:
            await channel.send(
                content=content,
                embed=embed,
                view=TicketControlView(self),
                allowed_mentions=allowed,
            )
        except discord.HTTPException:
            logger.warning("Failed to post control panel in ticket channel {}", channel.id)
        await interaction.followup.send(f"Your ticket is ready: {channel.mention}", ephemeral=True)

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    async def _require_ticket_channel(self, ctx: Context) -> Optional[dict[str, Any]]:
        ticket = await self.bot.pool.fetchrow(
            "SELECT * FROM tickets WHERE channel_id = $1 AND status = 'open'", ctx.channel.id
        )
        if not ticket:
            await ctx.warn("This isn't an open ticket channel.")
            return None
        return dict(ticket)

    async def _get_panel(self, panel_id: int) -> Optional[dict[str, Any]]:
        row = await self.bot.pool.fetchrow("SELECT * FROM ticket_panels WHERE id = $1", panel_id)
        return dict(row) if row else None

    def _has_role(self, user: Any, role_id: Optional[int]) -> bool:
        if not role_id:
            return False
        roles = getattr(user, "roles", []) or []
        return any(getattr(r, "id", None) == role_id for r in roles)

    async def _is_staff(self, guild: Any, user: Any, panel: Optional[dict[str, Any]]) -> bool:
        if guild is None or user is None:
            return False
        if guild.owner_id == user.id:
            return True
        member = guild.get_member(user.id) if hasattr(guild, "get_member") else None
        if member is not None:
            perms = member.guild_permissions
            if perms.manage_messages or perms.manage_guild:
                return True
            if panel and self._has_role(member, panel.get("support_role_id")):
                return True
        return False

    async def _staff_check(self, ctx: Context, panel: Optional[dict[str, Any]]) -> bool:
        ok = await self._is_staff(ctx.guild, ctx.author, panel)
        if not ok:
            await ctx.warn("Only staff can use that here.")
        return ok

    async def _atomic_claim(self, ticket: dict[str, Any], user: Any) -> str:
        updated = await self.bot.pool.fetch(
            "UPDATE tickets SET claimed_by = $1 WHERE channel_id = $2 AND status = 'open' AND claimed_by IS NULL RETURNING id",
            user.id,
            ticket["channel_id"],
        )
        if updated:
            return "ok"
        fresh = await self.bot.pool.fetchrow(
            "SELECT claimed_by FROM tickets WHERE channel_id = $1 AND status = 'open'", ticket["channel_id"]
        )
        if fresh and fresh["claimed_by"] == user.id:
            return "already_you"
        return "already_other"

    async def _is_close_allowed(
        self,
        guild: Any,
        user: Any,
        ticket: dict[str, Any],
        panel: Optional[dict[str, Any]],
    ) -> tuple[bool, Optional[str]]:
        if ticket.get("user_id") == user.id:
            return True, None
        if ticket.get("claimed_by") == user.id:
            return True, None
        if guild is not None:
            member = guild.get_member(user.id)
            if member is not None:
                if member.guild_permissions.manage_messages:
                    return True, None
                if panel and self._has_role(member, panel.get("support_role_id")):
                    return True, None
        return False, "You cannot close this ticket."

    def _member_display(self, guild: Any, user_id: Optional[int]) -> str:
        if not user_id:
            return "—"
        if guild is not None:
            member = guild.get_member(user_id)
            if member is not None:
                return escape_html(member.display_name)
        return f"<@{user_id}>"

    # ------------------------------------------------------------------
    # Claim / Unclaim / Close / Transcript commands
    # ------------------------------------------------------------------

    @tickets.command(
        name="claim",
        example="handling this now",
        description="Claim the current ticket",
    )
    async def tickets_claim(self, ctx: Context, *, reason: Optional[str] = None) -> None:
        """Claim the current ticket"""
        ticket = await self._require_ticket_channel(ctx)
        if not ticket:
            return
        panel = await self._get_panel(ticket["panel_id"])
        if not await self._staff_check(ctx, panel):
            return
        result = await self._atomic_claim(ticket, ctx.author)
        if result == "already_you":
            return await ctx.warn("You are already handling this ticket.")
        if result == "already_other":
            fresh = await self.bot.pool.fetchrow(
                "SELECT claimed_by FROM tickets WHERE channel_id = $1 AND status = 'open'", ctx.channel.id
            )
            claimer = fresh["claimed_by"] if fresh else None
            mention = f"<@{claimer}>" if claimer else "Someone"
            return await ctx.warn(f"{mention} is already handling this ticket.")
        if reason:
            await self.bot.pool.execute("UPDATE tickets SET reason = $1 WHERE id = $2", reason, ticket["id"])
        await ctx.approve("You are now handling this ticket.")
        try:
            await ctx.send(
                embed=discord.Embed(description=f"{ctx.author.mention} is now handling this ticket.", color=COLORS.approve),
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except discord.HTTPException:
            logger.warning("Failed to post claim embed in {}", ctx.channel.id)

    @tickets.command(
        name="unclaim",
        example="",
        description="Release your claim on the current ticket",
    )
    async def tickets_unclaim(self, ctx: Context) -> None:
        """Release your claim on the current ticket"""
        ticket = await self._require_ticket_channel(ctx)
        if not ticket:
            return
        if ticket.get("claimed_by") != ctx.author.id and not ctx.author.guild_permissions.manage_messages:
            return await ctx.warn("Only the claimer or staff can unclaim this ticket.")
        await self.bot.pool.execute(
            "UPDATE tickets SET claimed_by = NULL WHERE channel_id = $1 AND status = 'open'",
            ctx.channel.id,
        )
        await ctx.approve("Ticket is no longer claimed.")
        try:
            await ctx.send(
                embed=discord.Embed(description=f"{ctx.author.mention} released this ticket.", color=COLORS.neutral),
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except discord.HTTPException:
            logger.warning("Failed to post unclaim embed in {}", ctx.channel.id)

    @tickets.command(
        name="close",
        example="resolved",
        description="Close the current ticket",
    )
    async def tickets_close(self, ctx: Context, *, reason: Optional[str] = None) -> None:
        """Close the current ticket"""
        ticket = await self._require_ticket_channel(ctx)
        if not ticket:
            return
        panel = await self._get_panel(ticket["panel_id"])
        ok, why = await self._is_close_allowed(ctx.guild, ctx.author, ticket, panel)
        if not ok:
            return await ctx.warn(why or "You cannot close this ticket.")
        view = ConfirmCloseView(self, ticket, panel, ctx.author.id, reason)
        await ctx.send(
            "Are you sure you want to close this ticket?\n\n"
            "A transcript will be saved to the log channel before the channel is deleted.",
            view=view,
        )

    async def _perform_close(
        self,
        ticket: dict[str, Any],
        panel: Optional[dict[str, Any]],
        closed_by: int,
        reason: Optional[str],
    ) -> None:
        guild = self.bot.get_guild(ticket["guild_id"]) if ticket.get("guild_id") else None
        channel = guild.get_channel(ticket["channel_id"]) if guild and ticket.get("channel_id") else None

        if isinstance(channel, discord.TextChannel):
            url: Optional[str] = None
            try:
                html_bytes, txt_bytes, msg_count, trunc = await self._build_transcript(ticket, channel)
            except Exception:
                logger.exception("Transcript build failed for ticket {}", ticket["id"])
                html_bytes, txt_bytes, msg_count, trunc = b"", b"", 0, False
            url = await self._store_transcript(
                guild_id=ticket["guild_id"],
                ticket_id=ticket["id"],
                html_bytes=html_bytes,
                plaintext_bytes=txt_bytes,
                message_count=msg_count,
                truncated=trunc,
            )
            token = url.rsplit("/", 1)[-1] if url else None
            try:
                await self.bot.pool.execute(
                    "UPDATE tickets SET status = 'closed', closed_by = $1, closed_at = NOW(), "
                    "transcript_token = $2, reason = COALESCE($3, reason) WHERE id = $4",
                    closed_by,
                    token,
                    reason,
                    ticket["id"],
                )
            except Exception:
                logger.exception("Failed to mark ticket {} closed", ticket["id"])
            log_channel = guild.get_channel(panel["log_channel_id"]) if panel and panel.get("log_channel_id") else None
            if isinstance(log_channel, discord.TextChannel):
                bot_member = guild.me if guild else None
                can_send = True
                if bot_member:
                    perms = log_channel.permissions_for(bot_member)
                    can_send = bool(perms.send_messages and perms.embed_links)
                if can_send:
                    summary = discord.Embed(color=COLORS.deny, title=f"Ticket #{ticket['id']} closed")
                    summary.add_field(name="Opened by", value=f"<@{ticket['user_id']}>", inline=True)
                    claimed = f"<@{ticket['claimed_by']}>" if ticket.get("claimed_by") else "—"
                    summary.add_field(name="Claimed by", value=claimed, inline=True)
                    summary.add_field(name="Closed by", value=f"<@{closed_by}>", inline=True)
                    summary.add_field(name="Reason", value=reason or ticket.get("reason") or "—", inline=False)
                    if ticket.get("created_at"):
                        summary.add_field(name="Created at", value=discord.utils.format_dt(ticket["created_at"], style="F"), inline=False)
                    if url:
                        summary.add_field(
                            name="Transcript",
                            value=f"[Open transcript]({url})\n[Plain text]({url}?format=txt)",
                            inline=False,
                        )
                    else:
                        summary.add_field(name="Transcript", value="⚠️ unavailable — see logs", inline=False)
                    try:
                        await log_channel.send(embed=summary, allowed_mentions=discord.AllowedMentions.none())
                    except discord.HTTPException:
                        logger.warning("Failed to log transcript for ticket {} to {}", ticket["id"], log_channel.id)
            closing_text = f"This ticket has been closed by <@{closed_by}>. Deleting in 10 seconds…"
            if url:
                closing_text += f"\n\n**Transcript:** {url}"
            else:
                closing_text += "\n\n⚠️ No transcript was saved."
            try:
                await channel.send(
                    embed=discord.Embed(description=closing_text, color=COLORS.deny),
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            except discord.HTTPException:
                logger.warning("Failed to post closing embed in {}", channel.id)
            await asyncio.sleep(10)
            try:
                await channel.delete(reason=f"Ticket #{ticket['id']} closed")
            except (discord.NotFound, discord.Forbidden):
                logger.warning("Failed to delete ticket channel {} for ticket {}", channel.id, ticket["id"])
            except discord.HTTPException:
                logger.exception("Ticket channel delete failed for {}", channel.id)
        else:
            try:
                await self.bot.pool.execute(
                    "UPDATE tickets SET status = 'closed', closed_by = $1, closed_at = NOW(), reason = COALESCE($2, reason) WHERE id = $3",
                    closed_by,
                    reason,
                    ticket["id"],
                )
            except Exception:
                logger.exception("Failed to mark ticket {} closed", ticket["id"])

    @tickets.command(
        name="transcript",
        example="42",
        description="Regenerate or fetch a ticket transcript",
    )
    @cooldown(1, 10, BucketType.user)
    async def tickets_transcript(self, ctx: Context, ticket_id: Optional[int] = None) -> None:
        """Regenerate or fetch a ticket transcript"""
        if ticket_id is None:
            ticket = await self._require_ticket_channel(ctx)
            if not ticket:
                return
            panel = await self._get_panel(ticket["panel_id"])
            ok, _ = await self._is_close_allowed(ctx.guild, ctx.author, ticket, panel)
            if not ok:
                return await ctx.warn("You cannot view this ticket's transcript.")
            if ticket.get("transcript_token"):
                return await self._send_transcript_link(ctx, ticket["id"], ticket["transcript_token"])
            if not isinstance(ctx.channel, discord.TextChannel):
                return await ctx.warn("This command can only be used in a text channel.")
            html_bytes, txt_bytes, msg_count, trunc = await self._build_transcript(ticket, ctx.channel)
            url = await self._store_transcript(
                guild_id=ticket["guild_id"],
                ticket_id=ticket["id"],
                html_bytes=html_bytes,
                plaintext_bytes=txt_bytes,
                message_count=msg_count,
                truncated=trunc,
            )
            if not url:
                return await ctx.warn("Couldn't generate transcript.")
            token = url.rsplit("/", 1)[-1]
            try:
                await self.bot.pool.execute(
                    "UPDATE tickets SET transcript_token = $1 WHERE id = $2", token, ticket["id"]
                )
            except Exception:
                logger.exception("Failed to persist transcript token for ticket {}", ticket["id"])
            return await self._send_transcript_link(ctx, ticket["id"], token)

        ticket_row = await self.bot.pool.fetchrow(
            "SELECT * FROM tickets WHERE id = $1 AND guild_id = $2",
            ticket_id,
            ctx.guild.id if ctx.guild else 0,
        )
        if not ticket_row:
            return await ctx.warn("No such ticket in this server.")
        ticket = dict(ticket_row)
        panel = await self._get_panel(ticket["panel_id"])
        ok, _ = await self._is_close_allowed(ctx.guild, ctx.author, ticket, panel)
        if not ok:
            return await ctx.warn("You cannot view this ticket's transcript.")
        if ticket.get("transcript_token"):
            return await self._send_transcript_link(ctx, ticket["id"], ticket["transcript_token"])
        channel = ctx.guild.get_channel(ticket["channel_id"]) if ticket.get("channel_id") and ctx.guild else None
        if isinstance(channel, discord.TextChannel):
            html_bytes, txt_bytes, msg_count, trunc = await self._build_transcript(ticket, channel)
            url = await self._store_transcript(
                guild_id=ticket["guild_id"],
                ticket_id=ticket["id"],
                html_bytes=html_bytes,
                plaintext_bytes=txt_bytes,
                message_count=msg_count,
                truncated=trunc,
            )
            if not url:
                return await ctx.warn("Couldn't generate transcript.")
            token = url.rsplit("/", 1)[-1]
            try:
                await self.bot.pool.execute(
                    "UPDATE tickets SET transcript_token = $1 WHERE id = $2", token, ticket["id"]
                )
            except Exception:
                logger.exception("Failed to persist transcript token for ticket {}", ticket["id"])
            return await self._send_transcript_link(ctx, ticket["id"], token)
        return await ctx.warn(
            "Transcript unavailable — the ticket was closed without a log channel, or files were deleted."
        )

    async def _send_transcript_link(self, ctx: Context, ticket_id: int, token: str) -> None:
        url = f"{TRANSCRIPT_URL_BASE.rstrip('/')}/{token}"
        embed = discord.Embed(
            color=COLORS.neutral,
            title=f"Ticket #{ticket_id} transcript",
            description=f"**HTML:** {url}\n**Plain text:** {url}?format=txt",
        )
        embed.set_footer(text=f"Expires in {TRANSCRIPT_RETENTION_DAYS} days")
        await ctx.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())

    # ------------------------------------------------------------------
    # Transcript generation
    # ------------------------------------------------------------------

    async def _build_transcript(
        self,
        ticket: dict[str, Any],
        channel: discord.TextChannel,
    ) -> tuple[bytes, bytes, int, bool]:
        try:
            messages: list[discord.Message] = []
            async for m in channel.history(limit=5000, oldest_first=True):
                messages.append(m)
        except (discord.Forbidden, discord.HTTPException):
            logger.warning("Transcript unavailable for channel {}", channel.id if channel else "unknown")
            return b"", b"", 0, False

        guild_name = channel.guild.name if channel.guild else "Unknown"
        panel = await self._get_panel(ticket["panel_id"])
        panel_title = panel["title"] if panel else "Support"
        opener = self._member_display(channel.guild, ticket.get("user_id"))
        created = ticket.get("created_at")
        created_iso = created.isoformat() if hasattr(created, "isoformat") and created else "—"
        closed = ticket.get("closed_at")
        closed_iso = closed.isoformat() if hasattr(closed, "isoformat") and closed else "—"
        generated = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime())

        def build_blocks(items: list[discord.Message]) -> list[str]:
            blocks: list[str] = []
            for m in items:
                if not m.content and not m.attachments and not m.embeds:
                    continue
                avatar = ""
                try:
                    avatar = m.author.display_avatar.url
                except Exception:
                    avatar = ""
                author = getattr(m.author, "display_name", None) or getattr(m.author, "name", "Unknown")
                lines = [
                    '<div class="msg">',
                    f'<img class="avatar" src="{escape_html(avatar)}" alt="">',
                    '<div class="body">',
                    f'<span class="name">{escape_html(author)}</span>',
                    f'<span class="time">{escape_html(m.created_at.isoformat() if m.created_at else "")}</span>',
                ]
                if m.content:
                    lines.append(f'<div class="content">{escape_html(m.content)}</div>')
                if m.attachments:
                    links = "".join(
                        f'<a href="{escape_html(a.url)}">{escape_html(a.filename)}</a>'
                        for a in m.attachments
                    )
                    lines.append(f'<div class="attachments">{links}</div>')
                for emb in m.embeds:
                    parts = ['<div class="embed">']
                    if emb.title:
                        parts.append(f'<div class="title">{escape_html(emb.title)}</div>')
                    if emb.description:
                        parts.append(f'<div class="desc">{escape_html(emb.description)}</div>')
                    for field in emb.fields:
                        parts.append(
                            f"<div><strong>{escape_html(field.name)}:</strong> {escape_html(field.value)}</div>"
                        )
                    parts.append("</div>")
                    lines.append("".join(parts))
                lines.append("</div>")
                lines.append("</div>")
                blocks.append("\n".join(lines))
            return blocks

        def render(blocks: list[str], truncated_count: int) -> bytes:
            msg_html = "\n".join(blocks)
            if truncated_count > 0:
                msg_html = (
                    f"<p><em>Transcript truncated to the last {truncated_count} messages.</em></p>\n"
                    + msg_html
                )
            page = (
                "<!DOCTYPE html>\n"
                '<html lang="en">\n'
                "<head>\n"
                '  <meta charset="utf-8">\n'
                f"  <title>Ticket #{ticket['id']} \u2014 {escape_html(guild_name)}</title>\n"
                "  <style>\n"
                "    :root { color-scheme: dark; }\n"
                "    body { background:#1e1f22; color:#dbdee1;\n"
                "            font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif;\n"
                "            margin:0; padding:24px; }\n"
                "    .header { border-bottom:1px solid #3f4147; padding-bottom:16px;\n"
                "              margin-bottom:24px; }\n"
                "    .header h1 { margin:0 0 6px 0; font-size:20px; }\n"
                "    .header small { color:#949ba4; }\n"
                "    .msg { display:flex; gap:12px; padding:8px 0;\n"
                "            border-bottom:1px solid #2b2d31; }\n"
                "    .msg img.avatar { width:40px; height:40px; border-radius:50%;\n"
                "                      flex-shrink:0; }\n"
                "    .msg .body { flex:1; min-width:0; }\n"
                "    .msg .name { font-weight:600; color:#f2f3f5; }\n"
                "    .msg .time { color:#949ba4; font-size:12px; margin-left:6px; }\n"
                "    .msg .content { white-space:pre-wrap; word-wrap:break-word;\n"
                "                     margin-top:4px; }\n"
                "    .msg .attachments a { display:inline-block; margin-top:4px;\n"
                "                              color:#00a8fc; }\n"
                "    .msg .embed { border-left:4px solid #5865f2; background:#2b2d31;\n"
                "                    padding:8px 12px; margin-top:6px; border-radius:4px; }\n"
                "    .msg .embed .title { font-weight:600; color:#f2f3f5;\n"
                "                            margin-bottom:4px; }\n"
                "    .msg .embed .desc { white-space:pre-wrap; }\n"
                "    .footer { color:#949ba4; font-size:12px; text-align:center;\n"
                "              margin-top:32px; }\n"
                "  </style>\n"
                "</head>\n"
                "<body>\n"
                '  <div class="header">\n'
                f"    <h1>Ticket #{ticket['id']}</h1>\n"
                "    <small>\n"
                f"      Opened by <strong>{opener}</strong>\n"
                f"      \u00b7 Panel <strong>{escape_html(panel_title)}</strong>\n"
                f"      \u00b7 Created {escape_html(created_iso)}\n"
                f"      \u00b7 Closed {escape_html(closed_iso)}\n"
                "    </small>\n"
                "  </div>\n"
                f"  {msg_html}\n"
                f'  <div class="footer">Transcript generated by bore \u00b7 {escape_html(generated)}</div>\n'
                "</body>\n"
                "</html>"
            )
            return page.encode("utf-8")

        blocks = build_blocks(messages)
        data = render(blocks, 0)
        kept_messages: list[discord.Message] = list(messages)
        truncated = False
        if len(data) > 7_500_000:
            truncated = True
            kept: list[str] = list(blocks)
            while len(data) > 7_500_000 and len(kept) > 1:
                drop = max(1, len(kept) // 2)
                kept = kept[drop:]
                kept_messages = kept_messages[drop:]
                data = render(kept, len(kept))
        plain_lines: list[str] = [
            f"Ticket #{ticket['id']} \u2014 {guild_name}",
            f"Opened by {opener} \u00b7 Panel {panel_title}",
            f"Created {created_iso} \u00b7 Closed {closed_iso}",
            "",
        ]
        for m in kept_messages:
            if not m.content and not m.attachments and not m.embeds:
                continue
            author = getattr(m.author, "display_name", None) or getattr(m.author, "name", "Unknown")
            stamp = m.created_at.strftime("%Y-%m-%d %H:%M:%S") if m.created_at else ""
            plain_lines.append(f"[{stamp}] {author}: {m.content or ''}")
            for att in m.attachments:
                plain_lines.append(f"  [attachment: {att.filename} {att.url}]")
            for emb in m.embeds:
                head = emb.title or (emb.description or "")[:100]
                plain_lines.append(f"  [embed: {head[:100]}]")
        plaintext = "\n".join(plain_lines).encode("utf-8")
        return data, plaintext, len(kept_messages), truncated

    async def _store_transcript(
        self,
        *,
        guild_id: int,
        ticket_id: int,
        html_bytes: bytes,
        plaintext_bytes: bytes,
        message_count: int,
        truncated: bool,
    ) -> Optional[str]:
        """Write files, insert row, return public HTML URL or None."""
        if not html_bytes:
            return None
        token = secrets.token_urlsafe(16)
        base = Path(TRANSCRIPT_DIR)
        try:
            base.mkdir(parents=True, exist_ok=True)
            (base / f"{token}.html").write_bytes(html_bytes)
            (base / f"{token}.txt").write_bytes(plaintext_bytes or b"")
        except OSError:
            logger.exception("Failed to write transcript files for ticket {}", ticket_id)
            return None
        try:
            await self.bot.pool.execute(
                "INSERT INTO ticket_transcripts (token, ticket_id, guild_id, message_count, truncated, expires_at) "
                "VALUES ($1, $2, $3, $4, $5, $6)",
                token,
                ticket_id,
                guild_id,
                message_count,
                truncated,
                datetime.now(timezone.utc) + timedelta(days=TRANSCRIPT_RETENTION_DAYS),
            )
        except Exception:
            logger.exception("Failed to insert transcript row for ticket {}", ticket_id)
            return None
        return f"{TRANSCRIPT_URL_BASE.rstrip('/')}/{token}"

    async def _handle_transcript_cleanup(self, bot: Any, payload: dict) -> None:
        """Delete expired transcript files + rows, re-arm for tomorrow."""
        now = datetime.now(timezone.utc)
        try:
            rows = await self.bot.pool.fetch(
                "SELECT token FROM ticket_transcripts WHERE expires_at <= NOW()"
            )
        except Exception:
            logger.exception("Cleanup: failed to fetch expired transcripts")
            rows = []

        base = Path(TRANSCRIPT_DIR)
        deleted = 0
        for row in rows:
            for suffix in (".html", ".txt"):
                try:
                    (base / f"{row['token']}{suffix}").unlink(missing_ok=True)
                except OSError:
                    logger.warning("Cleanup: could not unlink {}", row["token"])
            deleted += 1

        if rows:
            try:
                await self.bot.pool.execute(
                    "DELETE FROM ticket_transcripts WHERE expires_at <= NOW()"
                )
            except Exception:
                logger.exception("Cleanup: failed to delete expired rows")

        if deleted:
            logger.info("Cleaned up {} expired transcript(s)", deleted)

        next_run = now.replace(hour=3, minute=0, second=0, microsecond=0)
        if next_run <= now:
            next_run += timedelta(days=1)
        await self.bot.scheduler.schedule(
            "tickets_transcript_cleanup", next_run, {}, guild_id=None
        )


def escape_html(value: Any) -> str:
    return html.escape(str(value or ""), quote=True)


__cog_name__ = "Tickets"


async def setup(bot) -> None:
    await bot.add_cog(Tickets(bot))
