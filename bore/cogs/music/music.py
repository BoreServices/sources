
from __future__ import annotations

import asyncio
import math
import random
from asyncio import Queue
from datetime import timedelta
from typing import Literal
from urllib.parse import urlparse

import discord
import lava_lyra
from discord.ext.commands import CommandError, command, group
from loguru import logger

from base import config as app_config
from base.config import COLORS
from base.context import Context
from base.managers.predicates import has_permissions
from base.managers.types import CogMeta


# Supports CONFIG.LAVALINK in base/config.py.
# The fallback keeps imports working if CONFIG has not been defined yet.
CONFIG = getattr(app_config, "CONFIG", app_config)


LoopMode = Literal["track", "queue", False]

IDLE_TIMEOUT = 180
EMPTY_CHANNEL_GRACE = 30


_SCHEMA = """
CREATE TABLE IF NOT EXISTS music_settings (
    guild_id BIGINT PRIMARY KEY,
    volume INT NOT NULL DEFAULT 100,
    loop_mode TEXT NOT NULL DEFAULT 'off',
    autoplay BOOL NOT NULL DEFAULT FALSE,
    twentyfourseven BOOL NOT NULL DEFAULT FALSE
);
"""


def duration(milliseconds: int | float | None) -> str:
    if milliseconds is None:
        return "LIVE"

    seconds = max(0, int(milliseconds / 1000))
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)

    if hours:
        return f"{hours}:{minutes:02}:{seconds:02}"

    return f"{minutes}:{seconds:02}"


def parse_position(value: str) -> int:
    """Parse 90, 90s, 2m, 1:30, or 1:02:30 into milliseconds."""
    value = value.strip().lower().replace(" ", "")

    try:
        if value.endswith("ms"):
            return max(0, int(float(value[:-2])))

        if value.endswith("s"):
            return max(0, int(float(value[:-1]) * 1000))

        if value.endswith("m"):
            return max(0, int(float(value[:-1]) * 60_000))

        parts = value.split(":")
        seconds = 0.0

        for part in parts:
            seconds = seconds * 60 + float(part)

        return max(0, int(seconds * 1000))

    except (TypeError, ValueError):
        raise ValueError(
            "Use a valid position, such as `90s`, `1:30`, or `2m`."
        )


