import glob
import asyncio
import os
import time
import pathlib

from typing import List, Dict, Optional
from datetime import datetime

from asyncpg import create_pool

from discord import (
    AllowedMentions,
    Message,
    CustomActivity,
    Intents,
    Embed,
    Guild,
    Forbidden,
    Member,
)
from discord.utils import format_dt
from discord.ext.commands import (
    AutoShardedBot,
    when_mentioned_or,
    ExtensionFailed,
    NoEntryPointError,
    CommandError,
    CheckFailure,
    CommandNotFound,
    NotOwner,
    CommandOnCooldown,
    ChannelNotFound,
    CommandRegistrationError,
    RoleNotFound,
    ThreadNotFound,
    UserNotFound,
    MissingPermissions,
    MinimalHelpCommand,
    CooldownMapping,
    BucketType,
    MissingRequiredArgument,
    UserInputError,
    BadArgument,
)

from loguru import logger
from asyncpg import Pool
from base.context import Context, boreHelp
from base.managers.scheduler import Scheduler
#from base.managers.browser import BrowserHandler
from os import environ
from .config import *

environ["JISHAKU_HIDE"] = "True"
environ["JISHAKU_RETAIN"] = "True"
environ["JISHAKU_NO_UNDERSCORE"] = "True"
environ["JISHAKU_SHELL_NO_DM_TRACEBACK"] = "True"


def _coerce_config(v) -> dict:
    """asyncpg returns JSONB as raw JSON text; accept both text and dict."""
    if v is None:
        return {}
    if isinstance(v, str):
        import json as _json

        parsed = _json.loads(v)
        return dict(parsed) if isinstance(parsed, dict) else {}
    return dict(v)


def _intents() -> Intents:
    """Only the intents bore actually listens to.

    Everything not set here stays off, so a new privileged intent has
    to be enabled in the portal only when a cog genuinely needs it.
    """
    return Intents(
        guilds=True,  # guild/role/channel/thread create-delete-update, join/leave
        members=True,  # on_member_join/remove/update, Guild.members cache (counters, lastfm)
        moderation=True,  # on_member_ban/unban, on_audit_log_entry_create
        expressions=True,  # on_guild_emojis_update, on_guild_stickers_update
        invites=True,  # on_invite_create/delete (logs)
        voice_states=True,  # on_voice_state_update (voicemaster, music), required for voice
        guild_messages=True,  # on_message / edit / delete / bulk_delete
        guild_reactions=True,  # raw_reaction_add/remove (reaction roles, starboard, suggestions)
        dm_messages=True,  # on_message in DMs (owner commands via bore.on_message)
        auto_moderation_execution=True,  # on_automod_action (filter)
        message_content=True,  # command prefix parsing, message content reads
    )


