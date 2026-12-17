"""Run Bore."""

import logging

import shoal
from shoal import app_commands
from shoal.client import Client
from shoal.rest.errors import HTTPError

from bore import commands, environment
from bore.designs import BORE

log = logging.getLogger("bore")


class Bore(Client):
    """The bot: a client that registers the commands in `bore.commands` on startup."""

    def __init__(self) -> None:
        super().__init__(
            intents=shoal.Intents.default(),
            activity=shoal.Game(f"/botinfo {BORE}"),
        )
        self.tree = app_commands.CommandTree(self)

    async def setup_hook(self) -> None:
        commands.load(self, self.tree)
        if environment.GUILD_ID is None:
            await self.tree.sync()
            return
        self.tree.copy_global_to(guild=environment.GUILD_ID)
        try:
            await self.tree.sync(guild=environment.GUILD_ID)
        except HTTPError as error:
            # A wrong or unreachable guild must not keep the bot offline; say why and sync globally.
            log.warning(
                "could not sync commands to guild %s (%s). Invite the bot there with the "
                "applications.commands scope, or leave DISCORD_GUILD_ID blank. Syncing globally.",
                environment.GUILD_ID,
                error,
            )
            await self.tree.sync()


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    Bore().run(environment.TOKEN)


if __name__ == "__main__":
    main()
