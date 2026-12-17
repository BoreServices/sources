"""Anonymous confessions with reporting, blacklists and per-author mutes.

Mixed into the Engagement cog:

    class Engagement(ConfessionsMixin, CogMeta)

The owning cog calls ``confessions_load`` from its own ``cog_load``.
"""

from __future__ import annotations

import hashlib
import secrets
from typing import Optional, Union

import aiohttp
import asyncpg
import discord
from discord import Attachment, Embed, TextChannel
from discord.ext import commands
from discord.utils import escape_markdown
from loguru import logger

from base.config import COLORS, EMOJIS
from base.context import Context
from base.managers.predicates import has_permissions

from .views import Confirm

MAX_CONFESSION_LENGTH = 1900
MAX_WEBHOOK_NAME = 80
MAX_AVATAR_BYTES = 8 * 1024 * 1024
CONFESSION_PAGE_SIZE = 10
BLACKLIST_PAGE_SIZE = 15

SCHEMA = """
CREATE TABLE IF NOT EXISTS confessions_config (
    guild_id BIGINT PRIMARY KEY,
    channel_id BIGINT,
    webhook_id BIGINT,
    webhook_token TEXT,
    name TEXT NOT NULL DEFAULT 'Confessions',
    avatar_url TEXT,
    enabled BOOL NOT NULL DEFAULT TRUE,
    report_channel_id BIGINT,
    secret TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS confessions (
    guild_id BIGINT NOT NULL,
    confession_number INT NOT NULL,
    author_hash TEXT NOT NULL,
    content TEXT NOT NULL,
    message_id BIGINT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (guild_id, confession_number)
);
CREATE INDEX IF NOT EXISTS confessions_hash ON confessions(guild_id, author_hash);

CREATE TABLE IF NOT EXISTS confessions_blacklist (
    guild_id BIGINT NOT NULL,
    word TEXT NOT NULL,
    PRIMARY KEY (guild_id, word)
);

CREATE TABLE IF NOT EXISTS confessions_mutes (
    guild_id BIGINT NOT NULL,
    author_hash TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (guild_id, author_hash)
);

CREATE TABLE IF NOT EXISTS confessions_reports (
    guild_id BIGINT NOT NULL,
    confession_number INT NOT NULL,
    reporter_id BIGINT NOT NULL,
    reason TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS confessions_reports_lookup ON confessions_reports(guild_id, confession_number);
"""


