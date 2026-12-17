"""The bot's commands, one module each, loaded at startup."""

import importlib

from shoal import app_commands
from shoal.client import Client

# Explicit so a module that fails to import stops the boot instead of dropping a command silently.
MODULES = ("ping", "botinfo")


def load(client: Client, tree: app_commands.CommandTree) -> None:
    """Import every module in `MODULES` and let it register its commands."""
    for name in MODULES:
        importlib.import_module(f"{__name__}.{name}").setup(client, tree)
