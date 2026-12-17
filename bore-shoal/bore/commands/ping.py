"""/ping: the gateway and REST round trips, with the message picked at random."""

import random
import time

import shoal
from shoal import app_commands
from shoal.client import Client

from bore.designs import PingCard

# From `designs/ping_messages`: what the ping travelled to, picked at random.
PING_MESSAGES = ("bore", "shoal", "discord gateway", "more..")


class Pinger:
    """Measures latency and draws the card, so the command and the button share one path."""

    def __init__(self, client: Client) -> None:
        self.client: Client = client

    async def rest_latency(self) -> int:
        """One real round trip to Discord, in whole milliseconds."""
        if self.client.user is None:
            raise RuntimeError("the client is not logged in yet")
        started = time.perf_counter()
        await self.client.fetch_user(self.client.user.id)
        return round((time.perf_counter() - started) * 1000)

    async def card(self, *, restart: bool) -> shoal.ui.LayoutView:
        """A card with fresh numbers."""
        rest = await self.rest_latency()
        gateway = round((self.client.latency or 0.0) * 1000)
        view = PingCard(gateway, rest, random.choice(PING_MESSAGES), restart=restart)

        async def ping_again(interaction: shoal.Interaction) -> None:
            await interaction.response.edit_message(view=await self.card(restart=True))

        view.button.callback = ping_again
        return view


def setup(client: Client, tree: app_commands.CommandTree) -> None:
    """Register `/ping` on `tree`."""
    pinger = Pinger(client)

    @tree.command(description="Show the bot's latency")
    async def ping(interaction: shoal.Interaction) -> None:
        # Defer first: the round trip below is what can take longer than Discord's 3 second
        # window, and a measured ping is worthless if the answer never arrives.
        await interaction.response.defer()
        await interaction.edit_original_response(view=await pinger.card(restart=False))