class Bot(AutoShardedBot):
    pool: Pool
    boot: datetime

    def __init__(self) -> None:
        super().__init__(
            command_prefix=",",  # type: ignore
            case_insensitive=True,
            intents=_intents(),
            max_messages=200,  # discord.py default 1000; snipe keeps its own deque, rest use fetch_message()
            help_command=boreHelp(),
            allowed_mentions=AllowedMentions(
                everyone=False, roles=False, replied_user=False
            ),
            activity=CustomActivity(name="🔗 bore.breed.rip"),
            owner_ids=[
                1474991745443037194,
                1280856653230505994 # remove if u want
            ],
        )
        #self.browser_handler = BrowserHandler()
        self._uptime = time.time()
        self.prefix_cache: Dict[int, str] = {}
        self.blacklist_cache: set[int] = set()
        self.sticky_cache: Dict[tuple, object] = {}
        self.autoresponder_cache: Dict[tuple, object] = {}
        self.honeypot_cache: Dict[tuple, str] = {}
        self.afk_cache: Dict[int, tuple] = {}
        # Dashboard module configs: guild_config (guild_id, section) -> JSONB
        # dict. The web dashboard writes these and pg_notifies; we reload the
        # one (guild, section) that changes, plus all of them on boot.
        self.dashboard_config_cache: Dict[tuple, dict] = {}
        self.member_cooldown = CooldownMapping.from_cooldown(3, 5, BucketType.user)
        self.channel_cooldown = CooldownMapping.from_cooldown(4, 5, BucketType.channel)

    @property
    def ping(self) -> int:
        return round(self.latency * 1000)

    @property
    def booted(self):
        return format_dt(self.boot, style="R")

    @property
    def uptime(self) -> str:
        return self.humanize_time(self._uptime)

    @property
    def linecount(self) -> int:
        if not hasattr(self, "_linecount"):
            root = pathlib.Path(__file__).resolve().parent.parent
            files = (
                file
                for file in root.glob("**/*.py")
                if ".venv" not in file.parts
                and "__pycache__" not in file.parts
                and "website" not in file.parts
            )
            self._linecount = sum(
                len(file.open("r", encoding="utf-8", errors="ignore").readlines())
                for file in files
                if file.is_file()
            )
        return self._linecount

    async def refresh_cache(self) -> None:
        self.prefix_cache = {
            row["guild_id"]: row["prefix"]
            for row in await self.pool.fetch("SELECT guild_id, prefix FROM prefix")
        }
        self.blacklist_cache = {
            row["user_id"] for row in await self.pool.fetch("SELECT user_id FROM blacklist")
        }
        self.sticky_cache = {
            (row["guild_id"], row["channel_id"]): dict(row)
            for row in await self.pool.fetch("SELECT * FROM sticky_messages")
        }
        self.autoresponder_cache = {
            (row["guild_id"], row["trigger"]): dict(row)
            for row in await self.pool.fetch("SELECT * FROM autoresponders")
        }
        self.honeypot_cache = {
            (row["guild_id"], row["channel_id"]): row["punishment"]
            for row in await self.pool.fetch(
                "SELECT guild_id, channel_id, punishment FROM honeypots"
            )
        }
        self.afk_cache = {
            row["user_id"]: (row["status"], row["time"])
            for row in await self.pool.fetch("SELECT user_id, status, time FROM afk")
        }

    def get_dashboard_config(self, guild_id: int, section: str) -> dict:
        """Dashboard-written module config for (guild, section).

        Cogs opt in one at a time: read this instead of — or in addition to —
        their own bot tables. Returns {} when the dashboard has not configured
        the section yet, so callers must treat it as "no override".
        """
        return self.dashboard_config_cache.get((guild_id, section), {})

    async def refresh_dashboard_cache(self) -> None:
        try:
            rows = await self.pool.fetch(
                "SELECT guild_id, section, config FROM guild_config"
            )
        except Exception as e:
            # Table only exists once the dashboard has run its migrations.
            logger.warning(f"Dashboard config cache: {e}")
            return
        self.dashboard_config_cache = {
            (int(row["guild_id"]), row["section"]): _coerce_config(row["config"])
            for row in rows
        }

    async def reload_dashboard_config(self, guild_id: int, section: str) -> None:
        row = await self.pool.fetchrow(
            "SELECT config FROM guild_config WHERE guild_id = $1 AND section = $2",
            str(guild_id),
            section,
        )
        if row is None:
            self.dashboard_config_cache.pop((guild_id, section), None)
        else:
            self.dashboard_config_cache[(guild_id, section)] = _coerce_config(row["config"])

    async def start_dashboard_listener(self) -> None:
        """Postgres LISTEN/NOTIFY for dashboard writes (bore_config_change).

        The dashboard sends one notify per save; we reload the guild_config
        document AND refresh the in-memory cog caches that enforce it (the
        cogs read their own bot tables — guild_config alone does nothing).
        """
        import json

        # section -> (cog name, coroutine attribute to call with [guild_id])
        COG_REFRESH = {
            "antinuke": ("Antinuke", "_load"),
            "logging": ("Server", "_load_logs_cache"),
            "automod": ("Server", "_load_filter_cache"),
        }

        conn = await self.pool.acquire()

        def on_notify(c, pid, payload: str) -> None:
            try:
                data = json.loads(payload)
                guild_id = int(data["guild_id"])
                section = str(data["table"])
            except (ValueError, KeyError, TypeError):
                return
            loop = asyncio.get_running_loop()
            loop.create_task(self.reload_dashboard_config(guild_id, section))
            target = COG_REFRESH.get(section)
            if target is not None:
                cog_name, method = target
                cog = self.get_cog(cog_name)
                if cog is not None and hasattr(cog, method):
                    loader = getattr(cog, method)
                    if method == "_load":
                        loop.create_task(loader([guild_id]))
                    elif method in ("_load_logs_cache", "_load_filter_cache"):
                        loop.create_task(loader(guild_id))
                    else:
                        loop.create_task(loader())

        await conn.add_listener("bore_config_change", on_notify)
        logger.info("Dashboard config listener started")

    async def get_prefix(self, message: Message) -> tuple:
        if message.guild is None:
            return (",",)

        guild_prefix = self.prefix_cache.get(message.guild.id) or ","

        return (guild_prefix, guild_prefix)

    async def load_modules(self, directory: str = "cogs"):
        """
        Recursively load all modules in the directory selected.

        Args:
            directory (str): This is the directory meant to contain all modules, defaults to 'extensions'.
        """
        for module in glob.glob(f"{directory}/**/*.py", recursive=True):
            # Skip inner cog modules that share their directory's name —
            # the package's __init__.py already provides the setup function.
            if os.path.splitext(os.path.basename(module))[0] == os.path.basename(os.path.dirname(module)):
                continue
            module_path = (
                module.replace("/", ".")
                .replace("\\", ".")
                .replace(".__init__", "")[:-3]
            )
            try:
                await self.load_extension(module_path)
                logger.info(f"Loaded extension: {module_path}")
            except NoEntryPointError:
                # Namespace packages (helper dirs without a setup hook) are not extensions.
                logger.debug(f"Skipped non-extension module: {module}")
            except ExtensionFailed as e:
                logger.warning(
                    f"Extension failed to load: {module} - {e.original}"  # type: ignore
                )
            except Exception as e:
                logger.warning(f"Extension failed to load: {module} - {e}")

    async def _load_database(self) -> Pool:
        try:
            pool = await create_pool(
                dsn=CLIENT.DB,
                max_size=10,
                min_size=2,
            )
            logger.info("Database connection established")

            with open(
                os.path.join(os.path.dirname(os.path.abspath(__file__)), "schema", "schema.sql"),
                "r",
            ) as file:
                schema = file.read()
                if schema.strip():
                    await pool.execute(schema)  # type: ignore
                    logger.info("Database schema loaded")
                else:
                    logger.warning("Database schema file is empty")
                file.close()

            return pool  # type: ignore
        except Exception as e:
            logger.error(f"Error loading database: {e}")
            raise e

    def verify_alias_collisions(self) -> None:
        """
        Fail loudly when two commands in the same scope claim the same
        name or alias. Names and aliases share one namespace per scope,
        and the bot is case insensitive.
        """
        scopes: Dict[str, Dict[str, List[str]]] = {}

        def register(scope: str, key: str, source: str) -> None:
            scopes.setdefault(scope, {}).setdefault(key.lower(), []).append(source)

        for command in self.walk_commands():
            scope = command.parent.qualified_name if command.parent else "top-level"
            register(scope, command.name, f"`{command.qualified_name}` (name)")
            for alias in command.aliases:
                register(
                    scope, alias, f"`{command.qualified_name}` (alias `{alias}`)"
                )

        collisions = [
            f"`{key}` in `{scope}` is claimed by {', '.join(sources)}"
            for scope, keys in scopes.items()
            for key, sources in keys.items()
            if len(sources) > 1
        ]

        if collisions:
            raise CommandRegistrationError(
                "Duplicate command names/aliases detected:\n"
                + "\n".join(f"  - {collision}" for collision in collisions)
            )

    async def setup_hook(self):
        self.pool = await self._load_database()  # type: ignore
        self.scheduler = Scheduler(self)
        await self.scheduler._ensure_schema()
        self.scheduler.start()
        await self.load_modules()
        self.verify_alias_collisions()
        self.boot = datetime.now()
        await self.load_extension("jishaku")
        await self.refresh_cache()
        await self.refresh_dashboard_cache()
        asyncio.create_task(self.start_dashboard_listener())
        # await self.browser_handler.init()
        # self.browser = self.browser_handler

        return await super().setup_hook()

    def format_size(self, bytes):
        """
        Convert bytes to a human-readable format.
        """
        if bytes >= 1024**3:
            return f"{bytes / (1024**3):.2f}GB"
        elif bytes >= 1024**2:
            return f"{bytes / (1024**2):.2f}MB"
        elif bytes >= 1024:
            return f"{bytes / 1024:.2f}KB"
        else:
            return f"{bytes} Bytes"

    def humanize_number(self, number: int) -> str:
        suffixes = ["", "k", "m", "b", "t"]
        magnitude = min(len(suffixes) - 1, (len(str(abs(number))) - 1) // 3)
        formatted_number = (
            "{:.1f}".format(number / 10 ** (3 * magnitude)).rstrip("0").rstrip(".")
        )
        return "{}{}".format(formatted_number, suffixes[magnitude])

    async def get_context(self, message: Message, *, cls=Context):  # type: ignore
        return await super().get_context(message, cls=cls)

    def humanize_time(self, start_time: float) -> str:
        uptime_seconds = abs(time.time() - start_time)
        intervals = (
            ("year", 31556952),
            ("month", 2629746),
            ("day", 86400),
            ("hour", 3600),
            ("minute", 60),
            ("second", 1),
        )

        result = []
        for name, count in intervals:
            value = uptime_seconds // count
            if value:
                uptime_seconds -= value * count
                result.append(f"{int(value)} {name}{'s' if value > 1 else ''}")

        return ", ".join(result)

    async def on_command_error(self, ctx: Context, exception: CommandError) -> None:
        exception = getattr(exception, "original", exception)  # type: ignore
        if type(exception) in (NotOwner, CheckFailure):
            return

        elif isinstance(exception, CommandOnCooldown):
            return await ctx.cooldown(
                f"Please wait **{exception.retry_after:.2f} seconds** before using this command again."
            )  # type: ignore

        elif isinstance(exception, CheckFailure):
            if isinstance(exception, MissingPermissions):
                return await ctx.warn(
                    f"You're **missing** permission: `{', '.join(p for p in exception.missing_permissions)}`"  # type: ignore
                )

        elif isinstance(exception, CommandNotFound):
            if ctx.guild is None:
                return

            alias = ctx.message.content[len(ctx.clean_prefix) :].split(" ")[0]
            check = await self.pool.fetchval(
                "SELECT command FROM aliases WHERE guild_id = $1 AND LOWER(alias) = $2",
                ctx.guild.id,
                alias.lower(),
            )
            if check and check.lower() != alias.lower():
                ctx.message.content = (
                    f"{ctx.clean_prefix}{check}"
                    f"{ctx.message.content[len(ctx.clean_prefix) + len(alias):]}"
                )
                return await self.process_commands(ctx.message)

        elif isinstance(exception, MissingRequiredArgument):
            return await ctx.send_help(ctx.command)

        elif isinstance(exception, BadArgument):
            return await ctx.warn(exception.args[0])

        elif isinstance(exception, UserInputError):
            return await ctx.send_help(ctx.command)

        # CommandError text is written for users. Anything else is an internal
        # failure and its message can leak table names, paths or query output.
        if isinstance(exception, CommandError):
            return await ctx.warn(f"{exception}")

        logger.opt(exception=exception).error(
            f"Unhandled error while running {ctx.command}."
        )
        return await ctx.warn("Something went wrong while running that command.")

    async def log_lost_boost(self, member: Member):
        try:
            query = """
            INSERT INTO lost_boosters (guild_id, user_id, username, discriminator, lost_at)
            VALUES ($1, $2, $3, $4, $5)
            ON CONFLICT (user_id) DO UPDATE
            SET guild_id = EXCLUDED.guild_id, username = EXCLUDED.username, discriminator = EXCLUDED.discriminator, lost_at = EXCLUDED.lost_at;
            """
            await self.pool.execute(
                query,
                member.guild.id,
                member.id,
                member.name,
                member.discriminator,
                datetime.utcnow(),
            )  # type: ignore
            logger.info(f"Logged lost boost for {member.name}#{member.discriminator}")
        except Exception as e:
            logger.error(f"Error logging lost boost: {e}")

    async def on_message(self, message: Message) -> None:
        if message.author.bot:
            return

        prefix = await self.get_prefix(message)
        if not message.content.startswith(tuple(prefix)):
            return

        if message.author.id in self.blacklist_cache:
            return

        await self.process_commands(message)

    async def on_command(self, ctx) -> None:
        try:
            await self.pool.execute(
                "INSERT INTO command_usage (command, count) VALUES ($1, 1) "
                "ON CONFLICT (command) DO UPDATE SET count = command_usage.count + 1",
                ctx.command.qualified_name,
            )
        except Exception:
            logger.exception("command_usage increment failed")

        logger.info(
            f"{ctx.author} ({ctx.author.id}) executed {ctx.command} in {ctx.guild} ({ctx.guild.id})."
        )

    async def on_guild_remove(self, guild: Guild) -> None:
        gid = guild.id
        self.prefix_cache.pop(gid, None)
        for cache in (self.sticky_cache, self.autoresponder_cache, self.honeypot_cache, self.dashboard_config_cache):
            for key in [k for k in cache if k[0] == gid]:
                del cache[key]

    async def on_shard_ready(self, ctx) -> None:
        logger.debug(f"Shard {self.shard_id} has spawned.")

    def member_ratelimit(self, message: Message) -> Optional[int]:
        bucket = self.member_cooldown.get_bucket(message)
        return bucket.update_rate_limit()  # type: ignore

    def channel_ratelimit(self, message: Message) -> Optional[int]:
        bucket = self.channel_cooldown.get_bucket(message)
        return bucket.update_rate_limit()  # type: ignore

    async def process_commands(
        self: "Bot",
        message: Message,
    ):
        if message.content.startswith(tuple(await self.get_prefix(message))):
            mcd = self.member_ratelimit(message)
            ccd = self.channel_ratelimit(message)

            if mcd or ccd:
                return

            return await super().process_commands(message)
