"""Interactive views for the Engagement package.

- :class:`GiveawayEnter` is the persistent Enter button shared by every giveaway
  message (registered with ``bot.add_view`` in ``Giveaway.cog_load``).
- :class:`GiveawaySetupView` / :class:`GiveawaySetupModal` implement the guided
  ``giveaways`` fallback, which funnels into the same code path as
  ``giveaways start``.
- :class:`Confirm` is the invoker-only confirmation used by destructive
  leveling commands.
"""
from __future__ import annotations

from contextlib import suppress
from typing import TYPE_CHECKING, Optional

import discord
from discord import ButtonStyle, Embed, Interaction, ui

from base.config import COLORS, EMOJIS

if TYPE_CHECKING:
    from base.context import Context

ENTER_CUSTOM_ID = "bore:engagement:enter"


class InteractionReporter:
    """Answers interactions with the same ``approve``/``warn`` style as Context."""

    def __init__(self, interaction: Interaction):
        self._interaction = interaction

    async def _send(self, message: str, color: int, emoji: str) -> Optional[discord.Message]:
        interaction = self._interaction
        embed = Embed(
            description=f"{emoji} {interaction.user.mention}: {message}",
            color=color,
        )
        if interaction.response.is_done():
            return await interaction.followup.send(embed=embed, ephemeral=True)
        return await interaction.response.send_message(embed=embed, ephemeral=True)

    async def approve(self, message: str) -> Optional[discord.Message]:
        return await self._send(message, COLORS.approve, EMOJIS.APPROVE)

    async def warn(self, message: str) -> Optional[discord.Message]:
        return await self._send(message, COLORS.warn, EMOJIS.WARN)


class GiveawayEnter(discord.ui.View):
    """Persistent giveaway Enter button — global, one instance for all messages."""

    def __init__(self):
        super().__init__(timeout=None)

    @ui.button(label="Enter", style=ButtonStyle.green, emoji="🎉", custom_id=ENTER_CUSTOM_ID)
    async def enter(self, interaction: Interaction, button: ui.Button) -> None:
        cog = interaction.client.get_cog("Engagement")
        if cog is None:
            return await interaction.response.send_message(
                "Giveaways are not available right now.", ephemeral=True
            )
        await cog.handle_enter(interaction)


class GiveawaySetupModal(ui.Modal, title="Set up your giveaway"):
    """Modal completing the channel chosen in :class:`GiveawaySetupView`."""

    duration = ui.TextInput(
        label="Duration",
        placeholder="1d 5h — between 10 seconds and 90 days",
        max_length=32,
        required=True,
    )
    winners = ui.TextInput(
        label="Winners",
        placeholder="1",
        default="1",
        max_length=3,
        required=True,
    )
    prize = ui.TextInput(
        label="Prize description",
        placeholder="Nitro Classic for a month",
        max_length=100,
        required=True,
    )

    def __init__(self, ctx: "Context", channel: discord.abc.GuildChannel):
        super().__init__()
        self.ctx = ctx
        self.channel = channel

    async def on_submit(self, interaction: Interaction) -> None:
        member = interaction.user
        if not isinstance(member, discord.Member):
            return await interaction.response.send_message(
                "This setup only works inside a server.", ephemeral=True
            )
        if not (member.id in interaction.client.owner_ids or member.guild_permissions.manage_channels):
            return await interaction.response.send_message(
                "You're **missing** permission: `Manage Channels`", ephemeral=True
            )

        # Everything after this point replies through the followup.
        await interaction.response.defer(ephemeral=True, thinking=True)
        reporter = InteractionReporter(interaction)

        cog = interaction.client.get_cog("Engagement")
        if cog is None:
            return await reporter.warn("Giveaways are not available right now.")

        await cog.create_giveaway(
            reporter,
            guild=interaction.guild,
            channel=self.channel,
            host=member,
            duration_text=str(self.duration.value),
            winners=int(self.winners.value) if str(self.winners.value).isdigit() else 0,
            prize=str(self.prize.value),
        )


class GiveawaySetupView(discord.ui.View):
    """Guided setup shown when ``giveaways`` is invoked without a subcommand."""

    def __init__(self, ctx: "Context"):
        super().__init__(timeout=180)
        self.ctx = ctx
        self.channel: Optional[discord.abc.GuildChannel] = None
        self.message: Optional[discord.Message] = None

        select = ui.ChannelSelect(
            placeholder="Choose the channel for the giveaway…",
            min_values=1,
            max_values=1,
            channel_types=[discord.ChannelType.text],
        )
        select.callback = self.on_pick_channel  # type: ignore[method-assign]
        self.add_item(select)

    async def interaction_check(self, interaction: Interaction) -> bool:
        if interaction.user.id != self.ctx.author.id:
            await interaction.response.send_message(
                "You're not the **author** of this embed!", ephemeral=True
            )
            return False
        return True

    async def on_pick_channel(self, interaction: Interaction):
        select = self.children[0]
        picked = select.values[0]  # type: ignore[union-attr]
        # ChannelSelect values are partial; resolve through the guild cache.
        self.channel = interaction.guild.get_channel(picked.id) if interaction.guild else None
        if self.channel is None:
            return await interaction.response.send_message(
                "I can't see that channel, pick another one.", ephemeral=True
            )
        await interaction.response.send_modal(GiveawaySetupModal(self.ctx, self.channel))

    async def on_timeout(self) -> None:
        for child in self.children:
            child.disabled = True
        if self.message:
            with suppress(discord.HTTPException):
                await self.message.edit(embed=self.message.embeds[0], view=None)


class Confirm(discord.ui.View):
    """Invoker-only Yes/No confirmation (30s timeout by default)."""

    def __init__(self, ctx: "Context", *, timeout: float = 30):
        super().__init__(timeout=timeout)
        self.ctx = ctx
        self.value: Optional[bool] = None
        self.message: Optional[discord.Message] = None

    async def interaction_check(self, interaction: Interaction) -> bool:
        if interaction.user.id != self.ctx.author.id:
            await interaction.response.send_message(
                "You're not the **author** of this embed!", ephemeral=True
            )
            return False
        return True

    @ui.button(label="Confirm", style=ButtonStyle.green)
    async def confirm(self, interaction: Interaction, button: ui.Button):
        self.value = True
        await interaction.response.edit_message(view=None)
        self.stop()

    @ui.button(label="Cancel", style=ButtonStyle.grey)
    async def cancel(self, interaction: Interaction, button: ui.Button):
        self.value = False
        await interaction.response.edit_message(view=None)
        self.stop()

    async def on_timeout(self) -> None:
        for child in self.children:
            child.disabled = True
        if self.message:
            with suppress(discord.HTTPException):
                await self.message.edit(embed=self.message.embeds[0], view=self)
