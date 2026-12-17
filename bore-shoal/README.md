# bore shoal

A small Discord bot built on [shoal](https://github.com/relateful/shoal), with two commands drawn
in Components V2 to match the files in `designs/`.

## Setup

Needs Python 3.12 or newer and [uv](https://docs.astral.sh/uv/).

```bash
uv sync
cp .env.example .env    # then put your bot token in it
uv run main.py
```

Set `DISCORD_GUILD_ID` to a test server's ID while you work: the commands appear there at once
instead of waiting on Discord's global update.

## Commands

| Command | Shows |
| --- | --- |
| `/ping` | the gateway and REST round trips, and Ping again to measure once more |
| `/botinfo` | servers, users, this process's RAM and CPU |

## Layout

```
main.py                 the client and the startup sync
bore/environment.py     settings read from the environment
bore/designs.py         the message layouts, one per file in designs/
bore/commands/          one module per command, listed in commands/__init__.py
```

To add a command, write `bore/commands/<name>.py` with a `setup(client, tree)` function and add its
name to `MODULES`. To change a layout, edit `bore/designs.py` and keep `designs/` as the reference.

## Notes

- Layouts are `ui.LayoutView` containers, so a message is built from the container down. Discord
  refuses `content` and `embeds` beside them, and shoal raises before sending.
- The random ping messages come from `designs/ping_messages`: `bore`, `shoal`, `discord gateway`,
  `more..`.
- `/ping` measures REST by timing one real `fetch_user` call, so the number reflects Discord and
  not just this process.
