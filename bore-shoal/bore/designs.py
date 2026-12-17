"""Message layouts, drawn to match the files in `designs/`."""

from __future__ import annotations

import psutil

from shoal import ButtonStyle, ui
from shoal.models.emoji import PartialEmoji
from shoal.payloads import SeparatorSpacing

SHOAL = "<:shoal:1570374264249651240>"
BORE = "<:bore:1570374561143455775>"
# A button needs the emoji split into a name and an id; the `<:...>` markup only works in text.
BORE_EMOJI = PartialEmoji(id=1570374561143455775, name="bore")
DOCS = "https://github.com/relateful/shoal"

ACCENT_BLURPLE = 0x5865F2
ACCENT_GREEN = 0x57F287
ACCENT_RED = 0xED4245


_process = psutil.Process()
# cpu_percent() reports the change since the previous call, so the first one reads 0.
_process.cpu_percent()


def process_ram() -> str:
    """This process's resident memory, in MB."""
    return f"{_process.memory_info().rss / 1024**2:.0f} MB"


def process_cpu() -> float:
    """This process's CPU use since the previous call, in percent."""
    return _process.cpu_percent()


class BotInfo(ui.LayoutView):
    """The `/botinfo` card."""

    def __init__(self, guilds: int, users: int, ram: str, cpu: float) -> None:
        super().__init__()
        self.add_item(
            ui.Container(
                ui.TextDisplay(f"# {BORE} Bore"),
                ui.TextDisplay(
                    f"**bore shoal** is an experimental bore instance using **shoal** {SHOAL}, "
                    "a fully typed Discord API library for Python, built for bots that grow."
                ),
                ui.TextDisplay(
                    f"**Servers** `{guilds}` with **Users** `{users}`\n**RAM** `{ram}`\n**CPU** `{cpu:.0f}%`"
                ),
                ui.Separator(spacing=SeparatorSpacing.LARGE),
                ui.TextDisplay(f"-# powered by [shoal]({DOCS}) {SHOAL}"),
                accent_colour=ACCENT_BLURPLE,
            )
        )


class PingCard(ui.LayoutView):
    """A `/ping` reply: the same card in every state, only the numbers and the colour change.

    `button` is left for the caller to wire up, since only it can take the next measurement.
    """

    def __init__(
        self, gateway_ms: int, rest_ms: int, message: str, *, restart: bool = False
    ) -> None:
        super().__init__()
        colour = ACCENT_GREEN if gateway_ms < 200 else ACCENT_RED
        self.button = ui.Button(
            label="Ping again",
            emoji=BORE_EMOJI,
            style=ButtonStyle.PRIMARY if restart else ButtonStyle.SECONDARY,
        )
        items: list[ui.Item] = [
            ui.TextDisplay(f"# {BORE} Pong"),
            ui.TextDisplay(f"it took `{rest_ms}ms` to ping {message}"),
            ui.Separator(spacing=SeparatorSpacing.LARGE),
            ui.TextDisplay(f"**Gateway** `{gateway_ms}ms`\n**REST** `{rest_ms}ms`"),
        ]
        if restart:
            items.append(ui.TextDisplay("-# Measured again, hitting Discord once more"))
        items.append(ui.ActionRow(self.button))
        self.add_item(ui.Container(*items, accent_colour=colour))