class BorebotPlayer(lava_lyra.Player):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        self.queue: Queue[lava_lyra.Track] = Queue()
        self.track: lava_lyra.Track | None = None
        self.loop: LoopMode = False
        self.waiting = False
        self.invoke_id: int | None = None
        self._next_lock = asyncio.Lock()

        self.autoplay: bool = False
        self.play_history: list[lava_lyra.Track] = []
        self.voteskip_users: set[int] = set()
        self.voteskip_message_id: int | None = None
        self.settings_loaded: bool = False
        self.twentyfourseven: bool = False
        self._idle_task: asyncio.Task | None = None
        self._idle_deadline: float | None = None
        self._leave_callback: asyncio.TimerHandle | None = None

    def qsize(self) -> int:
        return len(self.queue._queue)

    def peek(self) -> list[lava_lyra.Track]:
        return list(self.queue._queue)

    async def clear_queue(self) -> int:
        count = len(self.queue._queue)
        self.queue._queue.clear()

        return count

    async def remove_at(self, index: int) -> lava_lyra.Track:
        track = self.queue._queue[index - 1]
        del self.queue._queue[index - 1]

        return track

    async def move_at(self, index: int, new_index: int) -> lava_lyra.Track:
        track = self.queue._queue[index - 1]
        del self.queue._queue[index - 1]
        self.queue._queue.insert(new_index - 1, track)

        return track

    async def shuffle_queue(self) -> None:
        order = list(self.queue._queue)
        random.shuffle(order)
        self.queue._queue.clear()
        self.queue._queue.extend(order)

    def _humans(self) -> list[discord.Member]:
        if not self.channel:
            return []

        return [member for member in self.channel.members if not member.bot]

    def _cancel_idle(self) -> None:
        if self._idle_task and not self._idle_task.done():
            self._idle_task.cancel()

        self._idle_task = None
        self._idle_deadline = None

    def cancel_timers(self) -> None:
        self._cancel_idle()

        if self._leave_callback:
            self._leave_callback.cancel()
            self._leave_callback = None

    def _start_idle(self) -> None:
        if self._idle_task and not self._idle_task.done():
            return

        if self.twentyfourseven:
            return

        loop = asyncio.get_running_loop()
        self._idle_task = loop.create_task(asyncio.sleep(IDLE_TIMEOUT))
        self._idle_deadline = loop.time() + IDLE_TIMEOUT

    async def insert(
        self,
        track: lava_lyra.Track,
        *,
        bump: bool = False,
    ) -> None:
        if bump:
            self.queue._queue.appendleft(track)
        else:
            await self.queue.put(track)

        self._cancel_idle()

    async def _await_next_track(self) -> lava_lyra.Track | None:
        if self.qsize():
            self._cancel_idle()
            return await self.queue.get()

        while not self.is_dead:
            getter = asyncio.ensure_future(self.queue.get())
            self._start_idle()

            try:
                if self._idle_task is None:
                    return await getter

                done, _ = await asyncio.wait(
                    {getter, self._idle_task},
                    return_when=asyncio.FIRST_COMPLETED,
                )

                if getter in done:
                    self._cancel_idle()
                    return getter.result()

                if self.is_dead:
                    return None
            finally:
                if not getter.done():
                    getter.cancel()

            if self.qsize():
                self._cancel_idle()
                return await self.queue.get()

            # The idle deadline passed with no track pulled.
            if self.twentyfourseven or self._humans():
                self._idle_task = None
                continue

            await self._leave_idle_channel()
            return None

        return None

    async def _leave_idle_channel(self) -> None:
        channel = (
            self.bot.get_channel(self.invoke_id)
            if self.invoke_id
            else None
        )

        try:
            if channel and self.channel:
                await channel.send(
                    embed=discord.Embed(
                        description=(
                            f"Leaving {self.channel.mention} "
                            f"after {IDLE_TIMEOUT // 60} minutes of inactivity."
                        ),
                        color=COLORS.neutral,
                    )
                )
        except discord.HTTPException:
            # The notify channel is gone or we lost Send Messages. Leaving the
            # voice channel still has to happen.
            logger.warning(f"Music: could not announce idle leave in {self.guild.id}.")
        finally:
            await self.destroy()

    async def next(self) -> None:
        async with self._next_lock:
            if self.waiting or self.is_dead:
                return

            self.waiting = True

            try:
                # Repeat the current track when track-loop is enabled.
                if self.loop == "track" and self.track is not None:
                    next_track = self.track
                else:
                    # Queue-loop returns the finished track to the end.
                    if self.loop == "queue" and self.track is not None:
                        await self.queue.put(self.track)

                    next_track = await self._await_next_track()

                    if next_track is None:
                        return

                self.track = next_track

                if len(self.play_history) >= 20:
                    self.play_history.pop(0)

                self.play_history.append(next_track)

                await self.play(track=next_track)

                channel = (
                    self.bot.get_channel(self.invoke_id)
                    if self.invoke_id
                    else None
                )

                voice_channel = self.channel

                if channel and voice_channel and self.loop != "track":
                    requester = getattr(next_track, "requester", None)
                    requester_text = (
                        requester.mention if requester else "Unknown requester"
                    )

                    await channel.send(
                        embed=discord.Embed(
                            description=(
                                f"Now playing [**{next_track.title}**]"
                                f"({next_track.uri}) in {voice_channel.mention} "
                                f"[{requester_text}]"
                            ),
                            color=COLORS.neutral,
                        )
                    )

            finally:
                self.waiting = False

    async def skip(self):
        # Cleared before the stop event so track-loop can't replay this track.
        self.track = None

        if self.is_paused:
            await self.set_pause(False)

        await self.stop()

        self._cancel_idle()

    async def destroy(self) -> None:
        self.cancel_timers()
        self.voteskip_users.clear()
        self.voteskip_message_id = None

        await super().destroy()


