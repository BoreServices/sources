"""/botinfo: the bot's reach and resource use, as the card in `designs/botinfo`."""

import shoal
from shoal import app_commands
from shoal.client import Client

from bore.designs import BotInfo, process_cpu, process_ram


def setup(client: Client, tree: app_commands.CommandTree) -> None:
    """Register `/botinfo` on `tree`."""

    @tree.command(description="Show information about the bot")
    async def botinfo(interaction: shoal.Interaction) -> None:
        users = sum(guild.member_count or 0 for guild in client.guilds)
        await interaction.response.send_message(
            view=BotInfo(len(client.guilds), users, process_ram(), process_cpu())
        )