class ConfessionsMixin:
    """Anonymous confessions, mixed into the Engagement cog."""

    async def confessions_load(self) -> None:
        await self.bot.pool.execute(SCHEMA)

    # -------------------------------------------------------------- helpers #

    async def _confess_get_config(self, guild_id: int) -> Optional[dict]:
        row = await self.bot.pool.fetchrow(
            "SELECT * FROM confessions_config WHERE guild_id = $1", guild_id
        )
        return dict(row) if row else None

    def _confess_hash_author(self, guild_id: int, author_id: int, secret: str) -> str:
        return hashlib.sha256(f"{guild_id}:{author_id}:{secret}".encode()).hexdigest()

    async def _confess_ensure_webhook(
        self, config: dict, channel: Optional[TextChannel]
    ) -> tuple[int, str]:
        if channel is None:
            raise commands.CommandError("The confession channel no longer exists.")
        if config["webhook_id"] and config["webhook_token"]:
            return config["webhook_id"], config["webhook_token"]

        avatar = None
        if config["avatar_url"]:
            try:
                async with aiohttp.ClientSession() as session:
                    async with session.get(config["avatar_url"]) as response:
                        content_type = response.headers.get("Content-Type", "")
                        if response.status == 200 and content_type.startswith("image/"):
                            data = await response.read()
                            if len(data) <= MAX_AVATAR_BYTES:
                                avatar = data
            except aiohttp.ClientError as exc:
                logger.warning(f"Could not fetch the confession webhook avatar: {exc}")

        try:
            created = await channel.create_webhook(
                name=config["name"], avatar=avatar, reason="Confessions webhook"
            )
        except discord.Forbidden as exc:
            raise commands.CommandError(
                "I need **Manage Webhooks** in the confession channel."
            ) from exc
        except discord.HTTPException as exc:
            raise commands.CommandError(
                "Discord refused to create the confession webhook."
            ) from exc

        await self.bot.pool.execute(
            "UPDATE confessions_config SET webhook_id = $2, webhook_token = $3 "
            "WHERE guild_id = $1",
            config["guild_id"],
            created.id,
            created.token,
        )
        config["webhook_id"] = created.id
        config["webhook_token"] = created.token
        return created.id, created.token

    async def _confess_send(
        self,
        config: dict,
        channel: Optional[TextChannel],
        content: str,
        *,
        _retried: bool = False,
    ) -> discord.Message:
        if not config["webhook_id"] or not config["webhook_token"]:
            await self._confess_ensure_webhook(config, channel)

        webhook = discord.Webhook.partial(
            config["webhook_id"],
            config["webhook_token"],
            session=self.bot.http._HTTPClient__session,
        )
        try:
            return await webhook.send(
                content=content,
                username=config["name"],
                avatar_url=config["avatar_url"],
                allowed_mentions=discord.AllowedMentions.none(),
                wait=True,
            )
        except discord.NotFound:
            if _retried:
                raise
            await self._confess_recreate_webhook(config, channel)
            return await self._confess_send(config, channel, content, _retried=True)

    async def _confess_recreate_webhook(
        self, config: dict, channel: Optional[TextChannel]
    ) -> tuple[int, str]:
        if config["webhook_id"] and config["webhook_token"]:
            webhook = discord.Webhook.partial(
                config["webhook_id"],
                config["webhook_token"],
                session=self.bot.http._HTTPClient__session,
            )
            try:
                await webhook.delete(reason="Confessions webhook recreate")
            except discord.NotFound as exc:
                logger.debug(f"Confession webhook was already gone: {exc}")
            except discord.Forbidden as exc:
                logger.debug(f"Confession webhook could not be deleted: {exc}")
            except discord.HTTPException as exc:
                logger.debug(f"Confession webhook delete failed: {exc}")
        config["webhook_id"] = None
        config["webhook_token"] = None
        return await self._confess_ensure_webhook(config, channel)

    # -------------------------------------------------------- user commands #

    @commands.command(
        name="confess",
        description="Submit an anonymous confession",
        example="<text>",
    )
    async def confess(self, ctx: Context, *, text: str):
        if ctx.guild is None:
            return await ctx.warn("This command can only be used in a **server**.")

        config = await self._confess_get_config(ctx.guild.id)
        if config is None or not config["enabled"]:
            return await ctx.warn("Confessions are **disabled** in this server.")

        text = text.strip()
        if not text:
            return await ctx.warn("Provide the **confession** text.")
        if text.startswith("{embed}"):
            return await ctx.warn("Embed scripts are **not allowed** in confessions.")
        if len(text) > MAX_CONFESSION_LENGTH:
            return await ctx.warn(
                f"Confessions can be at most **{MAX_CONFESSION_LENGTH}** characters."
            )

        blocked = await self.bot.pool.fetchval(
            "SELECT 1 FROM confessions_blacklist "
            "WHERE guild_id = $1 AND $2 LIKE '%' || word || '%' LIMIT 1",
            ctx.guild.id,
            text.lower(),
        )
        if blocked:
            return await ctx.warn("Your confession contains a **blocked phrase**.")

        author_hash = self._confess_hash_author(
            ctx.guild.id, ctx.author.id, config["secret"]
        )
        muted = await self.bot.pool.fetchval(
            "SELECT 1 FROM confessions_mutes WHERE guild_id = $1 AND author_hash = $2",
            ctx.guild.id,
            author_hash,
        )
        if muted:
            return await ctx.deny("You are **muted** from submitting confessions.")

        channel = (
            ctx.guild.get_channel(config["channel_id"])
            if config["channel_id"]
            else None
        )
        if not isinstance(channel, TextChannel):
            return await ctx.warn("The confession channel **no longer exists**.")

        message = None
        try:
            async with self.bot.pool.acquire() as connection:
                async with connection.transaction():
                    await connection.execute(
                        "SELECT pg_advisory_xact_lock($1)", ctx.guild.id
                    )
                    next_num = await connection.fetchval(
                        "SELECT COALESCE(MAX(confession_number), 0) + 1 "
                        "FROM confessions WHERE guild_id = $1",
                        ctx.guild.id,
                    )
                    message = await self._confess_send(config, channel, text)
                    await connection.execute(
                        "INSERT INTO confessions "
                        "(guild_id, confession_number, author_hash, content, message_id) "
                        "VALUES ($1, $2, $3, $4, $5)",
                        ctx.guild.id,
                        next_num,
                        author_hash,
                        text,
                        message.id,
                    )
        except commands.CommandError as exc:
            return await ctx.warn(str(exc))
        except discord.HTTPException as exc:
            logger.warning(f"Confession send failed in guild {ctx.guild.id}: {exc}")
            if message is not None:
                try:
                    await message.delete()
                except discord.HTTPException as exc:
                    logger.debug(
                        f"Could not remove the unsent confession in guild "
                        f"{ctx.guild.id}: {exc}"
                    )
            return await ctx.warn("I couldn't post your **confession**. Try again later.")
        except asyncpg.PostgresError as exc:
            logger.error(f"Confession insert failed in guild {ctx.guild.id}: {exc}")
            if message is not None:
                try:
                    await message.delete()
                except discord.HTTPException as exc:
                    logger.debug(
                        f"Could not remove the unsaved confession in guild "
                        f"{ctx.guild.id}: {exc}"
                    )
            return await ctx.warn("I couldn't save your **confession**. Try again later.")

        try:
            await ctx.message.delete()
        except discord.Forbidden as exc:
            logger.warning(
                f"Could not delete the confession command in guild {ctx.guild.id}: {exc}"
            )
        except discord.HTTPException as exc:
            logger.debug(
                f"Could not delete the confession command in guild "
                f"{ctx.guild.id}: {exc}"
            )

        # No confession number in the reply, and it disappears: if the command
        # message survives a missing Manage Messages, nothing links it to a post.
        return await ctx.approve(
            "Your **confession** was submitted.", delete_after=15
        )

    # ------------------------------------------------------- admin commands #

    @commands.group(
        name="confessions",
        aliases=["confession"],
        invoke_without_command=True,
        description="Configure anonymous confessions",
        example="add #confessions",
    )
    async def confessions(self, ctx: Context):
        return await ctx.send_help(ctx.command)

    @confessions.command(
        name="report",
        description="Report a confession to the staff",
        example="5 <reason>",
    )
    async def confessions_report(
        self, ctx: Context, confession_number: int, *, reason: str
    ):
        config = await self._confess_get_config(ctx.guild.id)
        if config is None or config["report_channel_id"] is None:
            return await ctx.warn("Confession **reports** are not configured.")

        row = await self.bot.pool.fetchrow(
            "SELECT * FROM confessions WHERE guild_id = $1 AND confession_number = $2",
            ctx.guild.id,
            confession_number,
        )
        if row is None:
            return await ctx.warn(
                f"No confession with number **#{confession_number}** exists."
            )

        report_channel = ctx.guild.get_channel(config["report_channel_id"])
        if not isinstance(report_channel, TextChannel):
            return await ctx.warn("The confession **report channel** no longer exists.")

        quoted = "\n".join(f"> {line}" for line in row["content"].splitlines())
        if len(quoted) > 1024:
            quoted = quoted[:1021] + "..."

        embed = Embed(
            title=f"Confession #{row['confession_number']} report",
            color=COLORS.warn,
        )
        embed.add_field(
            name="Confession #", value=f"#{row['confession_number']}", inline=True
        )
        embed.add_field(name="Reported content", value=quoted, inline=False)
        embed.add_field(name="Reason", value=reason[:1024], inline=False)
        embed.add_field(
            name="Reporter",
            value=f"{ctx.author.mention} (`{ctx.author.id}`)",
            inline=False,
        )
        if row["message_id"]:
            embed.add_field(
                name="Message",
                value=(
                    f"[Jump to confession](https://discord.com/channels/"
                    f"{ctx.guild.id}/{config['channel_id']}/{row['message_id']})"
                ),
                inline=False,
            )

        try:
            await report_channel.send(
                embed=embed,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except discord.Forbidden:
            return await ctx.deny(
                "I am missing **Send Messages** or **Embed Links** in the report channel."
            )
        except discord.HTTPException as exc:
            logger.warning(f"Confession report failed in guild {ctx.guild.id}: {exc}")
            return await ctx.warn("I couldn't post the **report**. Try again later.")

        await self.bot.pool.execute(
            "INSERT INTO confessions_reports "
            "(guild_id, confession_number, reporter_id, reason) "
            "VALUES ($1, $2, $3, $4)",
            ctx.guild.id,
            confession_number,
            ctx.author.id,
            reason,
        )
        return await ctx.approve("Report submitted to **staff**.")

    @confessions.command(
        name="add",
        description="Set the channel where confessions are posted",
        example="#confessions",
    )
    @has_permissions(manage_guild=True)
    async def confessions_add(self, ctx: Context, channel: TextChannel):
        existing = await self._confess_get_config(ctx.guild.id)

        if existing is None:
            await self.bot.pool.execute(
                "INSERT INTO confessions_config (guild_id, channel_id, secret) "
                "VALUES ($1, $2, $3)",
                ctx.guild.id,
                channel.id,
                secrets.token_hex(32),
            )
            return await ctx.approve(
                f"Confessions are now **configured** in {channel.mention}."
            )

        if existing["channel_id"] == channel.id:
            return await ctx.approve(
                f"Confessions are already **configured** in {channel.mention}."
            )

        if existing["webhook_id"] and existing["webhook_token"]:
            webhook = discord.Webhook.partial(
                existing["webhook_id"],
                existing["webhook_token"],
                session=self.bot.http._HTTPClient__session,
            )
            try:
                await webhook.delete(reason="Confessions channel changed")
            except discord.NotFound as exc:
                logger.debug(f"Old confession webhook was already gone: {exc}")
            except discord.HTTPException as exc:
                logger.debug(f"Old confession webhook could not be deleted: {exc}")

        await self.bot.pool.execute(
            "UPDATE confessions_config SET channel_id = $2, webhook_id = NULL, "
            "webhook_token = NULL WHERE guild_id = $1",
            ctx.guild.id,
            channel.id,
        )
        return await ctx.approve(
            f"Confessions are now **configured** in {channel.mention}."
        )

    @confessions.command(
        name="remove",
        description="Remove the confession configuration",
        example="remove",
    )
    @has_permissions(manage_guild=True)
    async def confessions_remove(self, ctx: Context):
        config = await self._confess_get_config(ctx.guild.id)
        if config is None:
            return await ctx.warn("Confessions are **not configured**.")

        if config["webhook_id"] and config["webhook_token"]:
            webhook = discord.Webhook.partial(
                config["webhook_id"],
                config["webhook_token"],
                session=self.bot.http._HTTPClient__session,
            )
            try:
                await webhook.delete(reason="Confessions removed")
            except discord.HTTPException as exc:
                logger.debug(f"Confession webhook could not be deleted: {exc}")

        await self.bot.pool.execute(
            "DELETE FROM confessions_config WHERE guild_id = $1", ctx.guild.id
        )
        return await ctx.approve("Confessions are now **removed**.")

    @confessions.command(
        name="config",
        description="Show the confession configuration",
        example="config",
    )
    @has_permissions(manage_guild=True)
    async def confessions_config(self, ctx: Context):
        config = await self._confess_get_config(ctx.guild.id)
        if config is None:
            return await ctx.warn(
                f"Run `{ctx.clean_prefix}confessions add <channel>` first."
            )

        counts = await self.bot.pool.fetchrow(
            "SELECT "
            "(SELECT count(*) FROM confessions_blacklist WHERE guild_id = $1) AS blacklist, "
            "(SELECT count(*) FROM confessions_mutes WHERE guild_id = $1) AS mutes",
            ctx.guild.id,
        )
        channel = (
            ctx.guild.get_channel(config["channel_id"])
            if config["channel_id"]
            else None
        )

        fields = [
            {
                "name": "Channel",
                "value": channel.mention if channel is not None else "Not set",
                "inline": True,
            },
            {"name": "Webhook name", "value": config["name"], "inline": True},
            {
                "name": "Avatar",
                "value": config["avatar_url"] or "default",
                "inline": True,
            },
            {
                "name": "Enabled",
                "value": "Yes" if config["enabled"] else "No",
                "inline": True,
            },
            {
                "name": "Report channel",
                "value": (
                    f"<#{config['report_channel_id']}>"
                    if config["report_channel_id"]
                    else "Not set"
                ),
                "inline": True,
            },
            {"name": "Blocked phrases", "value": str(counts["blacklist"]), "inline": True},
            {"name": "Muted authors", "value": str(counts["mutes"]), "inline": True},
        ]
        if channel is None:
            fields.append(
                {
                    "name": "Warning",
                    "value": "The confession channel **no longer exists**.",
                    "inline": False,
                }
            )
        elif not channel.permissions_for(ctx.guild.me).manage_messages:
            fields.append(
                {
                    "name": "Warning",
                    "value": (
                        f"I lack **Manage Messages** in {channel.mention}, "
                        "so I cannot delete confession commands."
                    ),
                    "inline": False,
                }
            )

        return await ctx.embed(
            title="Confessions configuration", color=COLORS.neutral, fields=fields
        )

    @confessions.command(
        name="enable",
        description="Enable confessions in this server",
        example="enable",
    )
    @has_permissions(manage_guild=True)
    async def confessions_enable(self, ctx: Context):
        updated = await self.bot.pool.fetchval(
            "UPDATE confessions_config SET enabled = TRUE "
            "WHERE guild_id = $1 RETURNING guild_id",
            ctx.guild.id,
        )
        if updated is None:
            return await ctx.warn(
                f"Run `{ctx.clean_prefix}confessions add <channel>` first."
            )
        return await ctx.approve("Confessions are now **enabled**.")

    @confessions.command(
        name="disable",
        description="Disable confessions in this server",
        example="disable",
    )
    @has_permissions(manage_guild=True)
    async def confessions_disable(self, ctx: Context):
        updated = await self.bot.pool.fetchval(
            "UPDATE confessions_config SET enabled = FALSE "
            "WHERE guild_id = $1 RETURNING guild_id",
            ctx.guild.id,
        )
        if updated is None:
            return await ctx.warn(
                f"Run `{ctx.clean_prefix}confessions add <channel>` first."
            )
        return await ctx.approve("Confessions are now **disabled**.")

    @confessions.command(
        name="name",
        description="Rename the confession webhook",
        example="Confessions",
    )
    @has_permissions(manage_guild=True)
    async def confessions_name(self, ctx: Context, *, name: str):
        name = name.strip()
        if not name or len(name) > MAX_WEBHOOK_NAME:
            return await ctx.warn(
                "Webhook names must be between **1** and **80** characters."
            )

        config = await self._confess_get_config(ctx.guild.id)
        if config is None:
            return await ctx.warn(
                f"Run `{ctx.clean_prefix}confessions add <channel>` first."
            )

        updated = await self.bot.pool.fetchval(
            "UPDATE confessions_config SET name = $2 "
            "WHERE guild_id = $1 RETURNING guild_id",
            ctx.guild.id,
            name,
        )
        if updated is None:
            return await ctx.warn("Confessions are **not configured**.")

        if config["webhook_id"] and config["webhook_token"]:
            webhook = discord.Webhook.partial(
                config["webhook_id"],
                config["webhook_token"],
                session=self.bot.http._HTTPClient__session,
            )
            try:
                await webhook.edit(
                    name=name,
                    reason=f"Confession webhook renamed by {ctx.author}",
                )
            except discord.NotFound:
                return await ctx.warn(
                    "The webhook **no longer exists**. It will be recreated "
                    "on the next confession."
                )
            except discord.Forbidden:
                return await ctx.deny(
                    "I am missing **Manage Webhooks** to rename that webhook."
                )
            except discord.HTTPException as exc:
                logger.warning(f"Confession webhook rename failed: {exc}")
                return await ctx.warn("Discord refused the **webhook rename**.")

        return await ctx.approve(
            f"The confession webhook name is now **{escape_markdown(name)}**."
        )

    @confessions.command(
        name="avatar",
        description="Change the confession webhook avatar",
        example="<attachment or url>",
    )
    @has_permissions(manage_guild=True)
    async def confessions_avatar(
        self,
        ctx: Context,
        source: Optional[Union[Attachment, str]] = None,
    ):
        config = await self._confess_get_config(ctx.guild.id)
        if config is None:
            return await ctx.warn(
                f"Run `{ctx.clean_prefix}confessions add <channel>` first."
            )

        miscellaneous = self.bot.get_cog("Miscellaneous")
        if miscellaneous is None:
            return await ctx.warn("The **image helper** is unavailable.")
        data = await miscellaneous._fetch_image(ctx, source)
        if data is None:
            return

        channel = (
            ctx.guild.get_channel(config["channel_id"])
            if config["channel_id"]
            else None
        )
        if not isinstance(channel, TextChannel):
            return await ctx.warn("The confession channel **no longer exists**.")

        try:
            webhook_id, webhook_token = await self._confess_ensure_webhook(
                config, channel
            )
        except commands.CommandError as exc:
            return await ctx.warn(str(exc))

        webhook = discord.Webhook.partial(
            webhook_id,
            webhook_token,
            session=self.bot.http._HTTPClient__session,
        )
        try:
            edited = await webhook.edit(
                avatar=data,
                reason=f"Confession webhook avatar changed by {ctx.author}",
            )
        except discord.NotFound:
            try:
                webhook_id, webhook_token = await self._confess_recreate_webhook(
                    config, channel
                )
            except commands.CommandError as exc:
                return await ctx.warn(str(exc))
            webhook = discord.Webhook.partial(
                webhook_id,
                webhook_token,
                session=self.bot.http._HTTPClient__session,
            )
            try:
                edited = await webhook.edit(
                    avatar=data,
                    reason=f"Confession webhook avatar changed by {ctx.author}",
                )
            except discord.Forbidden:
                return await ctx.deny(
                    "I am missing **Manage Webhooks** to change that webhook's avatar."
                )
            except discord.HTTPException as exc:
                logger.warning(f"Confession webhook avatar change failed: {exc}")
                return await ctx.warn("Discord refused the **avatar** change.")
        except discord.Forbidden:
            return await ctx.deny(
                "I am missing **Manage Webhooks** to change that webhook's avatar."
            )
        except discord.HTTPException as exc:
            logger.warning(f"Confession webhook avatar change failed: {exc}")
            return await ctx.warn("Discord refused the **avatar** change.")

        avatar_url = edited.avatar.url if edited.avatar else None
        await self.bot.pool.execute(
            "UPDATE confessions_config SET avatar_url = $2 WHERE guild_id = $1",
            ctx.guild.id,
            avatar_url,
        )
        if avatar_url:
            return await ctx.approve(
                f"The confession webhook avatar is now **set**: <{avatar_url}>."
            )
        return await ctx.approve("The confession webhook avatar is now **default**.")

    @confessions.command(
        name="reportchannel",
        description="Set or clear the channel that receives confession reports",
        example="#reports",
    )
    @has_permissions(manage_guild=True)
    async def confessions_reportchannel(
        self,
        ctx: Context,
        channel: Optional[Union[TextChannel, str]] = None,
    ):
        config = await self._confess_get_config(ctx.guild.id)
        if config is None:
            return await ctx.warn(
                f"Run `{ctx.clean_prefix}confessions add <channel>` first."
            )

        if channel is None:
            current = (
                f"<#{config['report_channel_id']}>"
                if config["report_channel_id"]
                else "not set"
            )
            return await ctx.embed(
                title="Confession report channel",
                color=COLORS.neutral,
                description=f"Reports are currently sent to {current}.",
            )

        if isinstance(channel, str):
            if channel.lower() != "clear":
                return await ctx.warn(
                    "Provide a **channel**, or `clear` to disable reports."
                )
            await self.bot.pool.execute(
                "UPDATE confessions_config SET report_channel_id = NULL "
                "WHERE guild_id = $1",
                ctx.guild.id,
            )
            return await ctx.approve("Confession reports are now **disabled**.")

        await self.bot.pool.execute(
            "UPDATE confessions_config SET report_channel_id = $2 "
            "WHERE guild_id = $1",
            ctx.guild.id,
            channel.id,
        )
        return await ctx.approve(
            f"Confession reports will be sent to {channel.mention}."
        )

    @confessions.command(
        name="mute",
        description="Mute the author of a confession from future confessions",
        example="5",
    )
    @has_permissions(manage_guild=True)
    async def confessions_mute(self, ctx: Context, confession_number: int):
        row = await self.bot.pool.fetchrow(
            "SELECT author_hash FROM confessions "
            "WHERE guild_id = $1 AND confession_number = $2",
            ctx.guild.id,
            confession_number,
        )
        if row is None:
            return await ctx.warn(
                f"No confession with number **#{confession_number}** exists."
            )

        await self.bot.pool.execute(
            "INSERT INTO confessions_mutes (guild_id, author_hash) VALUES ($1, $2) "
            "ON CONFLICT DO NOTHING",
            ctx.guild.id,
            row["author_hash"],
        )
        return await ctx.approve(
            f"Muted the author of **confession #{confession_number}** from "
            f"**future confessions**. This does **not** remove confession "
            f"#{confession_number} itself. They will see the mute when they "
            f"try again, so it **reveals** who wrote it."
        )

    @confessions.command(
        name="unmute",
        description="Unmute the author of a confession",
        example="5",
    )
    @has_permissions(manage_guild=True)
    async def confessions_unmute(self, ctx: Context, confession_number: int):
        row = await self.bot.pool.fetchrow(
            "SELECT author_hash FROM confessions "
            "WHERE guild_id = $1 AND confession_number = $2",
            ctx.guild.id,
            confession_number,
        )
        if row is None:
            return await ctx.warn(
                f"No confession with number **#{confession_number}** exists."
            )

        removed = await self.bot.pool.fetchval(
            "DELETE FROM confessions_mutes "
            "WHERE guild_id = $1 AND author_hash = $2 RETURNING author_hash",
            ctx.guild.id,
            row["author_hash"],
        )
        if removed is None:
            return await ctx.warn(
                f"The author of **confession #{confession_number}** is **not muted**."
            )
        return await ctx.approve(
            f"The author of **confession #{confession_number}** can submit "
            "**confessions** again."
        )

    @confessions.command(
        name="mutelist",
        description="List muted confession authors",
        example="mutelist",
    )
    @has_permissions(manage_guild=True)
    async def confessions_mutelist(self, ctx: Context):
        rows = await self.bot.pool.fetch(
            "SELECT m.author_hash, MAX(c.confession_number) AS latest "
            "FROM confessions_mutes m "
            "LEFT JOIN confessions c ON c.guild_id = m.guild_id "
            "AND c.author_hash = m.author_hash "
            "WHERE m.guild_id = $1 "
            "GROUP BY m.author_hash, m.created_at "
            "ORDER BY m.created_at",
            ctx.guild.id,
        )
        if not rows:
            return await ctx.warn("No authors are **muted**.")

        lines = [
            f"- Confession #{row['latest']}"
            if row["latest"] is not None
            else "- Confession #unknown"
            for row in rows
        ]
        pages = [
            Embed(
                title="Muted authors",
                color=COLORS.neutral,
                description="\n".join(lines[index : index + CONFESSION_PAGE_SIZE]),
            )
            for index in range(0, len(lines), CONFESSION_PAGE_SIZE)
        ]
        if len(pages) > 1:
            for index, page in enumerate(pages, start=1):
                page.set_footer(text=f"Page {index}/{len(pages)}")
        return await ctx.paginate(pages)

    @confessions.group(
        name="blacklist",
        invoke_without_command=True,
        description="Manage phrases that cannot appear in confessions",
        example="add badword",
    )
    @has_permissions(manage_guild=True)
    async def confessions_blacklist(self, ctx: Context):
        return await ctx.send_help(ctx.command)

    @confessions_blacklist.command(
        name="add",
        description="Block a phrase in confessions",
        example="badword",
    )
    @has_permissions(manage_guild=True)
    async def confessions_blacklist_add(self, ctx: Context, *, word: str):
        word = word.strip().lower()
        if not word:
            return await ctx.warn("Provide a **phrase** to block.")

        added = await self.bot.pool.fetchval(
            "INSERT INTO confessions_blacklist (guild_id, word) VALUES ($1, $2) "
            "ON CONFLICT DO NOTHING RETURNING word",
            ctx.guild.id,
            word,
        )
        if added is None:
            return await ctx.warn(f"The phrase `{word}` is **already blocked**.")
        return await ctx.approve(f"Blocked the phrase `{word}`.")

    @confessions_blacklist.command(
        name="remove",
        description="Unblock a phrase in confessions",
        example="badword",
    )
    @has_permissions(manage_guild=True)
    async def confessions_blacklist_remove(self, ctx: Context, *, word: str):
        word = word.strip().lower()
        if not word:
            return await ctx.warn("Provide a **phrase** to unblock.")

        removed = await self.bot.pool.fetchval(
            "DELETE FROM confessions_blacklist "
            "WHERE guild_id = $1 AND word = $2 RETURNING word",
            ctx.guild.id,
            word,
        )
        if removed is None:
            return await ctx.warn(f"The phrase `{word}` is **not blocked**.")
        return await ctx.approve(f"Unblocked the phrase `{word}`.")

    @confessions_blacklist.command(
        name="list",
        description="List blocked phrases",
        example="list",
    )
    @has_permissions(manage_guild=True)
    async def confessions_blacklist_list(self, ctx: Context):
        rows = await self.bot.pool.fetch(
            "SELECT word FROM confessions_blacklist "
            "WHERE guild_id = $1 ORDER BY word",
            ctx.guild.id,
        )
        if not rows:
            return await ctx.warn("No phrases are **blocked**.")

        lines = [f"- `{row['word']}`" for row in rows]
        pages = [
            Embed(
                title="Blocked phrases",
                color=COLORS.neutral,
                description="\n".join(lines[index : index + BLACKLIST_PAGE_SIZE]),
            )
            for index in range(0, len(lines), BLACKLIST_PAGE_SIZE)
        ]
        if len(pages) > 1:
            for index, page in enumerate(pages, start=1):
                page.set_footer(text=f"Page {index}/{len(pages)}")
        return await ctx.paginate(pages)

    @confessions_blacklist.command(
        name="clear",
        description="Clear every blocked phrase",
        example="clear",
    )
    @has_permissions(manage_guild=True)
    async def confessions_blacklist_clear(self, ctx: Context):
        count = await self.bot.pool.fetchval(
            "SELECT count(*) FROM confessions_blacklist WHERE guild_id = $1",
            ctx.guild.id,
        )
        if not count:
            return await ctx.warn("No phrases are **blocked**.")

        view = Confirm(ctx)
        view.message = await ctx.send(
            embed=Embed(
                color=COLORS.warn,
                description=(
                    f"{EMOJIS.WARN} {ctx.author.mention}: This clears "
                    f"**{count} blocked phrase(s)**. Confirm below."
                ),
            ),
            view=view,
        )
        await view.wait()
        if not view.value:
            return

        deleted = await self.bot.pool.fetch(
            "DELETE FROM confessions_blacklist WHERE guild_id = $1 RETURNING word",
            ctx.guild.id,
        )
        return await ctx.approve(
            f"Cleared **{len(deleted)} blocked phrase(s)**."
        )