class Music(CogMeta):
    def __init__(self, bot):
        super().__init__(bot)
        self._node_started = False

    async def cog_load(self) -> None:
        """Connect the music client using CONFIG.LAVALINK."""
        await self.bot.pool.execute(_SCHEMA)

        if getattr(self.bot, "node", None):
            return

        connection = self.resolve_config()

        if connection is None:
            return

        self._node_started = True
        self.bot.loop.create_task(self._connect(*connection))
        self.bot.loop.create_task(self._announce_247_guilds())

    async def _announce_247_guilds(self) -> None:
        # 24/7 guilds are only announced at load; auto-rejoin is out of scope
        # for this phase, so the bot waits for the next play command instead.
        rows = await self.bot.pool.fetch(
            "SELECT guild_id FROM music_settings WHERE twentyfourseven = TRUE"
        )

        for row in rows:
            logger.info(f"24/7 guild {row['guild_id']} will rejoin on next play command")

    @staticmethod
    def resolve_config() -> tuple[str, int, str, bool] | None:
        """Return (host, port, password, secure) or None if not configured."""
        lavalink = getattr(CONFIG, "LAVALINK", None)

        # Don't stop Borebot from loading other cogs if music isn't configured.
        if lavalink is None:
            return None

        def setting(*names, default=None):
            for name in names:
                if isinstance(lavalink, dict):
                    value = lavalink.get(name)
                    if value is None:
                        value = lavalink.get(name.lower())
                else:
                    value = getattr(lavalink, name, None)
                    if value is None:
                        value = getattr(lavalink, name.lower(), None)

                if value is not None:
                    return value

            return default

        uri = setting("URI")
        password = setting("PASSWORD", "AUTHORIZATION")
        host = setting("HOST", "ADDRESS")
        port = setting("PORT")
        secure = setting("SECURE", default=False)

        if not password:
            return None

        if host is None and uri is None:
            return None

        if host is None:
            uri = uri.strip()

            if not uri.startswith(("http://", "https://")):
                uri = f"https://{uri.lstrip('/')}"

            parsed = urlparse(uri)
            host = parsed.hostname

            if host is None:
                return None

            secure = parsed.scheme == "https" if secure is False else secure
            port = parsed.port or (443 if secure else 80)

        if not host:
            return None

        port = int(port or (443 if secure else 80))

        return host, port, password, bool(secure)

    async def reconnect(self) -> tuple[str, int] | None:
        """Disconnect the current node and connect a fresh one."""
        await self.disconnect_node()

        connection = self.resolve_config()

        if connection is None:
            return None

        self._node_started = True
        await self._connect(*connection)

        if not getattr(self.bot, "node", None):
            return None

        host, port, _, _ = connection

        return host, port

    async def disconnect_node(self) -> None:
        """Tear down the Lavalink node and every player on it."""
        node = getattr(self.bot, "node", None)

        if node is None:
            return

        # node.disconnect() destroys its players and drops it from NodePool.
        try:
            await node.disconnect()
        except Exception as error:
            logger.warning(f"Failed to disconnect Lavalink node: {error}")
            lava_lyra.NodePool._nodes.pop(node.identifier, None)

        if getattr(self.bot, "node", None) is node:
            self.bot.node = None

        self._node_started = False

    async def _connect(
        self,
        host: str,
        port: int,
        password: str,
        secure: bool,
    ) -> None:
        # Node.connect() awaits wait_until_ready(), so this must not run while
        # the bot is still loading extensions.
        try:
            self.bot.node = await lava_lyra.NodePool.create_node(
                bot=self.bot,
                identifier="borebot",
                host=host,
                port=port,
                password=password,
                secure=secure,
                connect_timeout=10.0,
            )
            logger.info("Music cog connected to Lavalink")
        except asyncio.CancelledError:
            raise
        except Exception as error:
            self._node_started = False
            logger.warning(f"Music cog could not reach Lavalink: {error}")

    @staticmethod
    def get_lavalink_config():
        return getattr(CONFIG, "LAVALINK", None)

    @staticmethod
    def format_track(track: lava_lyra.Track) -> str:
        return f"[**{track.title}**]({track.uri})"

    @staticmethod
    def requester(track: lava_lyra.Track) -> str:
        requester = getattr(track, "requester", None)
        return requester.mention if requester else "Unknown requester"

    @staticmethod
    def get_queue(player: BorebotPlayer) -> list[lava_lyra.Track]:
        return player.peek()

    @discord.ext.commands.Cog.listener()
    async def on_lyra_track_end(
        self,
        player: lava_lyra.Player,
        track: lava_lyra.Track,
        reason: str,
    ) -> None:
        if not isinstance(player, BorebotPlayer) or player.is_dead:
            return

        player.voteskip_users.clear()
        player.voteskip_message_id = None

        # A replaced track should not advance the queue.
        if reason == "REPLACED":
            return

        if (
            player.autoplay
            and player.loop != "track"
            and player.qsize() == 0
            and not player.is_playing
        ):
            if player.play_history:
                await self._seed_autoplay(player)
            else:
                player.autoplay = False
                channel = (
                    self.bot.get_channel(player.invoke_id)
                    if player.invoke_id
                    else None
                )

                if channel:
                    await channel.send(
                        embed=discord.Embed(
                            description=(
                                "**Autoplay** needs a **play history**, "
                                "so it was turned **off**."
                            ),
                            color=COLORS.neutral,
                        )
                    )

        await player.next()

    async def _seed_autoplay(self, player: BorebotPlayer) -> None:
        seed = random.choice(player.play_history[:-1] or player.play_history)

        channel = (
            self.bot.get_channel(player.invoke_id)
            if player.invoke_id
            else None
        )

        try:
            results = await player.get_tracks(
                query=f"{seed.title} {seed.author}",
                ctx=channel,
                search_type=lava_lyra.SearchType.ytmsearch,
            )
        except Exception:
            logger.exception("Autoplay search failed")
            return

        if isinstance(results, lava_lyra.Playlist):
            tracks = list(results.tracks)
        else:
            tracks = list(results or [])

        if not tracks:
            return

        track = tracks[0]
        track.requester = player.bot.user

        await player.insert(track)

    @discord.ext.commands.Cog.listener()
    async def on_voice_state_update(
        self,
        member: discord.Member,
        before: discord.VoiceState,
        after: discord.VoiceState,
    ) -> None:
        if not self.bot.user or member.guild is None:
            return

        player = member.guild.voice_client

        if not isinstance(player, BorebotPlayer) or player.is_dead:
            return

        if member.id == self.bot.user.id:
            if after.channel is None:
                await player.destroy()

            return

        if member.bot or after.channel is not None:
            return

        if not player.channel or player.twentyfourseven:
            return

        if player._humans():
            return

        self._schedule_empty_channel_leave(player)

    def _schedule_empty_channel_leave(self, player: BorebotPlayer) -> None:
        if player._leave_callback:
            return

        player._leave_callback = asyncio.get_running_loop().call_later(
            EMPTY_CHANNEL_GRACE,
            lambda: asyncio.ensure_future(self._leave_empty_channel(player)),
        )

    async def _leave_empty_channel(self, player: BorebotPlayer) -> None:
        player._leave_callback = None

        if player.is_dead or not player.channel:
            return

        if player.twentyfourseven or player._humans():
            return

        await player.destroy()

    async def get_player(
        self,
        ctx: Context,
        *,
        connect: bool = False,
    ) -> BorebotPlayer:
        if not getattr(self.bot, "node", None):
            raise CommandError(
                "The NodeLink connection isn't configured. "
            )

        if not isinstance(ctx.author, discord.Member):
            raise CommandError("This command can only be used in a server.")

        voice = ctx.author.voice
        if not voice or not voice.channel:
            raise CommandError("You must join a voice channel first.")

        player = ctx.guild.voice_client

        if isinstance(player, BorebotPlayer) and player.is_dead:
            # Destroyed on the node but still attached to the guild.
            player = None

        if player and player.channel:
            if player.channel.id != voice.channel.id:
                raise CommandError(
                    "You must be in the same voice channel as Borebot."
                )
        elif player is not None:
            # A voice state update can clear the channel before the player is
            # unregistered, so reattach instead of playing into nothing.
            if not connect:
                raise CommandError("Borebot isn't connected to a voice channel.")

            try:
                await player.move_to(voice.channel)
            except Exception as exc:
                raise CommandError(
                    f"Couldn't connect to the voice channel: {exc}"
                ) from exc

        if player is None:
            if not connect:
                raise CommandError("Borebot isn't connected to a voice channel.")

            try:
                player = await voice.channel.connect(
                    cls=BorebotPlayer,
                    self_deaf=True,
                )
            except Exception as exc:
                raise CommandError(
                    f"Couldn't connect to the voice channel: {exc}"
                ) from exc

            player.invoke_id = ctx.channel.id
            await player.set_volume(100)

        if not isinstance(player, BorebotPlayer):
            raise CommandError("The connected voice player isn't a music player.")

        if player.invoke_id is None:
            player.invoke_id = ctx.channel.id

        if not player.settings_loaded:
            player.settings_loaded = True
            await self.apply_settings(player)

        return player

    async def apply_settings(self, player: BorebotPlayer) -> None:
        row = await self.bot.pool.fetchrow(
            "SELECT volume, loop_mode, autoplay, twentyfourseven "
            "FROM music_settings WHERE guild_id = $1",
            player.guild.id,
        )

        if row is None:
            return

        player.twentyfourseven = row["twentyfourseven"]
        player.autoplay = row["autoplay"]
        await player.set_volume(row["volume"])

        if row["loop_mode"] != "off" and not player.is_playing:
            player.loop = row["loop_mode"]

    @command(name="current", aliases=["cur"])
    async def current(self, ctx: Context):
        """View the currently playing track."""
        player = await self.get_player(ctx)
        track = player.current or player.track

        if not track:
            return await ctx.warn("Nothing is currently playing.")

        return await ctx.embed(
            title="Now Playing",
            description=(
                f"{self.format_track(track)}\n"
                f"Channel: {player.channel.mention}\n"
                f"Requested by: {self.requester(track)}\n"
                f"Position: `{duration(player.position)}` / "
                f"`{duration(track.length)}`"
            ),
            color=COLORS.neutral,
        )

    @staticmethod
    async def search(player: BorebotPlayer, query: str, ctx: Context):
        """Search the node, falling back to YouTube Music if needed.

        Some NodeLink providers return no results for plain `ytsearch`.
        """
        results = await player.get_tracks(
            query=query,
            ctx=ctx,
            search_type=lava_lyra.SearchType.ytsearch,
        )

        if results:
            return results

        return await player.get_tracks(
            query=query,
            ctx=ctx,
            search_type=lava_lyra.SearchType.ytmsearch,
        )

    @command(
        name="play",
        aliases=["p"],
        usage="(song, URL, or search query)",
        example="never gonna give you up",
    )
    async def play(self, ctx: Context, *, query: str | None = None):
        """Play music or add it to the queue."""
        if not query:
            if ctx.invoked_with in ("queue", "q"):
                return await self.show_queue(ctx)

            return await ctx.send_help(ctx.command)

        player = await self.get_player(ctx, connect=True)

        try:
            results = await self.search(player, query, ctx)
        except Exception:
            logger.exception("Music search failed")
            return await ctx.warn("No results were found for that query.")

        if not results:
            return await ctx.warn("No results were found for that query.")

        if isinstance(results, lava_lyra.Playlist):
            tracks = list(results.tracks)

            if not tracks:
                return await ctx.warn("That playlist contains no playable tracks.")

            for track in tracks:
                await player.insert(track)

            await ctx.approve(
                f"**Added {len(tracks)} tracks** from "
                f"[**{results.name}**]({results.uri}) to the **queue**."
            )
        else:
            track = results[0]
            await player.insert(track)

            if player.is_playing:
                return await ctx.approve(
                    f"**Queued** {self.format_track(track)}."
                )

        if not player.is_playing and not player.waiting:
            player.invoke_id = ctx.channel.id
            await player.next()

    @group(
        name="queue",
        aliases=["q"],
        invoke_without_command=True,
        description="View the queue, or manage it with a subcommand.",
        example="remove 3",
    )
    async def queue(self, ctx: Context):
        """View the queue."""
        return await self.show_queue(ctx)

    async def show_queue(self, ctx: Context):
        player = await self.get_player(ctx)
        tracks = player.peek()
        current = player.current or player.track

        if not current and not tracks:
            return await ctx.warn("The queue is empty.")

        fields = []

        if current:
            fields.append(
                {
                    "name": "Now Playing",
                    "value": (
                        f"{self.format_track(current)}\n"
                        f"`{duration(player.position)}` / "
                        f"`{duration(current.length)}`"
                    ),
                    "inline": False,
                }
            )

        if tracks:
            lines = [
                f"`{index}.` {self.format_track(track)} "
                f"{self.requester(track)}"
                for index, track in enumerate(tracks[:20], start=1)
            ]

            fields.append(
                {
                    "name": f"Up Next ({len(tracks)} tracks)",
                    "value": "\n".join(lines),
                    "inline": False,
                }
            )

        return await ctx.embed(
            title=f"Queue ({player.channel.name})",
            fields=fields,
            color=COLORS.neutral,
        )

    @queue.command(
        name="remove",
        usage="(track index)",
        description="Remove a queued track.",
        example="3",
    )
    async def queue_remove(self, ctx: Context, index: int):
        """Remove a queued track."""
        player = await self.get_player(ctx)
        size = player.qsize()

        if not size:
            return await ctx.warn("The queue is empty.")

        if not 1 <= index <= size:
            return await ctx.warn(
                f"Track index must be between `1` and `{size}`."
            )

        track = await player.remove_at(index)

        return await ctx.approve(
            f"**Removed** {self.format_track(track)} from the **queue**."
        )

    @queue.command(
        name="move",
        usage="(track index) (new index)",
        description="Move a queued track to a new position.",
        example="3 1",
    )
    async def queue_move(self, ctx: Context, index: int, new_index: int):
        """Move a queued track to a new position."""
        player = await self.get_player(ctx)
        size = player.qsize()

        if not size:
            return await ctx.warn("The queue is empty.")

        if not 1 <= index <= size:
            return await ctx.warn(
                f"Track index must be between `1` and `{size}`."
            )

        if not 1 <= new_index <= size:
            return await ctx.warn(
                f"New index must be between `1` and `{size}`."
            )

        track = await player.move_at(index, new_index)

        return await ctx.approve(
            f"**Moved** {self.format_track(track)} to position `{new_index}`."
        )

    @queue.command(
        name="shuffle",
        aliases=["mix"],
        description="Shuffle queued tracks.",
        example="",
    )
    async def queue_shuffle(self, ctx: Context):
        """Shuffle queued tracks."""
        player = await self.get_player(ctx)

        if player.qsize() < 2:
            return await ctx.warn(
                "At least two queued tracks are needed to shuffle."
            )

        await player.shuffle_queue()
        return await ctx.approve("**Shuffled** the **queue**.")

    @queue.command(
        name="clear",
        description="Clear the queue.",
        example="",
    )
    async def queue_clear(self, ctx: Context):
        """Clear the queue."""
        player = await self.get_player(ctx)
        count = await player.clear_queue()

        if not count:
            return await ctx.warn("The queue is already empty.")

        return await ctx.approve(f"**Cleared** **{count}** queued tracks.")

    @command(name="seek", aliases=["ff", "rw"], usage="(position)", example="1:30")
    async def seek(self, ctx: Context, *, position: str):
        """Seek to a track position."""
        player = await self.get_player(ctx)
        track = player.current or player.track

        if not track:
            return await ctx.warn("Nothing is currently playing.")

        try:
            milliseconds = parse_position(position)
        except ValueError as exc:
            return await ctx.warn(str(exc))

        if not track.is_stream and track.length:
            milliseconds = min(milliseconds, track.length)

        await player.seek(position=milliseconds)
        return await ctx.approve(f"**Seeked** to `{duration(milliseconds)}`.")

    @command(name="skip", aliases=["sk"], example="")
    async def skip(self, ctx: Context):
        """Skip the current track."""
        player = await self.get_player(ctx)

        if not (player.current or player.track):
            return await ctx.warn("Nothing is currently playing.")

        await player.skip()
        return await ctx.approve("**Skipped** the **current track**.")

    @discord.ext.commands.hybrid_command(
        name="voteskip",
        aliases=["vs", "vskip"],
        description="Vote to skip the current track.",
        example="",
    )
    async def voteskip(self, ctx: Context):
        """Vote to skip the current track."""
        player = await self.get_player(ctx)
        track = player.current or player.track

        if not track:
            return await ctx.warn("Nothing is currently playing.")

        requester = getattr(track, "requester", None)
        humans = [
            member
            for member in player._humans()
            if not requester or member.id != requester.id
        ]

        if not humans:
            player.voteskip_users.clear()
            player.voteskip_message_id = None
            await player.skip()

            return await ctx.approve(
                "**Skipped** the **current track** (no other listeners to vote)."
            )

        if requester and ctx.author.id == requester.id:
            return await ctx.deny(
                "The requester cannot start a vote on their own track."
            )

        if ctx.author.id in player.voteskip_users:
            return await ctx.warn("You already **voted** to **skip** this track.")

        threshold = math.ceil(len(humans) / 2)
        player.voteskip_users.add(ctx.author.id)
        votes = len(player.voteskip_users)

        vote_message = await self._get_vote_message(ctx, player)

        if votes >= threshold:
            player.voteskip_users.clear()
            player.voteskip_message_id = None

            if vote_message:
                try:
                    await vote_message.edit(content="**Vote passed.** Skipping the track.")
                except discord.HTTPException:
                    pass

            await player.skip()
            return await ctx.approve("**Vote passed.** Skipped the **current track**.")

        content = (
            f"**Vote to skip** `{votes}/{threshold}` votes "
            f"for {self.format_track(track)}."
        )

        if vote_message:
            try:
                await vote_message.edit(content=content)
                return
            except discord.HTTPException:
                player.voteskip_message_id = None

        try:
            message = await ctx.send(content=content)
            player.voteskip_message_id = message.id
        except discord.HTTPException:
            pass

    async def _get_vote_message(
        self,
        ctx: Context,
        player: BorebotPlayer,
    ) -> discord.Message | None:
        if player.voteskip_message_id is None:
            return None

        try:
            return await ctx.channel.fetch_message(player.voteskip_message_id)
        except discord.HTTPException:
            player.voteskip_message_id = None
            return None

    @discord.ext.commands.hybrid_command(
        name="join",
        aliases=["summon"],
        description="Connect to a voice channel without playing.",
        example="",
    )
    async def join(self, ctx: Context, channel: discord.VoiceChannel | None = None):
        """Connect to a voice channel without playing."""
        player = await self.get_player(ctx, connect=True)

        if channel and player.channel.id != channel.id:
            return await ctx.warn("Borebot is already in a **different** voice channel.")

        # A fresh join can abort a pending empty-channel leave.
        player.cancel_timers()

        return await ctx.approve(
            f"Joined {player.channel.mention} without playing anything."
        )

    @command(name="pause", aliases=["stop"], example="")
    async def pause(self, ctx: Context):
        """Pause playback."""
        player = await self.get_player(ctx)

        if not player.is_playing:
            return await ctx.warn("There isn't a track playing.")

        if player.is_paused:
            return await ctx.warn("Playback is already paused.")

        await player.set_pause(True)
        return await ctx.approve("**Playback** paused.")

    @command(name="resume", aliases=["unpause"], example="")
    async def resume(self, ctx: Context):
        """Resume playback."""
        player = await self.get_player(ctx)

        if not player.is_paused:
            return await ctx.warn("The track isn't paused.")

        await player.set_pause(False)
        return await ctx.approve("**Playback** resumed.")

    @command(name="volume", aliases=["vol", "v"], usage="(0-100)", example="50")
    async def volume(self, ctx: Context, percentage: int | None = None):
        """View or change the volume percentage."""
        player = await self.get_player(ctx)

        if percentage is None:
            return await ctx.embed(
                description=f"Current volume: `{player.volume}%`",
                color=COLORS.neutral,
            )

        if not 0 <= percentage <= 100:
            return await ctx.warn("Volume must be between `0` and `100`.")

        await player.set_volume(percentage)

        await self.bot.pool.execute(
            "INSERT INTO music_settings (guild_id, volume) VALUES ($1, $2) "
            "ON CONFLICT (guild_id) DO UPDATE SET volume = EXCLUDED.volume",
            ctx.guild.id,
            percentage,
        )

        return await ctx.approve(f"Set the **volume** to `{percentage}%`.")

    @command(name="loop", aliases=["repeat"], usage="(off, track, or queue)", example="track")
    async def loop(self, ctx: Context, mode: str | None = None):
        """Set loop mode to off, track, or queue."""
        player = await self.get_player(ctx)

        if mode is None:
            return await ctx.embed(
                description=(
                    f"Loop mode: `{player.loop if player.loop else 'off'}`"
                ),
                color=COLORS.neutral,
            )

        mode = mode.lower()

        if mode not in {"off", "track", "queue"}:
            return await ctx.warn(
                "Choose a loop mode: `off`, `track`, or `queue`."
            )

        player.loop = False if mode == "off" else mode

        await self.bot.pool.execute(
            "INSERT INTO music_settings (guild_id, loop_mode) VALUES ($1, $2) "
            "ON CONFLICT (guild_id) DO UPDATE SET loop_mode = EXCLUDED.loop_mode",
            ctx.guild.id,
            mode,
        )

        return await ctx.approve(f"**Loop mode** set to `{mode}`.")

    @discord.ext.commands.hybrid_command(
        name="247",
        aliases=["twentyfourseven"],
        description="Keep Borebot in voice even when the channel is empty.",
        example="on",
    )
    @has_permissions(manage_guild=True)
    async def twentyfourseven(self, ctx: Context, *, state: Literal["on", "off"]):
        """Toggle 24/7 mode for this server."""
        enabled = state == "on"

        await self.bot.pool.execute(
            "INSERT INTO music_settings (guild_id, twentyfourseven) "
            "VALUES ($1, $2) "
            "ON CONFLICT (guild_id) DO UPDATE "
            "SET twentyfourseven = EXCLUDED.twentyfourseven",
            ctx.guild.id,
            enabled,
        )

        player = ctx.guild.voice_client

        if isinstance(player, BorebotPlayer) and not player.is_dead:
            player.twentyfourseven = enabled

            if enabled:
                player.cancel_timers()
                return await ctx.approve(
                    "**24/7 mode** is now **on**. Borebot won't leave an empty channel."
                )

            return await ctx.approve(
                "**24/7 mode** is now **off**. Empty channels can trigger a disconnect."
            )

        if enabled:
            return await ctx.approve("**24/7 mode** is now **on**.")

        return await ctx.approve("**24/7 mode** is now **off**.")

    @discord.ext.commands.hybrid_command(
        name="autoplay",
        aliases=["ap"],
        description="Turn autoplay on or off.",
        example="on",
    )
    async def autoplay(self, ctx: Context, *, state: Literal["on", "off"]):
        """Toggle autoplay for this server."""
        player = await self.get_player(ctx)
        player.autoplay = state == "on"

        await self.bot.pool.execute(
            "INSERT INTO music_settings (guild_id, autoplay) VALUES ($1, $2) "
            "ON CONFLICT (guild_id) DO UPDATE SET autoplay = EXCLUDED.autoplay",
            ctx.guild.id,
            player.autoplay,
        )

        if player.autoplay:
            return await ctx.approve("**Autoplay** is now **on**.")

        return await ctx.approve("**Autoplay** is now **off**.")

    @discord.ext.commands.hybrid_command(
        name="idle",
        description="Show how long until the player idle-disconnects.",
        example="",
    )
    async def idle(self, ctx: Context):
        """Show the remaining idle countdown."""
        player = await self.get_player(ctx)

        if player.twentyfourseven:
            return await ctx.embed(
                description="Idle disconnect: `Disabled` (24/7 is on).",
                color=COLORS.neutral,
            )

        if player._idle_task is None or player._idle_task.done():
            return await ctx.warn("Borebot isn't waiting on an **idle disconnect**.")

        seconds = max(0, (player._idle_deadline or 0) - asyncio.get_running_loop().time())

        return await ctx.embed(
            description=(
                "Idle disconnect in "
                f"`{str(timedelta(seconds=int(seconds)))}`."
            ),
            color=COLORS.neutral,
        )

    @command(name="disconnect", aliases=["dc", "leave"], example="")
    async def disconnect(self, ctx: Context):
        """Stop playback and leave voice."""
        player = await self.get_player(ctx)
        await player.destroy()

        return await ctx.approve("**Disconnected** from the voice channel.")


async def setup(bot) -> None:
    # `cogs/fun` owns the lyrics command; the music cog never registers one.
    if bot.get_command("lyrics") is not None:
        logger.info("Lyrics is provided by another cog, skipping it here.")

    await bot.add_cog(Music(bot))
