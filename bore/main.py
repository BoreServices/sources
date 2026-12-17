from base.bore import Bot
from base.config import CLIENT
import asyncio
import math
import time
from flask import Flask, jsonify
import threading
from flask_socketio import SocketIO

_CATEGORY_MAP = {
    "antinuke": "Security",
    "antiraid": "Security",
    "moderation": "Moderation",
    "snipe": "Server",
    "server": "Server",
    "reaction": "Automation",
    "highlight": "Automation",
    "engagement": "Engagement",
    "integration": "Integrations",
    "last.fm": "LastFM",
    "music": "Music",
    "voicemaster": "Voicemaster",
}

app = Flask(__name__)
socketio = SocketIO(app)
bot = Bot()

@app.route("/", methods=["GET"])
def home():
    return "yo nigga i will murk u if u found this endpoint without permission."

@app.route("/stats", methods=["GET"])
def stats():
    members = sum(guild.member_count for guild in bot.guilds)
    servers = len(bot.guilds)
    return jsonify({"members": members, "servers": servers})


@socketio.on("connect")
def handle_connect():
    socketio.emit("status_update", get_shard_status())


@socketio.on("disconnect")
def handle_disconnect():
    pass


def get_shard_status():
    shards = []
    for shard_id, shard in bot.shards.items():
        latency = shard.latency * 1000
        shards.append(
            {
                "shard_id": shard_id,
                "is_ready": not shard.is_ws_ratelimited(),
                "server_count": sum(
                    1 for guild in bot.guilds if guild.shard_id == shard_id
                ),
                "cached_user_count": sum(
                    len(guild.members)
                    for guild in bot.guilds
                    if guild.shard_id == shard_id
                ),
                "uptime": round(time.time() - bot._uptime, 2),
                "latency": round(latency, 2) if math.isfinite(latency) else None,
            }
        )
    return {"shards": shards}


@app.route("/status", methods=["GET"])
def status():
    return jsonify(get_shard_status())


# --- /servers: public-safe list for the website marquee ---------------------
# Only guilds with at least this many members are listed.
SERVER_LIST_MIN_MEMBERS = 100
# Optional opt-in allowlist of guild IDs. If non-empty, ONLY these guilds are
# listed (the minimum above still applies). Leave empty to list all guilds
# that meet the minimum.
SERVER_LIST_ALLOWLIST: set[int] = set()
SERVER_LIST_LIMIT = 30


@app.route("/servers", methods=["GET"])
def servers_route():
    guilds = [
        g
        for g in bot.guilds
        if (g.member_count or 0) >= SERVER_LIST_MIN_MEMBERS
        and (not SERVER_LIST_ALLOWLIST or g.id in SERVER_LIST_ALLOWLIST)
    ]
    guilds.sort(key=lambda g: g.member_count or 0, reverse=True)

    return jsonify(
        [
            {
                "name": g.name,
                "icon": g.icon.url if g.icon else None,
                "members": g.member_count or 0,
            }
            for g in guilds[:SERVER_LIST_LIMIT]
        ]
    )


@app.route("/shards", methods=["GET"])
def shards_route():
    shard_data = {}

    if bot.is_ready() and bot.shard_count is not None:
        for shard_id in range(bot.shard_count):
            shard_guilds = [
                str(guild.id) for guild in bot.guilds if guild.shard_id == shard_id
            ]
            shard_data[str(shard_id)] = shard_guilds

    return jsonify(shard_data)


def resolve_category(command):
    """Commands attached to a group at runtime have no cog, so walk up to the
    nearest ancestor that does."""
    while command is not None:
        if command.cog_name:
            return command.cog_name

        command = command.parent

    return "Uncategorized"


def build_command_data(command):
    """Build the metadata payload for a command at any nesting depth."""
    parent = command.full_parent_name
    prefix = f"{parent} " if parent else ""

    def _txt(value):
        # discord's MISSING sentinel and other non-JSON values -> "None"
        if value is None or type(value).__name__ == "_MissingSentinel":
            return "None"
        return value if isinstance(value, str) else str(value)

    return {
        "name": _txt(command.qualified_name),
        "description": _txt(command.description) if command.description else "None",
        "category": resolve_category(command),
        "args": _txt(command.parameters),
        "syntax": _txt(command.syntax),
        "permissions": command.permissions if command.permissions else "None",
        "aliases": [f"{prefix}{alias}" for alias in command.aliases],
        "cooldown": _txt(command.cooldown_text) if command.cooldown_text else "None",
        "example": _txt(getattr(command, "example", "") or ""),
        "flags": [getattr(f, "name", str(f)) for f in command.flags],
    }


@app.route("/commands", methods=["GET"])
def commands_route():
    commands_data = {category: [] for category in _CATEGORY_MAP.values()}
    commands_data["Fun & Misc"] = []

    for command in bot.walk_commands():
        cog_name = resolve_category(command)

        if cog_name in ["Jishaku", "Owner"]:
            continue

        category = _CATEGORY_MAP.get(cog_name.lower(), "Fun & Misc")
        commands_data[category].append(build_command_data(command))

    return jsonify(commands_data)


async def run_bot():
    await bot.start(token=CLIENT.TOKEN)


def run_flask():
    app.run(host="127.0.0.1", port=5000)


if __name__ == "__main__":
    bot_thread = threading.Thread(target=lambda: asyncio.run(run_bot()))
    bot_thread.start()

    run_flask()
