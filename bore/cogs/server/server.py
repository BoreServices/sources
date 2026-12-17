from typing import Union
import io
import time
import aiohttp
import re
from re import compile
import asyncio

from base.context import Confirmation
from base.managers.types import CogMeta
from base.context import Context
from cogs.server.pingonjoin import PingOnJoinMixin
from cogs.server.webhook import WebhookMixin
from cogs.server.filter import FilterMixin
from cogs.server.logs import LogsMixin
from base.managers.paginator import *
from base.config import *
from random import random, choice
from humanize import naturaltime
from loguru import logger
import humanize
from datetime import datetime, timedelta
import time

from discord import (
    Embed,
    User,
    Member,
    Message,
    Spotify,
    ActivityType,
    Permissions,
    Status,
    Invite,
    Role,
    Button,
    ButtonStyle,
    TextChannel,
    ui,
    Interaction,
    NotFound,
    HTTPException,
)
from discord.app_commands import (
    allowed_installs,
    allowed_contexts,
)
from discord.ext.commands import (
    command,
    cooldown,
    BucketType,
    Author,
    hybrid_command,
    group,
    Cog,
)
from discord.ui import View, button
import discord
from discord.utils import format_dt, oauth_url
from base.managers.predicates import has_permissions, guild_owner_only

from psutil import Process
from difflib import get_close_matches

from base.managers.EmbedBuilder import *


PUNISHMENTS = {"ban", "softban", "jail"}
def has_br_role():
    async def predicate(ctx: Context):
        check = await ctx.bot.pool.fetchrow(
            "SELECT * FROM booster_roles WHERE guild_id = $1 AND user_id = $2",
            ctx.guild.id,
            ctx.author.id,
        )
        if not check:
            await ctx.warn(
                f"You do not have a booster role set\nPlease use `{ctx.clean_prefix}br create` to create a booster role"
            )
        return check is not None

    return commands.check(predicate)

def level2():
    async def predicate(ctx: Context):
        if ctx.guild is not None and ctx.guild.premium_tier >= 2:
            return True
        else:
            await ctx.warn("This guild doesn't have level 2 boosts.")
            return False

    return commands.check(predicate)

def br_enabled():
    async def predicate(ctx: Context):
        check = await ctx.bot.pool.fetchrow(
            "SELECT 1 FROM booster_module WHERE guild_id = $1", ctx.guild.id
        )

        if check:
            return True
        else:
            await ctx.warn("The booster role module is not enabled in this guild.")
            return False

    return commands.check(predicate)

BUTTON_STYLES = {
    "primary": 1,
    "blurple": 1,
    "secondary": 2,
    "grey": 2,
    "gray": 2,
    "success": 3,
    "green": 3,
    "danger": 4,
    "red": 4,
}

class ButtonRoleButton(ui.Button):
    def __init__(self, cog, row):
        super().__init__(
            style=ButtonStyle(row["style"]),
            label=row["label"],
            emoji=discord.PartialEmoji.from_str(row["emoji"]) if row["emoji"] else None,
            custom_id=f"bore:buttonrole:{row['message_id']}:{row['role_id']}",
        )
        self.cog = cog

    async def callback(self, interaction: Interaction):
        await self.cog._handle_button_role(interaction, self)


class ButtonRoleView(View):
    def __init__(self, cog, rows):
        super().__init__(timeout=None)
        for row in rows:
            self.add_item(ButtonRoleButton(cog, row))

class Server(PingOnJoinMixin, WebhookMixin, FilterMixin, LogsMixin, CogMeta):
    valid_perms = set(Permissions.VALID_FLAGS)

    @Cog.listener()
    async def on_guild_role_delete(self, role: discord.Role):
        await self.bot.pool.execute("DELETE FROM br_award WHERE role_id = $1", role.id)

    @Cog.listener()
    async def on_member_update(self, before: discord.Member, after: discord.Member):
        booster_role = before.guild.premium_subscriber_role
        if booster_role is None:
            return

        gained = booster_role not in before.roles and booster_role in after.roles
        lost = booster_role in before.roles and booster_role not in after.roles

        if not (gained or lost):
            return

        rows = await self.bot.pool.fetch(
            "SELECT role_id FROM br_award WHERE guild_id = $1", before.guild.id
        )
        roles = [
            role
            for role in (after.guild.get_role(row["role_id"]) for row in rows)
            if role is not None and role.is_assignable()
        ]
        if not roles:
            return

        if gained:
            await asyncio.gather(
                *[after.add_roles(role, reason="Booster role created") for role in roles]
            )
        else:
            await asyncio.gather(
                *[
                    after.remove_roles(
                        role, reason="Removed booster role from this member."
                    )
                    for role in roles
                ]
            )

    @group(
        name="welcome",
        aliases=["welc", "welcomer", "wlc"],
        invoke_without_command=True,
        description="Configure the welcome module",
    )
    @has_permissions(manage_messages=True)
    async def welcome(self, ctx: Context):
        return await ctx.send_help(ctx.command)

    @welcome.command(
        name="add", aliases=["create", "set"], description="Add a welcome message"
    )
    @has_permissions(manage_messages=True)
    async def welcome_add(
        self, ctx: Context, channel: discord.TextChannel, *, message: str
    ):  # type: ignore

        processed_message = EmbedBuilder.embed_replacement(ctx.author, message)  # type: ignore
        content, embed, view = await EmbedBuilder.to_object(processed_message)

        check = await self.bot.pool.fetchrow(
            """
            SELECT * FROM welcome WHERE channel_id = $1
            """,
            channel.id,
        )
        if check:
            await self.bot.pool.execute(
                """
                UPDATE welcome
                SET message = $1
                WHERE channel_id = $2
                """,
                message,
                channel.id,
            )
            await ctx.approve(f"Edited {channel.mention}'s welcome message to:")
            if content or embed:
                return await ctx.send(content=content, embed=embed, view=view)  # type: ignore
            else:
                return await ctx.send(content=processed_message)

        if ctx.guild:
            await self.bot.pool.execute(
                """
                INSERT INTO welcome
                VALUES ($1, $2, $3)
                """,
                ctx.guild.id,
                channel.id,
                message,
            )
            await ctx.approve(f"Added a welcome message in {channel.mention}.")
            if content or embed:
                return await ctx.send(content=content, embed=embed, view=view)  # type: ignore
            else:
                return await ctx.send(content=processed_message)

    @welcome.command(
        name="remove", aliases=["delete", "del"], description="Remove a welcome message"
    )
    @has_permissions(manage_messages=True)
    async def welcome_remove(self, ctx: Context, *, channel: discord.TextChannel):
        if ctx.guild:
            data = await self.bot.pool.fetchrow(
                "SELECT * FROM welcome WHERE guild_id = $1 AND channel_id = $2",
                ctx.guild.id,
                channel.id,
            )

            if data:
                message = data["message"]

                await self.bot.pool.execute(
                    """
                    DELETE FROM welcome
                    WHERE guild_id = $1 AND channel_id = $2
                    """,
                    ctx.guild.id,
                    channel.id,
                )
                await ctx.approve(
                    f"Removed the **welcome settings** from {channel.mention}!"
                )
            else:
                return await ctx.warn(
                    f"There are no **welcome settings** saved for {channel.mention}."
                )

    @welcome.command(
        name="view", aliases=["test"], description="Test a welcome message"
    )
    @has_permissions(manage_messages=True)
    async def welcome_test(self, ctx: Context, channel: discord.TextChannel):
        res = await self.bot.pool.fetchrow(
            "SELECT * from welcome WHERE guild_id = $1 AND channel_id = $2",
            ctx.guild.id,
            channel.id,  # type: ignore
        )

        if res:
            channel_id = res["channel_id"]
            channel = ctx.guild.get_channel(channel_id)  # type: ignore

            if channel is None:
                return

            message = res["message"]
            processed_message = EmbedBuilder.embed_replacement(ctx.author, message)  # type: ignore
            content, embed, view = await EmbedBuilder.to_object(processed_message)

            if content or embed:
                await channel.send(content=content, embed=embed, view=view)  # type: ignore
            else:
                await channel.send(content=processed_message)

        else:
            return

    @welcome.command(
        name="list", description="Show a list of channels with a welcome message."
    )
    @has_permissions(manage_messages=True)
    async def welcome_list(self, ctx: Context):
        if ctx.guild:
            res = await self.bot.pool.fetch(
                """
                SELECT channel_id, message FROM welcome WHERE guild_id = $1
                """,
                ctx.guild.id,
            )

            if not res:
                return await ctx.warn(
                    "There are no welcome messages set up in this guild."
                )

            entries = [
                f"`{i}` {self.bot.get_channel(entry['channel_id']).mention if self.bot.get_channel(entry['channel_id']) else 'Channel ID: ' + str(entry['channel_id'])} (`{entry['channel_id']}`)"  # type: ignore
                for i, entry in enumerate(res, start=1)
            ]

            embeds = []
            embed = discord.Embed(
                color=COLORS.neutral, title="Welcome channels", description=""
            )

            count = 0
            for entry in entries:
                embed.description += f"{entry}\n"  # type: ignore
                count += 1

                if count == 5:
                    embed.set_footer(
                        text=f"Page {len(embeds) + 1}/{(len(entries) + 4) // 5} (entries: {len(entries)})"
                    )
                    embed.set_author(
                        name=ctx.author.display_name,
                        icon_url=ctx.author.display_avatar.url,
                    )
                    embeds.append(embed)
                    embed = discord.Embed(
                        color=COLORS.neutral, title=f"Welcome channels", description=""
                    )
                    count = 0

            if count > 0:
                embed.set_footer(
                    text=f"Page {len(embeds) + 1}/{(len(entries) + 4) // 5} ({len(entries)} entries)"
                )
                embed.set_author(
                    name=ctx.author.display_name, icon_url=ctx.author.display_avatar.url
                )
                embeds.append(embed)

            if len(embeds) > 1:
                await ctx.paginate(embeds)
            else:
                await ctx.send(embed=embeds[0])

    @group(
        name="prefix",
        invoke_without_command=True,
        description="See the prefix in the server",
    )
    async def prefix(self, ctx: Context):
        prefix = (
            await self.bot.pool.fetchval(
                "SELECT prefix FROM prefix WHERE guild_id = $1", ctx.message.guild.id
            )
            or ","
        )
        return await ctx.embed(
            description=f"{ctx.author.mention}: **Guild prefix:** `{prefix}`"
        )

    @prefix.command(name="add", aliases=["set"], description="Change the prefix")
    @has_permissions(manage_messages=True)
    async def prefix_add(self, ctx: Context, *, prefix: str):
        await self.bot.pool.execute(
            "INSERT INTO prefix VALUES ($1, $2) ON CONFLICT (guild_id) DO UPDATE SET prefix = $2",
            ctx.guild.id,
            str(prefix),
        )
        self.bot.prefix_cache[ctx.guild.id] = str(prefix)
        return await ctx.approve(f"**Server prefix** updated to: `{prefix}`")

    @prefix.command(
        name="remove", aliases=["reset"], description="Reset the prefix back to default"
    )
    @has_permissions(manage_messages=True)
    async def prefix_remove(self, ctx: Context):
        await self.bot.pool.execute(
            "DELETE FROM prefix WHERE guild_id = $1", ctx.guild.id
        )
        self.bot.prefix_cache.pop(ctx.guild.id, None)
        return await ctx.approve(f"**Server prefix** updated to: `,`")

    @group(
        name="alias",
        aliases=["shortcut"],
        invoke_without_command=True,
        description="Configure aliases",
    )
    @has_permissions(manage_guild=True)
    async def alias(self, ctx: Context):
        return await ctx.send_help(ctx.command)

    @alias.command(name="add", description="Add a custom alias")
    @has_permissions(manage_guild=True)
    async def alias_add(self, ctx: Context, alias: str, *, command: str):
        alias = alias.lower().replace(" ", "")

        if self.bot.get_command(alias):
            return await ctx.warn(f"`{alias}` is a **registered command**!")

        found = compile(r"[a-zA-Z0-9 ]+").match(command)
        if not found:
            return await ctx.warn("That is not a valid **command name**.")

        _command = self.bot.get_command(found.group())
        if not _command:
            return await ctx.warn(f"`{found.group()}` is not a **command**.")

        if await self.bot.pool.fetchval(
            """
            SELECT 1 FROM aliases WHERE guild_id = $1 AND alias = $2
            """,
            ctx.guild.id,
            alias,
        ):
            return await ctx.warn(f"`{alias}` is already an **alias** in this server.")

        await self.bot.pool.execute(
            """
            INSERT INTO aliases (guild_id, alias, command)
            VALUES ($1, $2, $3)
            """,
            ctx.guild.id,
            alias,
            _command.qualified_name,
        )
        return await ctx.approve(
            f"Added **{alias}** for `{_command.qualified_name}`."
        )

    @alias.command(name="remove", aliases=["delete", "del"], description="Remove a custom alias")
    @has_permissions(manage_guild=True)
    async def alias_remove(self, ctx: Context, alias: str):
        alias = alias.lower().replace(" ", "")

        if not await self.bot.pool.fetchval(
            """
            SELECT * FROM aliases WHERE guild_id = $1 AND alias = $2
            """,
            ctx.guild.id,
            alias,
        ):
            return await ctx.warn(f"`{alias}` is not an existing **alias**.")

        await self.bot.pool.execute(
            """
            DELETE FROM aliases WHERE guild_id = $1 AND alias = $2
            """,
            ctx.guild.id,
            alias,
        )
        return await ctx.approve(f"Removed **alias** `{alias}`")

    @alias.command(name="list", description="Get a list of your guild's custom aliases")
    async def alias_list(self, ctx: Context):
        rows = await self.bot.pool.fetch(
            """
        SELECT alias, command, invoke
        FROM aliases
        WHERE guild_id = $1
        """,
            ctx.guild.id,
        )

        if not rows:
            return await ctx.warn("There are no **aliases** set up.")

        embeds = []
        entries = []
        count = 0

        for i, row in enumerate(rows, start=1):
            alias = row["alias"]
            command = row["command"]

            entries.append(f"`{i}` **{alias}** executes `{command}`")

        total_pages = (len(entries) + 9) // 10

        if not entries:
            return await ctx.warn("There are no valid aliases to display.")

        embed = discord.Embed(color=COLORS.neutral, title=f"", description="")
        embed.set_author(name=ctx.author.name, icon_url=ctx.author.display_avatar.url)
        embed.set_footer(
            text=f"Page {len(embeds) + 1}/{total_pages} ({len(entries)} entries)"
        )

        for entry in entries:
            embed.description += f"{entry}\n"  # type: ignore
            count += 1

            if count == 10:
                embeds.append(embed)
                embed = discord.Embed(
                    color=COLORS.neutral,
                    description="",
                    title=f"Aliases",
                )
                embed.set_footer(
                    text=f"Page {len(embeds) + 1}/{total_pages} ({len(entries)} entries)"
                )
                embed.set_author(
                    name=ctx.author.name, icon_url=ctx.author.display_avatar.url
                )
                count = 0

        if count > 0:
            embeds.append(embed)

        if len(embeds) > 1:
            await ctx.paginate(embeds)
        elif embeds:
            await ctx.send(embed=embeds[0])

    @group(
        name="autorole",
        aliases=["ar"],
        invoke_without_command=True,
        description="Configure autorole",
    )
    @has_permissions(manage_roles=True)
    async def autorole(self, ctx: Context):
        return await ctx.send_help(ctx.command)

    @autorole.command(name="add", aliases=["create"], description="Add an autorole")
    @has_permissions(manage_roles=True)
    async def autorole_add(self, ctx: Context, *, role: Role):
        if await self.bot.pool.fetchval(
            """
            SELECT *
            FROM autorole
            WHERE guild_id = $1 AND role_id = $2
            """,
            ctx.guild.id,
            role.id,
        ):
            return await ctx.warn(f"{role.mention} is already an **auto role**.")

        await self.bot.pool.execute(
            """
            INSERT INTO autorole (guild_id, role_id)
            VALUES ($1, $2)
            """,
            ctx.guild.id,
            role.id,
        )
        return await ctx.approve(
            f"{role.mention} will now be assigned to **new members**."
        )

    @autorole.command(
        name="remove", aliases=["delete", "del"], description="Remove an autorole"
    )
    @has_permissions(manage_roles=True)
    async def autorole_remove(self, ctx: Context, *, role: Role):
        if not await self.bot.pool.fetchval(
            """
            SELECT *
            FROM autorole
            WHERE guild_id = $1 AND role_id = $2
            """,
            ctx.guild.id,
            role.id,
        ):
            return await ctx.warn(f"{role.mention} is not an **auto role**.")

        await self.bot.pool.execute(
            """
            DELETE FROM autorole
            WHERE guild_id = $1 AND role_id = $2
            """,
            ctx.guild.id,
            role.id,
        )
        return await ctx.approve(
            f"{role.mention} will no longer be assigned to **new members**."
        )

    @autorole.command(name="list", description="See a list of autoroles in the guild")
    @has_permissions(manage_roles=True)
    async def autorole_list(self, ctx: Context):
        rows = await self.bot.pool.fetch(
            """
            SELECT role_id
            FROM autorole
            WHERE guild_id = $1
            """,
            ctx.guild.id,
        )

        role_ids = [row["role_id"] for row in rows]
        roles = [ctx.guild.get_role(role_id) for role_id in role_ids]

        embeds = []
        entries = []
        count = 0

        if not roles:
            return await ctx.warn("There are no **auto roles** set up.")

        for i, role in enumerate(roles, start=1):
            if role:
                entries.append(f"`{i}`  **{role.mention}**")

        if not entries:
            return await ctx.warn("There are no valid roles to display.")

        embed = discord.Embed(
            color=COLORS.neutral, title=f"Autoroles ({len(entries)})", description=""
        )

        for entry in entries:
            embed.description += f"{entry}\n"  # type: ignore
            count += 1

            if count == 10:
                embeds.append(embed)
                embed = discord.Embed(
                    color=COLORS.neutral,
                    description="",
                    title=f"Autoroles ({len(entries)})",
                )
                count = 0

        if count > 0:
            embeds.append(embed)

        if len(embeds) > 1:
            await ctx.paginate(embeds)
        elif embeds:
            await ctx.send(embed=embeds[0])

    @Cog.listener("on_member_join")
    async def autorole_listener(self, member: Member):
        role_ids = await self.bot.pool.fetch(
            """
        SELECT role_id
        FROM autorole
        WHERE guild_id = $1
        """,
            member.guild.id,
        )

        if role_ids:
            for row in role_ids:
                role_id = row["role_id"]
                role = member.guild.get_role(role_id)

                if role and role not in member.roles:
                    try:
                        await member.add_roles(role)
                    except Exception:
                        pass

    @Cog.listener("on_member_join")
    async def welcome_listener(self, member: discord.Member):
        res = await self.bot.pool.fetch(
            "SELECT * FROM welcome WHERE guild_id = $1", member.guild.id
        )
        for result in res:
            channel = self.bot.get_channel(result["channel_id"])
            if channel:
                processed_message = EmbedBuilder.embed_replacement(
                    member, result["message"]
                )  # type: ignore
                content, embed, view = await EmbedBuilder.to_object(processed_message)
                if content or embed:
                    await channel.send(content=content, embed=embed, view=view)  # type: ignore
                else:
                    await channel.send(content=processed_message)  # type: ignore
                await asyncio.sleep(0.4)

    @group(
        name="stickymessage",
        aliases=["sticky", "sm"],
        description="Set up a sticky message in one or multiple channels",
        invoke_without_command=True,
    )
    @has_permissions(manage_guild=True)
    async def stickymessage(self, ctx: Context):
        return await ctx.send_help(ctx.command)

    @stickymessage.command(name="add", description="Add a sticky message to a channel")
    @has_permissions(manage_guild=True)
    async def stickymessage_add(
        self, ctx: Context, channel: TextChannel, *, message: str
    ):
        if await self.bot.pool.fetchval(
            """
            SELECT channel_id FROM sticky_messages WHERE guild_id = $1 AND channel_id = $2
            """,
            ctx.guild.id,
            channel.id,
        ):
            return await ctx.warn(
                f"{channel.mention} already has a **sticky message**. Remove it first, then try again."
            )

        processed_message = EmbedBuilder.embed_replacement(ctx.author, message)  # type: ignore
        content, embed, view = await EmbedBuilder.to_object(processed_message)

        # The dispatcher manages this message, so it has to live in the sticky channel.
        try:
            if content or embed:
                _message = await channel.send(content=content, embed=embed, view=view)  # type: ignore
            else:
                _message = await channel.send(content=processed_message)
        except discord.HTTPException:
            return await ctx.warn(
                f"I can't send in {channel.mention}, so no **sticky message** was saved."
            )

        row = await self.bot.pool.fetchrow(
            """
            INSERT INTO sticky_messages (guild_id, channel_id, message, message_id)
            VALUES ($1, $2, $3, $4)
            RETURNING *
            """,
            ctx.guild.id,
            channel.id,
            str(message),
            _message.id,
        )
        self.bot.sticky_cache[(ctx.guild.id, channel.id)] = dict(row)
        return await ctx.approve(f"**Sticky message** set for {channel.mention}.")

    @stickymessage.command(
        name="remove",
        aliases=["delete", "del"],
        description="Remove a sticky message from a channel",
    )
    @has_permissions(manage_guild=True)
    async def stickymessage_remove(self, ctx: Context, channel: TextChannel):
        message = await self.bot.pool.fetchval(
            """
        SELECT message FROM sticky_messages WHERE guild_id = $1 AND channel_id = $2
        """,
            ctx.guild.id,
            channel.id,
        )

        if not message:
            return await ctx.warn(
                f"No **sticky messages** found for {channel.mention}."
            )

        await self.bot.pool.execute(
            """
            DELETE FROM sticky_messages
            WHERE guild_id = $1 AND channel_id = $2
            """,
            ctx.guild.id,
            channel.id,
        )
        self.bot.sticky_cache.pop((ctx.guild.id, channel.id), None)
        return await ctx.approve(
            f"Removed the **sticky message** for {channel.mention}"
        )

    @Cog.listener("on_message")
    async def dispatch_stickymessage(self, message: discord.Message):
        if message.author.bot or message.guild is None:
            return
        key = (message.guild.id, message.channel.id)
        if key not in self.bot.sticky_cache:
            return

        # Serialize per channel, otherwise two messages posted at once both
        # manage the same sticky id and leave two stickies behind.
        async with self._sticky_locks.setdefault(message.channel.id, asyncio.Lock()):
            data = self.bot.sticky_cache.get(key)
            if not data:
                return

            try:
                old = await message.channel.fetch_message(data["message_id"])
            except discord.NotFound:
                old = None
            if old:
                try:
                    await old.delete()
                except discord.HTTPException:
                    pass

            processed_message = EmbedBuilder.embed_replacement(message.author, data["message"])  # type: ignore
            content, embed, view = await EmbedBuilder.to_object(processed_message)

            if content or embed:
                new_message = await message.channel.send(content=content, embed=embed, view=view)  # type: ignore
            else:
                new_message = await message.channel.send(content=processed_message)  # type: ignore

            await self.bot.pool.execute(
                "UPDATE sticky_messages SET message_id = $3 WHERE guild_id = $1 AND channel_id = $2",
                message.guild.id,
                message.channel.id,
                new_message.id,
            )
            data["message_id"] = new_message.id

    @group(
        name="boosts",
        aliases=["boost"],
        description="Set up boost messages in one or multiple channels",
        invoke_without_command=True,
    )
    @has_permissions(manage_messages=True)
    async def boosts(self, ctx: Context):
        return await ctx.send_help(ctx.command)

    @boosts.command(name="add", description="Add a boost message to a channel")
    @has_permissions(manage_messages=True)
    async def boosts_add(self, ctx: Context, channel: TextChannel, *, message: str):
        processed_message = EmbedBuilder.embed_replacement(ctx.author, message)  # type: ignore
        content, embed, view = await EmbedBuilder.to_object(processed_message)

        check = await self.bot.pool.fetchrow(
            """
            SELECT * FROM boost WHERE channel_id = $1
            """,
            channel.id,
        )
        if check:
            await self.bot.pool.execute(
                """
                UPDATE boost
                SET message = $1
                WHERE channel_id = $2
                """,
                message,
                channel.id,
            )
            await ctx.approve(f"Edited {channel.mention}'s boost message to:")
            if content or embed:
                return await ctx.send(content=content, embed=embed, view=view)  # type: ignore
            else:
                return await ctx.send(content=processed_message)

        if ctx.guild:
            await self.bot.pool.execute(
                """
                    INSERT INTO boost
                    VALUES ($1, $2, $3)
                    """,
                ctx.guild.id,
                channel.id,
                message,
            )
            await ctx.approve(f"Added a boost message in {channel.mention}.")
            if content or embed:
                return await ctx.send(content=content, embed=embed, view=view)  # type: ignore
            else:
                return await ctx.send(content=processed_message)

    @boosts.command(
        name="remove",
        aliases=["delete", "del"],
        description="Remove a boost message from a channel",
    )
    @has_permissions(manage_messages=True)
    async def boosts_remove(self, ctx: Context, *, channel: discord.TextChannel):
        if ctx.guild:
            data = await self.bot.pool.fetchrow(
                "SELECT * FROM boost WHERE guild_id = $1 AND channel_id = $2",
                ctx.guild.id,
                channel.id,
            )

            if data:
                message = data["message"]

                await self.bot.pool.execute(
                    """
                    DELETE FROM boost
                    WHERE guild_id = $1 AND channel_id = $2
                    """,
                    ctx.guild.id,
                    channel.id,
                )
                await ctx.approve(
                    f"Removed the **boost settings** from {channel.mention}!"
                )
            else:
                return await ctx.warn(
                    f"There are no **boost settings** saved for {channel.mention}."
                )

    @boosts.command(
        name="view", aliases=["test"], description="View a boost message for a channel"
    )
    @has_permissions(manage_messages=True)
    async def boosts_view(self, ctx: Context, channel: discord.TextChannel):
        res = await self.bot.pool.fetchrow(
            "SELECT * from boost WHERE guild_id = $1 AND channel_id = $2",
            ctx.guild.id,
            channel.id,  # type: ignore
        )

        if res:
            channel_id = res["channel_id"]
            channel = ctx.guild.get_channel(channel_id)  # type: ignore

            if channel is None:
                return

            message = res["message"]
            processed_message = EmbedBuilder.embed_replacement(ctx.author, message)  # type: ignore
            content, embed, view = await EmbedBuilder.to_object(processed_message)

            if content or embed:
                await channel.send(content=content, embed=embed, view=view)  # type: ignore
            else:
                await channel.send(content=processed_message)
            await ctx.message.add_reaction("✅")

        else:
            return

    @boosts.command(
        name="list", description="Show a list of channels with a boost message."
    )
    @has_permissions(manage_messages=True)
    async def boosts_list(self, ctx: Context):
        if ctx.guild:
            res = await self.bot.pool.fetch(
                """
                SELECT channel_id, message FROM boost WHERE guild_id = $1
                """,
                ctx.guild.id,
            )

            if not res:
                return await ctx.warn(
                    "There are no **boost messages** set up in this guild."
                )

            entries = [
                f"`{i}` {self.bot.get_channel(entry['channel_id']).mention if self.bot.get_channel(entry['channel_id']) else 'Channel ID: ' + str(entry['channel_id'])} (`{entry['channel_id']}`)"  # type: ignore
                for i, entry in enumerate(res, start=1)
            ]

            embeds = []
            embed = discord.Embed(
                color=COLORS.neutral, title="Boost channels", description=""
            )

            count = 0
            for entry in entries:
                embed.description += f"{entry}\n"  # type: ignore
                count += 1

                if count == 5:
                    embed.set_footer(
                        text=f"Page {len(embeds) + 1}/{(len(entries) + 4) // 5} (entries: {len(entries)})"
                    )
                    embed.set_author(
                        name=ctx.author.display_name,
                        icon_url=ctx.author.display_avatar.url,
                    )
                    embeds.append(embed)
                    embed = discord.Embed(
                        color=COLORS.neutral, title=f"Boost channels", description=""
                    )
                    count = 0

            if count > 0:
                embed.set_footer(
                    text=f"Page {len(embeds) + 1}/{(len(entries) + 4) // 5} ({len(entries)} entries)"
                )
                embed.set_author(
                    name=ctx.author.display_name, icon_url=ctx.author.display_avatar.url
                )
                embeds.append(embed)

            if len(embeds) > 1:
                await ctx.paginate(embeds)
            else:
                await ctx.send(embed=embeds[0])

    @Cog.listener("on_message")
    async def dispatch_boosts(self, message: Message):
        if message.guild is None:
            return
        if "MessageType.premium_guild" in str(message.type):
            data = await self.bot.pool.fetch(
                """
                SELECT * FROM boost WHERE guild_id = $1
                """,
                message.guild.id,
            )
            for result in data:
                channel = self.bot.get_channel(result["channel_id"])
                if channel:
                    processed_message = EmbedBuilder.embed_replacement(
                        message.author, result["message"]
                    )  # type: ignore
                    content, embed, view = await EmbedBuilder.to_object(
                        processed_message
                    )
                    if content or embed:
                        await channel.send(content=content, embed=embed, view=view)  # type: ignore
                    else:
                        await channel.send(content=processed_message)  # type: ignore
                    await asyncio.sleep(0.4)

    @group(name = "autoresponder", aliases = ["autorespond", "autoresponse", "arp"], description = "Set up automatic replies to messages matching a trigger", invoke_without_command = True)
    @has_permissions(manage_messages = True)
    async def autoresponder(self, ctx: Context):
        return await ctx.send_help(ctx.command)

    @autoresponder.command(name = "add", description = "Add an autoresponder")
    @has_permissions(manage_messages = True)
    async def autoresponder_add(self, ctx: Context, *, args: str):
        split_args = args.split()

        if len(split_args) < 2:
            return await ctx.warn(
                "Invalid syntax! Use: `,autoresponder add <trigger> <response> --flags`"
            )

        trigger = split_args[0]
        response = split_args[1]
        flags = split_args[2:]

        not_strict = False
        self_destruct = False
        self_destruct_time = 0
        delete_trigger = False
        reply = False

        i = 0
        while i < len(flags):
            flag = flags[i]
            if flag == "--not_strict":
                not_strict = True
            elif flag == "--self_destruct":
                try:
                    self_destruct_time = int(flags[i + 1])
                    self_destruct = True
                    i += 1
                except (IndexError, ValueError):
                    return await ctx.warn("Invalid value for `--self_destruct`. Use: `--self_destruct <Seconds>`")
            elif flag == "--delete_trigger":
                delete_trigger = True
            elif flag == "--reply":
                reply = True
            else:
                return await ctx.warn(f"Unknown flag: `{flag}`. Use `--not_strict`, `--self_destruct`, `--delete_trigger`, or `--reply`.")
            i += 1

        res = await self.bot.pool.fetchrow(
            "SELECT * FROM autoresponders WHERE guild_id = $1 AND trigger = $2",
            ctx.guild.id,
            trigger,
        )

        if res:
            return await ctx.warn(f"An autoresponder with the trigger `{trigger}` already exists.")

        row = await self.bot.pool.fetchrow(
            "INSERT INTO autoresponders (guild_id, trigger, response, not_strict, self_destruct, self_destruct_time ,delete_trigger, reply) VALUES ($1, $2, $3, $4, $5, $6, $7, $8) RETURNING *",
            ctx.guild.id,
            trigger,
            response,
            not_strict,
            self_destruct,
            self_destruct_time,
            delete_trigger,
            reply,
        )
        self.bot.autoresponder_cache[(ctx.guild.id, trigger)] = dict(row)

        return await ctx.approve(
            f"Added new autoresponder with trigger `{trigger}` and response `{response}`. {'(Not Strict)' if not_strict else '(Strict match)'} {'(Delete)' if delete_trigger else ''} {'(Reply)' if reply else ''}"
            f"{f' This **autoresponder** will self-destruct in **{self_destruct_time}** seconds' if self_destruct else ''}"
        )

    @Cog.listener("on_message")
    async def dispatch_autoresponder(self, message: Message):
        if message.author.bot or message.guild is None or not message.content:
            return

        res = self.bot.autoresponder_cache.get(
            (message.guild.id, message.content.split()[0])
        )

        if not res:
            return

        response = res["response"]
        not_strict = res["not_strict"]
        self_destruct = res["self_destruct"]
        destruct =res["self_destruct_time"] if res["self_destruct_time"] else 0
        delete_trigger = res["delete_trigger"]
        reply = res["reply"]

        if not not_strict and message.content != res["trigger"]:
            return

        sent_msg = None
        if reply:
            sent_msg = await message.reply(response)
        else:
            sent_msg = await message.channel.send(response)

        if delete_trigger:
            await message.delete()

        if self_destruct and sent_msg and destruct > 0:
            await asyncio.sleep(int(destruct * 1))
            await sent_msg.delete()

    @autoresponder.command(name = "delete", aliases = ["remove", "del"], description = "Delete an autoresponder")
    @has_permissions(manage_messages = True)
    async def autoresponder_delete(self, ctx: Context, *, trigger: str):
        res = await self.bot.pool.fetchrow(
        "SELECT * FROM autoresponders WHERE guild_id = $1 AND trigger = $2",
        ctx.guild.id,
        trigger,
    )

        if not res:
            return await ctx.warn(f"No **autoresponder** found with the trigger `{trigger}`.")

        await self.bot.pool.execute(
            "DELETE FROM autoresponders WHERE guild_id = $1 AND trigger = $2",
            ctx.guild.id,
            trigger,
        )
        self.bot.autoresponder_cache.pop((ctx.guild.id, trigger), None)

        await ctx.approve(f"Deleted the **autoresponder** with trigger `{trigger}`.")


    @autoresponder.command(name="list", description="Show a list of autoresponders in this server.")
    @has_permissions(manage_messages=True)
    async def autoresponder_list(self, ctx: Context):
        if ctx.guild:
            res = await self.bot.pool.fetch(
                """
                SELECT trigger, response, not_strict, self_destruct, self_destruct_time, delete_trigger, reply
                FROM autoresponders
                WHERE guild_id = $1
                """,
                ctx.guild.id,
            )

            if not res:
                return await ctx.warn("There are no autoresponders set up in this guild.")

            entries = [
                f"`{i}` **{entry['trigger']}** (sd: {entry['self_destruct_time'] if entry['self_destruct'] else 'None'}, "
                f"strict: {'yes' if entry['not_strict'] else 'no, '}"
                f"reply: {'yes' if entry['reply'] else 'no'})"
                for i, entry in enumerate(res, start=1)
            ]

            embeds = []
            embed = discord.Embed(
                color=COLORS.neutral, title="Autoresponders", description=""
            )

            count = 0
            for entry in entries:
                embed.description += f"{entry}\n"
                count += 1

                if count == 5:
                    embed.set_footer(
                        text=f"Page {len(embeds) + 1}/{(len(entries) + 4) // 5} (Entries: {len(entries)})"
                    )
                    embed.set_author(
                        name=ctx.author.display_name, icon_url=ctx.author.display_avatar.url
                    )
                    embeds.append(embed)
                    embed = discord.Embed(
                        color=COLORS.neutral, title="Autoresponders", description=""
                    )
                    count = 0

            if count > 0:
                embed.set_footer(
                    text=f"Page {len(embeds) + 1}/{(len(entries) + 4) // 5} (Entries: {len(entries)})"
                )
                embed.set_author(
                    name=ctx.author.display_name, icon_url=ctx.author.display_avatar.url
                )
                embeds.append(embed)

            if len(embeds) > 1:
                await ctx.paginate(embeds)
            else:
                await ctx.send(embed=embeds[0])

    @group(
        name="boosterrole",
        aliases=["br"],
        description="Configure boosterroles in your guild.",
        invoke_without_command=True,
    )
    async def boosterrole(self, ctx: Context):
        return await ctx.send_help(ctx.command)

    @boosterrole.command(
        name="setup",
        aliases=["enable"],
        description="Enable the booster role module in your guild.",
    )
    @commands.has_permissions(manage_guild=True)
    async def boosterrole_setup(self, ctx: Context):
        if await self.bot.pool.fetchrow(
            "SELECT * FROM booster_module WHERE guild_id = $1", ctx.guild.id
        ):
            return await ctx.warn(
                "The booster role module is already enabled in this guild."
            )

        premium_role = ctx.guild.premium_subscriber_role
        if premium_role is None:
            premium_role = ctx.guild.default_role

        await self.bot.pool.execute(
            "INSERT INTO booster_module (guild_id, base) VALUES ($1, $2)",
            ctx.guild.id,
            premium_role.id,
        )
        return await ctx.approve(f"The booster role module has been enabled.")

    @boosterrole.command(
        name="disable", description="Disable the booster role module in your guild."
    )
    @commands.has_permissions(manage_guild=True)
    async def boosterrole_disable(self, ctx: Context):
        await self.bot.pool.execute(
            "DELETE FROM booster_module WHERE guild_id = $1", ctx.guild.id
        )
        await self.bot.pool.execute(
            "DELETE FROM booster_roles WHERE guild_id = $1", ctx.guild.id
        )
        return await ctx.approve(f"Disabled the booster role module.")

    @boosterrole.command(name="base", description="Set the base for the booster role.")
    @commands.has_permissions(manage_guild=True)
    async def boosterrole_base(self, ctx: Context, *, role: discord.Role = None):
        check = await self.bot.pool.fetchrow(
            "SELECT base FROM booster_module WHERE guild_id = $1", ctx.guild.id
        )
        if role is None:
            if check is None:
                return await ctx.warn(f"The booster role base role isn't set.")

            await self.bot.pool.execute(
                "UPDATE booster_module SET base = $1 WHERE guild_id = $2",
                None,
                ctx.guild.id,
            )
            return await ctx.approve(f"Removed the booster role base.")

        await self.bot.pool.execute(
            "UPDATE booster_module SET base = $1 WHERE guild_id = $2",
            role.id,
            ctx.guild.id,
        )
        return await ctx.approve(f"Set the booster role base to: {role.mention}")

    @boosterrole.command(name="create", description="Create your booster role.")
    @br_enabled()
    async def boosterrole_create(self, ctx: Context, *, name: str = None):
        if not ctx.author.premium_since:
            return await ctx.warn(
                f"You need to boost this server in order to use this command."
            )
        check = await self.bot.pool.fetchrow(
            "SELECT base FROM booster_module WHERE guild_id = $1", ctx.guild.id
        )

        if not name:
            name = f"{ctx.author.name}'s role"

        if await self.bot.pool.fetchrow(
            "SELECT * FROM booster_roles WHERE guild_id = $1 AND user_id = $2",
            ctx.guild.id,
            ctx.author.id,
        ):
            return await ctx.warn("You already have a booster role.")

        base = ctx.guild.get_role(check["base"]) if check and check["base"] else None
        role = await ctx.guild.create_role(
            name=name, reason=f"{ctx.author} created their booster role."
        )
        await role.edit(position=base.position if base is not None else 1)
        await ctx.author.add_roles(role)
        await self.bot.pool.execute(
            "INSERT INTO booster_roles VALUES ($1,$2,$3)",
            ctx.guild.id,
            ctx.author.id,
            role.id,
        )
        return await ctx.approve("Booster role has been created.")

    @boosterrole.command(name="name", description="Rename your boosterrole.")
    @has_br_role()
    async def boosterrole_name(self, ctx: Context, *, name: str):

        if len(name) > 32:
            return await ctx.warn(
                "The booster role name can't be more than **32** characters long."
            )

        role = ctx.guild.get_role(
            await self.bot.pool.fetchval(
                "SELECT role_id FROM booster_roles WHERE guild_id = $1 AND user_id = $2",
                ctx.guild.id,
                ctx.author.id,
            )
        )
        if not role:
            return await ctx.warn(
                f"You don't have a booster role setup. Use `{ctx.clean_prefix}br create` to create one."
            )

        await role.edit(
            name=name, reason=f"{ctx.author.name} edited their booster role."
        )
        return await ctx.approve(f"Renamed your booster role to **{name}**")

    @boosterrole.command(
        name="colour", aliases=["color"], description="Set your booster role's color."
    )
    @has_br_role()
    async def boosterrole_colour(self, ctx: Context, *, color: str):
        if color.startswith("#"):
            color = color[1:]

        try:
            discord_color = discord.Color(int(color, 16))
        except ValueError:
            return await ctx.deny(
                "You need to enter a valid hex code. Example: #47C1BC"
            )

        role = ctx.guild.get_role(
            await self.bot.pool.fetchval(
                "SELECT role_id FROM booster_roles WHERE guild_id = $1 AND user_id = $2",
                ctx.guild.id,
                ctx.author.id,
            )
        )
        if not role:
            return await ctx.warn(
                f"You don't have a booster role setup. Use `{ctx.clean_prefix}br create` to create one."
            )

        await role.edit(
            color=discord_color, reason=f"{ctx.author} edited their booster role."
        )
        return await ctx.send(
            embed=discord.Embed(
                description=f"{EMOJIS.APPROVE} {ctx.author.mention}: Edited the role's color to {color}",
                color=discord_color,
            )
        )

    @boosterrole.command(name="icon", description="Set your booster role icon.")
    @has_br_role()
    @level2()
    async def boosterrole_icon(
        self, ctx: Context, *, icon: Union[discord.PartialEmoji, str]
    ):
        role = ctx.guild.get_role(
            await self.bot.pool.fetchval(
                "SELECT role_id FROM booster_roles WHERE guild_id = $1 AND user_id = $2",
                ctx.guild.id,
                ctx.author.id,
            )
        )
        if not role:
            return await ctx.warn(
                f"You don't have a booster role setup. Use `{ctx.clean_prefix}br create` to create one."
            )

        await role.edit(
            display_icon=(
                await icon.read() if isinstance(icon, discord.PartialEmoji) else icon
            ),
            reason=f"{ctx.author} edited their booster role",
        )
        return await ctx.approve(
            f"Booster role icon has been set to {icon.name if isinstance(icon, discord.PartialEmoji) else icon}"
        )

    @boosterrole.command(name="delete", description="Delete your booster role.")
    @has_br_role()
    async def boosterrole_delete(self, ctx: Context):
        role = ctx.guild.get_role(
            await self.bot.pool.fetchval(
                "SELECT role_id FROM booster_roles WHERE guild_id = $1 AND user_id = $2",
                ctx.guild.id,
                ctx.author.id,
            )
        )
        if not role:
            return await ctx.warn(
                f"You don't have a booster role setup. Use `{ctx.clean_prefix}br create` to create one."
            )

        await role.delete(reason=f"{ctx.author} deleted their booster role.")
        await self.bot.pool.execute(
            "DELETE FROM booster_roles WHERE guild_id = $1 AND user_id = $2",
            ctx.guild.id,
            ctx.author.id,
        )
        return await ctx.approve(f"Your booster role has been deleted.")

    @group(
        name="leaves",
        aliases=["bye", "leaver", "goodbye"],
        description="Configure the leave messages.",
        invoke_without_command=True,
    )
    @has_permissions(manage_messages=True)
    async def leaves(self, ctx: Context):
        return await ctx.send_help(ctx.command)

    @leaves.command(name="add", aliases=["set"], description="""Add a leave message to a channel.""")
    @has_permissions(manage_messages=True)
    async def leaves_add(self, ctx: Context, channel: TextChannel, *, message: str):

        query = "SELECT 1 FROM leave WHERE channel_id = $1"
        action = "Edited" if await self.bot.pool.fetchrow(query, channel.id) else "Set"

        await self.bot.pool.execute(
            """
            INSERT INTO leave (guild_id, channel_id, message)
            VALUES ($1, $2, $3)
            ON CONFLICT (guild_id, channel_id)
            DO UPDATE SET message = EXCLUDED.message
            """,
            ctx.guild.id,
            channel.id,
            message,
        )

        await ctx.approve(f"**{action}** {channel.mention}'s leave message to: ")

        await send_embed(ctx.channel, message, ctx.author)

    @leaves.command(name="remove", aliases=["delete", "del", "rm"], description= """Removes a channel's leave message""")
    @has_permissions(manage_messages=True)
    async def leave_remove(self, ctx: Context, *, channel: TextChannel):
        if await self.bot.pool.fetchrow(
            "SELECT * FROM leave WHERE guild_id = $1 AND channel_id = $2",
            ctx.guild.id,
            channel.id,
        ):
            await self.bot.pool.execute(
                "DELETE FROM leave WHERE guild_id = $1 AND channel_id = $2",
                ctx.guild.id,
                channel.id,
            )
            return await ctx.approve(
                f"**Removed** the leave configuration from {channel.mention}."
            )
        else:
            return await ctx.warn(f"No **leave messages** found in that channel.")

    @leaves.command(name="test", aliases=["view"], description="""Test a channel's leave message.""")
    @has_permissions(manage_messages=True)
    async def leaves_view(self, ctx: Context, channel: TextChannel = None):  # type: ignore
        if channel is None:
            channel = ctx.channel

        data = await self.bot.pool.fetch(
            "SELECT * FROM leave WHERE guild_id = $1", ctx.guild.id
        )

        for result in data:
            channel = self.bot.get_channel(result["channel_id"])  # type: ignore
            if channel:
                await send_embed(channel, result["message"], ctx.author)
                await ctx.message.add_reaction(f"{EMOJIS.APPROVE}")
                await asyncio.sleep(0.5)

    @leaves.command(name="list")
    @has_permissions(manage_messages=True)
    async def leaves_list(self, ctx: Context):
        """List all leave messages set in the guild."""

        rows = await self.bot.pool.fetch(
            "SELECT channel_id, message FROM leave WHERE guild_id=$1",
            ctx.guild.id,
        )

        if not rows:
            return await ctx.warn("No leave messages are set in this guild.")

        embed = Embed(title="Leave Messages", color=COLORS.neutral)
        for index, row in enumerate(rows, start=1):
            channel = ctx.guild.get_channel(row["channel_id"])
            embed.add_field(
                name=f"`{index}.` {channel.mention if channel else 'Unknown Channel'} (`{channel.id}`)",  # type: ignore
                value="",
                inline=False,
            )

        await ctx.send(embed=embed)

    @Cog.listener("on_member_remove")
    async def dispatch_leaves(self, member: Member):
        """Dispatches the leave messages."""
        data = await self.bot.pool.fetch(
            "SELECT * FROM leave WHERE guild_id = $1", member.guild.id
        )

        for result in data:
            channel = self.bot.get_channel(result["channel_id"])
            if channel:
                await send_embed(channel, result["message"], member)
                await asyncio.sleep(0.5)

    @group(
        name="fakeperms",
        aliases=["fp", "fakepermissions"],
        invoke_without_command=True,
        description="Manage fakeperms in your server.",
    )
    @guild_owner_only()
    async def fakeperms(self, ctx: Context):
        return await ctx.send_help(ctx.command)

    @fakeperms.command(name="add", aliases=["set"])
    @guild_owner_only()
    async def fakeperms_add(self, ctx: Context, role: Role, *, permission: str):
        """Add a fakeperm to a role"""
        permission = permission.lower().replace(" ", "_")
        if permission not in self.valid_perms:
            return await ctx.warn(
                f"`{permission}` is not a valid **permission**. Do `{ctx.clean_prefix}fakeperms perms` to view all valid permissions."
            )

        updated_perms = ",".join(
            set(
                (
                    await self.bot.pool.fetchval(
                        "SELECT permission FROM fake_permissions WHERE guild_id = $1 AND role_id = $2",
                        ctx.guild.id,
                        role.id,
                    )
                    or ""
                ).split(",")
            )
            | {permission}
        )

        await self.bot.pool.execute(
            """
            INSERT INTO fake_permissions (guild_id, role_id, permission)
            VALUES ($1, $2, $3)
            ON CONFLICT (guild_id, role_id)
            DO UPDATE SET permission = EXCLUDED.permission
            """,
            ctx.guild.id,
            role.id,
            updated_perms,
        )

        return await ctx.approve(
            f"`{permission}` has been **assigned** to {role.mention}"
        )

    @fakeperms.command(name="list")
    @guild_owner_only()
    async def fakeperms_list(self, ctx: Context, role: Role):
        """List all fake permissions for a role"""

        permissions = await self.bot.pool.fetchval(
            "SELECT permission FROM fake_permissions WHERE guild_id = $1 AND role_id = $2",
            ctx.guild.id,
            role.id,
        )

        if not permissions:
            return await ctx.warn(f"No fake permissions found for {role.mention}.")

        permissions = permissions.split(",")
        pages = [permissions[i : i + 10] for i in range(0, len(permissions), 10)]

        embeds = [
            Embed(
                color=COLORS.neutral,
                title=f"Fake Permissions for {role.name}",
                description="\n".join(
                    [f"{i+1}. {perm}" for i, perm in enumerate(page)]
                ),
            )
            .set_author(
                name=ctx.author.name,
                icon_url=ctx.author.display_avatar.url,
            )
            .set_footer(text=f"Page {i + 1}/{len(pages)}")
            for i, page in enumerate(pages)
        ]

        await ctx.paginate(embeds)

    @fakeperms.command(name="remove")
    @guild_owner_only()
    async def fakeperms_remove(self, ctx: Context, role: Role, *, permission: str):
        permission = permission.lower().replace(" ", "_")
        if permission not in self.valid_perms:
            return await ctx.warn(
                f"`{permission}` is not a valid **permission**. Do `{ctx.clean_prefix}fakeperms perms` to view all valid permissions."
            )

        current_perms = await self.bot.pool.fetchval(
            "SELECT permission FROM fake_permissions WHERE guild_id = $1 AND role_id = $2",
            ctx.guild.id,
            role.id,
        )

        if not current_perms or permission not in current_perms.split(","):
            return await ctx.warn(
                f"{role.mention} does not have `{permission}` permission."
            )

        updated_perms = ",".join(
            perm for perm in current_perms.split(",") if perm != permission
        )

        await self.bot.pool.execute(
            """
            INSERT INTO fake_permissions (guild_id, role_id, permission)
            VALUES ($1, $2, $3)
            ON CONFLICT (guild_id, role_id)
            DO UPDATE SET permission = EXCLUDED.permission
            """,
            ctx.guild.id,
            role.id,
            updated_perms,
        )

        return await ctx.approve(
            f"`{permission}` has been **removed** from {role.mention}"
        )

    @fakeperms.command(name="perms")
    @guild_owner_only()
    async def fakeperms_perms(self, ctx: Context):
        permissions = list(self.valid_perms)
        pages = [permissions[i : i + 15] for i in range(0, len(permissions), 15)]

        embeds = []
        current_number = 1

        for i, page in enumerate(pages):
            embed = (
                Embed(
                    color=COLORS.neutral,
                    title="Valid Permissions",
                    description="\n".join(
                        [f"{current_number + j}. {perm}" for j, perm in enumerate(page)]
                    ),
                )
                .set_author(
                    name=ctx.author.name,
                    icon_url=ctx.author.display_avatar.url,
                )
                .set_footer(text=f"Page {i + 1}/{len(pages)}")
            )
            embeds.append(embed)
            current_number += len(page)

        await ctx.paginate(embeds)

    async def _ensure_tables(self) -> None:
        # The project's schema loader runs on startup. CREATE IF NOT EXISTS also
        # makes this safe for installations that load the cog before schema updates.
        await self.bot.pool.execute("""
            CREATE TABLE IF NOT EXISTS honeypots (
                guild_id BIGINT NOT NULL,
                channel_id BIGINT NOT NULL,
                punishment TEXT NOT NULL,
                PRIMARY KEY (guild_id, channel_id),
                CHECK (punishment IN ('ban', 'softban', 'jail'))
            )
        """)
        await self.bot.pool.execute("""
            CREATE TABLE IF NOT EXISTS honeypot_settings (
                guild_id BIGINT PRIMARY KEY,
                staff_role_id BIGINT,
                log_channel_id BIGINT,
                jail_role_id BIGINT
            )
        """)
        # Keep existing deployments up to date without requiring a manual migration.
        await self.bot.pool.execute(
            "ALTER TABLE honeypot_settings ADD COLUMN IF NOT EXISTS jail_role_id BIGINT"
        )

    @group(name="honeypot", invoke_without_command=True,
           description="Set up a bait channel to catch spammers")
    @has_permissions(administrator=True)
    async def honeypot(self, ctx: Context):
        await ctx.send_help(ctx.command)

    @honeypot.command(name="add", description="Add a honeypot channel")
    @has_permissions(administrator=True)
    async def honeypot_add(
        self, ctx: Context, channel: discord.TextChannel, punishment: str
    ):
        await self._ensure_tables()
        punishment = punishment.lower()
        if punishment not in PUNISHMENTS:
            return await ctx.warn(
                "Invalid punishment. Choose **ban**, **softban**, or **jail**."
            )
        existing = await self.bot.pool.fetchval(
            "SELECT punishment FROM honeypots WHERE guild_id = $1 AND channel_id = $2",
            ctx.guild.id, channel.id,
        )
        await self.bot.pool.execute("""
            INSERT INTO honeypots (guild_id, channel_id, punishment)
            VALUES ($1, $2, $3)
            ON CONFLICT (guild_id, channel_id)
            DO UPDATE SET punishment = EXCLUDED.punishment
        """, ctx.guild.id, channel.id, punishment)
        self.bot.honeypot_cache[(ctx.guild.id, channel.id)] = punishment
        if existing:
            return await ctx.approve(
                f"{channel.mention} honeypot punishment updated to **{punishment}**."
            )
        return await ctx.approve(
            f"{channel.mention} is now a honeypot channel with **{punishment}** punishment."
        )

    @honeypot.command(name="list", description="List all honeypot channels")
    @has_permissions(administrator=True)
    async def honeypot_list(self, ctx: Context):
        await self._ensure_tables()
        rows = await self.bot.pool.fetch(
            "SELECT channel_id, punishment FROM honeypots WHERE guild_id = $1 ORDER BY channel_id",
            ctx.guild.id,
        )
        if not rows:
            return await ctx.warn("There are no honeypot channels configured.")
        lines = []
        for row in rows:
            channel = ctx.guild.get_channel(row["channel_id"])
            label = channel.mention if channel else f"Unknown channel (`{row['channel_id']}`)"
            lines.append(f"{label} — **{row['punishment']}**")
        embed = discord.Embed(
            title="Honeypot Channels",
            description="\n".join(lines),
            color=COLORS.neutral,
        )
        await ctx.send(embed=embed)

    @honeypot.command(name="remove", aliases=["delete", "del"],
                      description="Remove a honeypot channel")
    @has_permissions(administrator=True)
    async def honeypot_remove(self, ctx: Context, channel: discord.TextChannel):
        await self._ensure_tables()
        result = await self.bot.pool.execute(
            "DELETE FROM honeypots WHERE guild_id = $1 AND channel_id = $2",
            ctx.guild.id, channel.id,
        )
        if result == "DELETE 0":
            return await ctx.warn(f"{channel.mention} is not a configured honeypot.")
        self.bot.honeypot_cache.pop((ctx.guild.id, channel.id), None)
        return await ctx.approve(f"{channel.mention} has been removed from honeypots.")


    async def _set_setting(self, guild_id: int, column: str, value: int | None) -> None:
        if column not in {"staff_role_id", "log_channel_id", "jail_role_id"}:
            raise ValueError("Unsupported honeypot setting")
        await self._ensure_tables()
        await self.bot.pool.execute(
            f"INSERT INTO honeypot_settings (guild_id, {column}) VALUES ($1, $2) "
            f"ON CONFLICT (guild_id) DO UPDATE SET {column} = EXCLUDED.{column}",
            guild_id, value,
        )

    @honeypot.command(name="staffrole", description="Set or clear the honeypot staff exemption role")
    @has_permissions(administrator=True)
    async def honeypot_staffrole(self, ctx: Context, role: discord.Role = None):
        await self._set_setting(ctx.guild.id, "staff_role_id", role.id if role else None)
        if role:
            return await ctx.approve(f"Honeypot staff exemption role set to {role.mention}.")
        return await ctx.approve("Honeypot staff exemption role cleared.")

    @honeypot.command(name="logchannel", description="Set or clear the honeypot moderation log channel")
    @has_permissions(administrator=True)
    async def honeypot_logchannel(self, ctx: Context, channel: discord.TextChannel = None):
        await self._set_setting(ctx.guild.id, "log_channel_id", channel.id if channel else None)
        if channel:
            return await ctx.approve(f"Honeypot logs will be sent to {channel.mention}.")
        return await ctx.approve("Honeypot log channel cleared.")

    @honeypot.command(name="jailrole", description="Set or clear the role applied for the jail punishment")
    @has_permissions(administrator=True)
    async def honeypot_jailrole(self, ctx: Context, role: discord.Role = None):
        if role and role.is_default():
            return await ctx.warn("The @everyone role cannot be used as the jail role.")
        await self._set_setting(ctx.guild.id, "jail_role_id", role.id if role else None)
        if role:
            return await ctx.approve(f"Honeypot jail role set to {role.mention}.")
        return await ctx.approve("Honeypot jail role cleared.")

    @honeypot.command(name="settings", description="Show honeypot settings")
    @has_permissions(administrator=True)
    async def honeypot_settings(self, ctx: Context):
        await self._ensure_tables()
        settings = await self.bot.pool.fetchrow(
            "SELECT staff_role_id, log_channel_id, jail_role_id FROM honeypot_settings WHERE guild_id = $1",
            ctx.guild.id,
        )
        settings = settings or {}
        def role_label(role_id):
            role = ctx.guild.get_role(role_id) if role_id else None
            return role.mention if role else "Not configured"
        channel = ctx.guild.get_channel(settings.get("log_channel_id")) if settings.get("log_channel_id") else None
        embed = discord.Embed(title="Honeypot Settings", color=COLORS.neutral)
        embed.add_field(name="Staff exemption role", value=role_label(settings.get("staff_role_id")), inline=False)
        embed.add_field(name="Jail role", value=role_label(settings.get("jail_role_id")), inline=False)
        embed.add_field(name="Moderation log channel", value=channel.mention if channel else "Not configured", inline=False)
        await ctx.send(embed=embed)

    @Cog.listener("on_message")
    async def honeypot_message(self, message: discord.Message):
        if message.guild is None or message.author.bot:
            return
        # The schema is loaded by Bot.setup_hook before the bot begins receiving events.
        punishment = self.bot.honeypot_cache.get(
            (message.guild.id, message.channel.id)
        )
        if punishment is None:
            return
        member = message.author
        if not isinstance(member, discord.Member):
            return
        if member.guild_permissions.administrator:
            return

        settings = await self.bot.pool.fetchrow(
            "SELECT staff_role_id, log_channel_id, jail_role_id FROM honeypot_settings WHERE guild_id = $1",
            message.guild.id,
        )
        if settings and settings["staff_role_id"]:
            if any(role.id == settings["staff_role_id"] for role in member.roles):
                return

        reason = f"Honeypot: message sent in {message.channel} ({message.channel.id})"
        outcome = "completed"
        try:
            if punishment == "ban":
                await message.guild.ban(member, reason=reason, delete_message_seconds=0)
            elif punishment == "softban":
                await message.guild.ban(
                    member, reason=reason, delete_message_seconds=604800
                )
                await message.guild.unban(member, reason="Honeypot softban completed")
            elif punishment == "jail":
                jail_role_id = settings["jail_role_id"] if settings else None
                jail_role = message.guild.get_role(jail_role_id) if jail_role_id else None
                if jail_role is None:
                    outcome = "failed: configure a jail role with `honeypot jailrole @role`"
                elif jail_role >= message.guild.me.top_role:
                    outcome = "failed: the configured jail role is above or equal to the bot's highest role"
                else:
                    await member.add_roles(jail_role, reason=reason)
        except discord.Forbidden:
            outcome = "failed: missing permissions or role hierarchy"
        except discord.HTTPException as exc:
            outcome = f"failed: Discord API error ({exc.status})"

        if settings and settings["log_channel_id"]:
            log_channel = message.guild.get_channel(settings["log_channel_id"])
            if log_channel:
                embed = discord.Embed(
                    title="Honeypot Triggered",
                    description=f"{member.mention} (`{member.id}`) sent a message in {message.channel.mention}.",
                    color=COLORS.deny if outcome == "completed" else COLORS.warn,
                )
                embed.add_field(name="Punishment", value=punishment, inline=True)
                embed.add_field(name="Result", value=outcome, inline=False)
                try:
                    await log_channel.send(embed=embed)
                except discord.HTTPException:
                    pass


    # Repeating channel timers
    async def cog_load(self) -> None:
        await self.pingonjoin_load()
        await self.webhook_load()
        self._bind_filter_commands()
        await self._ensure_filter_schema()
        await self._load_filter_cache()
        await self._ensure_logs_schema()
        await self._load_logs_cache()
        self._button_views: dict[int, View] = {}
        self._sticky_locks: dict[int, asyncio.Lock] = {}

        await self.bot.pool.execute("""
            CREATE TABLE IF NOT EXISTS reaction_roles (
                guild_id BIGINT NOT NULL,
                channel_id BIGINT NOT NULL,
                message_id BIGINT NOT NULL,
                emoji TEXT NOT NULL,
                role_id BIGINT NOT NULL,
                PRIMARY KEY (guild_id, message_id, emoji)
            )
        """)
        await self.bot.pool.execute("""
            CREATE TABLE IF NOT EXISTS reaction_role_holdings (
                guild_id BIGINT NOT NULL,
                user_id BIGINT NOT NULL,
                message_id BIGINT NOT NULL,
                emoji TEXT NOT NULL,
                role_id BIGINT NOT NULL,
                PRIMARY KEY (guild_id, user_id, message_id, emoji)
            )
        """)
        await self.bot.pool.execute("""
            CREATE TABLE IF NOT EXISTS rr_settings (
                guild_id BIGINT PRIMARY KEY,
                restore BOOLEAN NOT NULL DEFAULT FALSE
            )
        """)
        # Reaction events are far too hot to hit the database for every guild.
        self._reaction_role_cache: dict[tuple, int] = {
            (row["guild_id"], row["message_id"], row["emoji"]): row["role_id"]
            for row in await self.bot.pool.fetch(
                "SELECT guild_id, message_id, emoji, role_id FROM reaction_roles"
            )
        }
        await self.bot.pool.execute("""
            CREATE TABLE IF NOT EXISTS button_roles (
                id BIGSERIAL PRIMARY KEY,
                guild_id BIGINT NOT NULL,
                channel_id BIGINT NOT NULL,
                message_id BIGINT NOT NULL,
                role_id BIGINT NOT NULL,
                style INTEGER NOT NULL DEFAULT 2,
                emoji TEXT,
                label TEXT
            )
        """)
        # Persistent views need only the database rows: the custom_id carries
        # the message id, so routing works before guilds are even ready.
        rows = await self.bot.pool.fetch("SELECT * FROM button_roles ORDER BY message_id, id")
        grouped: dict[int, list] = {}
        for row in rows:
            grouped.setdefault(row["message_id"], []).append(row)
        for message_id, message_rows in grouped.items():
            view = ButtonRoleView(self, message_rows)
            self._button_views[message_id] = view
            self.bot.add_view(view)

        await self.bot.pool.execute("""
            CREATE TABLE IF NOT EXISTS server_timers (
                id BIGSERIAL PRIMARY KEY,
                guild_id BIGINT NOT NULL,
                channel_id BIGINT NOT NULL,
                interval_seconds INTEGER NOT NULL CHECK (interval_seconds >= 60),
                message TEXT NOT NULL,
                enabled BOOLEAN NOT NULL DEFAULT TRUE,
                next_run TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                created_by BIGINT NOT NULL
            )
        """)
        await self.bot.pool.execute("""
            CREATE TABLE IF NOT EXISTS server_timer_settings (
                guild_id BIGINT PRIMARY KEY,
                require_activity BOOLEAN NOT NULL DEFAULT FALSE
            )
        """)
        self._timer_task = asyncio.create_task(self._timer_worker())

    async def cog_unload(self) -> None:
        await self.pingonjoin_unload()
        # stop() marks persistent views finished; the view store drops
        # finished views on its next integrity check.
        for view in self._button_views.values():
            view.stop()
        self._button_views.clear()
        task = getattr(self, "_timer_task", None)
        if task:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    @staticmethod
    def _timer_seconds(value: str) -> int:
        """Parse intervals such as 30m, 2h, 1d, or 1h30m."""
        parts = re.findall(r"(\d+)\s*([smhd])", value.lower().replace(" ", ""))
        if not parts or "".join(n + unit for n, unit in parts) != value.lower().replace(" ", ""):
            raise ValueError("Use a duration like `30m`, `2h`, or `1h30m`.")
        scales = {"s": 1, "m": 60, "h": 3600, "d": 86400}
        seconds = sum(int(n) * scales[unit] for n, unit in parts)
        if seconds < 60:
            raise ValueError("Timer intervals must be at least 1 minute.")
        if seconds > 365 * 86400:
            raise ValueError("Timer intervals cannot exceed 365 days.")
        return seconds

    async def _timer_worker(self) -> None:
        await self.bot.wait_until_ready()
        while not self.bot.is_closed():
            try:
                rows = await self.bot.pool.fetch(
                    "SELECT * FROM server_timers WHERE enabled = TRUE AND next_run <= NOW() ORDER BY next_run LIMIT 50"
                )
                for row in rows:
                    channel = self.bot.get_channel(row["channel_id"])
                    if channel is None:
                        try:
                            channel = await self.bot.fetch_channel(row["channel_id"])
                        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                            channel = None
                    should_send = channel is not None and getattr(channel, "guild", None) is not None and channel.guild.id == row["guild_id"]
                    if should_send:
                        setting = await self.bot.pool.fetchrow(
                            "SELECT require_activity FROM server_timer_settings WHERE guild_id = $1",
                            row["guild_id"],
                        )
                        if setting and setting["require_activity"]:
                            active = False
                            try:
                                async for message in channel.history(limit=10, after=discord.utils.utcnow() - timedelta(minutes=30)):
                                    if message.author and not message.author.bot:
                                        active = True
                                        break
                            except (discord.Forbidden, discord.HTTPException, AttributeError):
                                # If history cannot be read, don't block the timer forever.
                                active = True
                            should_send = active
                    if should_send:
                        try:
                            await channel.send(row["message"], allowed_mentions=discord.AllowedMentions.none())
                        except (discord.Forbidden, discord.HTTPException):
                            pass
                    # Advance from current time to avoid a burst after downtime.
                    await self.bot.pool.execute(
                        "UPDATE server_timers SET next_run = NOW() + ($1 * INTERVAL '1 second') WHERE id = $2",
                        row["interval_seconds"], row["id"],
                    )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.exception(f"Timer worker error: {exc}")
            await asyncio.sleep(15)

    @group(name="timer", invoke_without_command=True, description="Manage repeating channel messages")
    @has_permissions(manage_guild=True)
    async def timer(self, ctx: Context):
        return await ctx.send_help(ctx.command)

    @timer.command(name="add", aliases=["create", "send"], description="Add a repeating message to a channel")
    @has_permissions(manage_guild=True)
    async def timer_add(self, ctx: Context, channel: discord.TextChannel, interval: str, *, message: str):
        try:
            seconds = self._timer_seconds(interval)
        except ValueError as exc:
            return await ctx.warn(str(exc))
        if channel.guild.id != ctx.guild.id:
            return await ctx.warn("Choose a channel in this server.")
        if len(message) > 2000:
            return await ctx.warn("Timer messages must be 2,000 characters or fewer.")
        row = await self.bot.pool.fetchrow(
            "INSERT INTO server_timers (guild_id, channel_id, interval_seconds, message, next_run, created_by) VALUES ($1, $2, $3, $4, NOW() + ($3::integer * INTERVAL '1 second'), $5) RETURNING id",
            ctx.guild.id, channel.id, seconds, message, ctx.author.id,
        )
        return await ctx.approve(f"Created timer **#{row['id']}** for {channel.mention}, repeating every **{humanize.precisedelta(seconds)}**.")

    @timer.command(name="list", aliases=["view"] , description="List repeating timers in this server")
    @has_permissions(manage_guild=True)
    async def timer_list(self, ctx: Context):
        rows = await self.bot.pool.fetch(
            "SELECT id, channel_id, interval_seconds, message, enabled, next_run FROM server_timers WHERE guild_id = $1 ORDER BY id",
            ctx.guild.id,
        )
        if not rows:
            return await ctx.warn("There are no timers configured for this server.")
        lines = []
        for row in rows[:25]:
            channel = ctx.guild.get_channel(row["channel_id"])
            target = channel.mention if channel else f"<#${row['channel_id']}>".replace("$", "")
            state = "enabled" if row["enabled"] else "disabled"
            preview = row["message"].replace("\n", " ")
            if len(preview) > 70:
                preview = preview[:67] + "..."
            lines.append(f"`#{row['id']}` • {target} • {humanize.precisedelta(row['interval_seconds'])} • {state}\n> {discord.utils.escape_markdown(preview)}")
        return await ctx.embed(title="Server timers", description="\n".join(lines))

    @timer.command(name="remove", aliases=["delete", "del", "stop"], description="Remove a repeating timer")
    @has_permissions(manage_guild=True)
    async def timer_remove(self, ctx: Context, timer_id: int):
        status = await self.bot.pool.execute(
            "DELETE FROM server_timers WHERE id = $1 AND guild_id = $2", timer_id, ctx.guild.id
        )
        if status.endswith(" 0"):
            return await ctx.warn(f"Timer **#{timer_id}** was not found in this server.")
        return await ctx.approve(f"Removed timer **#{timer_id}**.")

    @timer.command(name="activity", aliases=["ignoreactivity"], description="Require recent channel activity before timers send")
    @has_permissions(manage_guild=True)
    async def timer_activity(self, ctx: Context, setting: str):
        normalized = setting.lower()
        if normalized not in {"on", "off", "yes", "no", "true", "false", "enable", "disable"}:
            return await ctx.warn("Choose `on` or `off`.")
        enabled = normalized in {"on", "yes", "true", "enable"}
        await self.bot.pool.execute(
            "INSERT INTO server_timer_settings (guild_id, require_activity) VALUES ($1, $2) ON CONFLICT (guild_id) DO UPDATE SET require_activity = EXCLUDED.require_activity",
            ctx.guild.id, enabled,
        )
        return await ctx.approve(f"Timer activity requirement is now **{'enabled' if enabled else 'disabled'}**.")

    async def _handle_button_role(self, interaction: Interaction, button):
        if interaction.guild is None or interaction.guild.me is None:
            return
        _, _, message_id, role_id = button.custom_id.split(":")
        message_id, role_id = int(message_id), int(role_id)

        row = await self.bot.pool.fetchval(
            "SELECT 1 FROM button_roles WHERE message_id = $1 AND role_id = $2",
            message_id, role_id,
        )
        if not row:
            return await interaction.response.send_message(
                embed=Embed(color=COLORS.warn, description=f"{EMOJIS.WARN} This **button role** was removed."),
                ephemeral=True,
            )

        role = interaction.guild.get_role(role_id)
        if role is None:
            await self.bot.pool.execute(
                "DELETE FROM button_roles WHERE message_id = $1 AND role_id = $2",
                message_id, role_id,
            )
            return await interaction.response.send_message(
                embed=Embed(color=COLORS.warn, description=f"{EMOJIS.WARN} This **button role** is broken: its role was deleted."),
                ephemeral=True,
            )
        if role.managed or role >= interaction.guild.me.top_role:
            return await interaction.response.send_message(
                embed=Embed(color=COLORS.deny, description=f"{EMOJIS.DENY} I can't assign {role.mention}: the role is **managed** or above my highest role."),
                ephemeral=True,
            )

        member = interaction.user
        if not isinstance(member, discord.Member):
            return
        has_role = role in member.roles
        try:
            if has_role:
                await member.remove_roles(role, reason="Button role")
            else:
                await member.add_roles(role, reason="Button role")
        except discord.Forbidden:
            return await interaction.response.send_message(
                embed=Embed(color=COLORS.deny, description=f"{EMOJIS.DENY} I'm missing permissions to manage {role.mention}."),
                ephemeral=True,
            )
        except discord.HTTPException:
            return
        await interaction.response.send_message(
            embed=Embed(
                color=COLORS.approve,
                description=f"{EMOJIS.APPROVE} {'Removed' if has_role else 'Granted'} you **{role.name}**.",
            ),
            ephemeral=True,
        )

    def _forget_reaction_roles(
        self, guild_id: int, message_id: int = None, emoji: str = None, role_id: int = None
    ) -> None:
        stale = [
            key
            for key, cached_role in self._reaction_role_cache.items()
            if key[0] == guild_id
            and (message_id is None or key[1] == message_id)
            and (emoji is None or key[2] == emoji)
            and (role_id is None or cached_role == role_id)
        ]
        for key in stale:
            self._reaction_role_cache.pop(key, None)

    @Cog.listener("on_raw_reaction_add")
    async def reactionrole_add_listener(self, payload: discord.RawReactionActionEvent):
        if payload.guild_id is None or payload.member is None or payload.member.bot:
            return
        role_id = self._reaction_role_cache.get(
            (payload.guild_id, payload.message_id, str(payload.emoji))
        )
        if role_id is None:
            return

        guild = self.bot.get_guild(payload.guild_id)
        if guild is None or guild.me is None:
            return
        role = guild.get_role(role_id)
        if role is None:
            self._forget_reaction_roles(payload.guild_id, payload.message_id, str(payload.emoji))
            await self.bot.pool.execute(
                "DELETE FROM reaction_roles WHERE guild_id = $1 AND message_id = $2 AND emoji = $3",
                payload.guild_id, payload.message_id, str(payload.emoji),
            )
            await self.bot.pool.execute(
                "DELETE FROM reaction_role_holdings WHERE guild_id = $1 AND role_id = $2",
                payload.guild_id, role_id,
            )
            return
        if role.managed or role >= guild.me.top_role:
            return

        try:
            await payload.member.add_roles(role, reason="Reaction role")
        except (discord.Forbidden, discord.HTTPException):
            return

        restore = await self.bot.pool.fetchval(
            "SELECT restore FROM rr_settings WHERE guild_id = $1", payload.guild_id
        )
        if restore:
            await self.bot.pool.execute(
                """
                INSERT INTO reaction_role_holdings (guild_id, user_id, message_id, emoji, role_id)
                VALUES ($1, $2, $3, $4, $5)
                ON CONFLICT (guild_id, user_id, message_id, emoji) DO NOTHING
                """,
                payload.guild_id, payload.member.id, payload.message_id, str(payload.emoji), role_id,
            )

    @Cog.listener("on_raw_reaction_remove")
    async def reactionrole_remove_listener(self, payload: discord.RawReactionActionEvent):
        if payload.guild_id is None:
            return
        role_id = self._reaction_role_cache.get(
            (payload.guild_id, payload.message_id, str(payload.emoji))
        )
        if role_id is None:
            return

        guild = self.bot.get_guild(payload.guild_id)
        member = guild.get_member(payload.user_id) if guild else None
        if member is None or member.bot:
            await self.bot.pool.execute(
                "DELETE FROM reaction_role_holdings WHERE guild_id = $1 AND user_id = $2 AND message_id = $3 AND emoji = $4",
                payload.guild_id, payload.user_id, payload.message_id, str(payload.emoji),
            )
            return

        role = guild.get_role(role_id)
        if role and role in member.roles:
            try:
                await member.remove_roles(role, reason="Reaction role")
            except (discord.Forbidden, discord.HTTPException):
                pass
        await self.bot.pool.execute(
            "DELETE FROM reaction_role_holdings WHERE guild_id = $1 AND user_id = $2 AND message_id = $3 AND emoji = $4",
            payload.guild_id, payload.user_id, payload.message_id, str(payload.emoji),
        )

    @Cog.listener("on_member_join")
    async def reactionrole_restore_listener(self, member: discord.Member):
        if member.bot:
            return
        restore = await self.bot.pool.fetchval(
            "SELECT restore FROM rr_settings WHERE guild_id = $1", member.guild.id
        )
        if not restore:
            return

        rows = await self.bot.pool.fetch(
            "SELECT role_id FROM reaction_role_holdings WHERE guild_id = $1 AND user_id = $2",
            member.guild.id, member.id,
        )
        for row in rows:
            role = member.guild.get_role(row["role_id"])
            if role is None or role.managed or role >= member.guild.me.top_role:
                continue
            try:
                await member.add_roles(role, reason="Reaction role restored on rejoin")
            except (discord.Forbidden, discord.HTTPException):
                pass

    @Cog.listener("on_raw_message_delete")
    async def reactionrole_message_cleanup(self, payload: discord.RawMessageDeleteEvent):
        if payload.guild_id is None:
            return
        self._forget_reaction_roles(payload.guild_id, payload.message_id)
        await self.bot.pool.execute(
            "DELETE FROM reaction_roles WHERE guild_id = $1 AND message_id = $2",
            payload.guild_id, payload.message_id,
        )
        await self.bot.pool.execute(
            "DELETE FROM button_roles WHERE guild_id = $1 AND message_id = $2",
            payload.guild_id, payload.message_id,
        )

    @Cog.listener("on_guild_role_delete")
    async def reactionrole_role_cleanup(self, role: discord.Role):
        self._forget_reaction_roles(role.guild.id, role_id=role.id)
        await self.bot.pool.execute(
            "DELETE FROM reaction_roles WHERE guild_id = $1 AND role_id = $2",
            role.guild.id, role.id,
        )
        await self.bot.pool.execute(
            "DELETE FROM button_roles WHERE guild_id = $1 AND role_id = $2",
            role.guild.id, role.id,
        )

    @group(
        name="reactionrole",
        aliases=["rr"],
        invoke_without_command=True,
        description="Set up self-assignable roles with reactions",
        example="<message link> <reaction> <role>",
    )
    @has_permissions(manage_guild=True, manage_roles=True)
    async def reactionrole(self, ctx: Context):
        return await ctx.send_help(ctx.command)

    @reactionrole.command(name="add", aliases=["create"], description="Add a reaction role to a message")
    @has_permissions(manage_guild=True, manage_roles=True)
    async def reactionrole_add(
        self, ctx: Context, messagelink: discord.Message, reaction: discord.PartialEmoji, *, role: Role
    ):
        if ctx.guild is None:
            return
        if messagelink.guild.id != ctx.guild.id:
            return await ctx.warn("The message must be in **this server**.")
        if role.managed or role >= ctx.guild.me.top_role:
            return await ctx.warn("That role is **managed** or above my top role.")

        exists = await self.bot.pool.fetchrow(
            "SELECT role_id FROM reaction_roles WHERE guild_id = $1 AND message_id = $2 AND emoji = $3",
            ctx.guild.id, messagelink.id, str(reaction),
        )
        if exists:
            return await ctx.warn(
                f"{str(reaction)} is already a **reaction role** on that message, linked to {ctx.guild.get_role(exists['role_id']).mention if ctx.guild.get_role(exists['role_id']) else 'a deleted role'}."
            )

        try:
            await messagelink.add_reaction(reaction)
        except discord.Forbidden:
            return await ctx.warn("I need **Add Reactions** permission in that channel.")
        except discord.HTTPException:
            return await ctx.warn("I couldn't react to that message.")

        await self.bot.pool.execute(
            """
            INSERT INTO reaction_roles (guild_id, channel_id, message_id, emoji, role_id)
            VALUES ($1, $2, $3, $4, $5)
            """,
            ctx.guild.id, messagelink.channel.id, messagelink.id, str(reaction), role.id,
        )
        self._reaction_role_cache[(ctx.guild.id, messagelink.id, str(reaction))] = role.id
        return await ctx.approve(
            f"{str(reaction)} now awards {role.mention} on [that message]({messagelink.jump_url})."
        )

    @reactionrole.command(name="remove", aliases=["delete", "del"], description="Remove a reaction role from a message")
    @has_permissions(manage_guild=True, manage_roles=True)
    async def reactionrole_remove(
        self, ctx: Context, messagelink: discord.Message, reaction: discord.PartialEmoji
    ):
        if ctx.guild is None:
            return
        row = await self.bot.pool.fetchrow(
            "SELECT * FROM reaction_roles WHERE guild_id = $1 AND message_id = $2 AND emoji = $3",
            ctx.guild.id, messagelink.id, str(reaction),
        )
        if not row:
            return await ctx.warn(f"`{reaction}` is not a **reaction role** on that message.")

        await self.bot.pool.execute(
            "DELETE FROM reaction_roles WHERE guild_id = $1 AND message_id = $2 AND emoji = $3",
            ctx.guild.id, messagelink.id, str(reaction),
        )
        self._forget_reaction_roles(ctx.guild.id, messagelink.id, str(reaction))
        try:
            await messagelink.remove_reaction(reaction, ctx.guild.me)
        except (discord.Forbidden, discord.HTTPException):
            pass
        return await ctx.approve(f"Removed the **reaction role** {str(reaction)} from that message.")

    @reactionrole.command(name="removeall", aliases=["deleteall", "delall"], description="Remove all reaction roles from a message")
    @has_permissions(manage_guild=True, manage_roles=True)
    async def reactionrole_removeall(self, ctx: Context, messagelink: discord.Message):
        if ctx.guild is None:
            return
        status = await self.bot.pool.execute(
            "DELETE FROM reaction_roles WHERE guild_id = $1 AND message_id = $2",
            ctx.guild.id, messagelink.id,
        )
        if status.endswith(" 0"):
            return await ctx.warn("That message has no **reaction roles**.")
        self._forget_reaction_roles(ctx.guild.id, messagelink.id)

        for reaction in messagelink.reactions:
            try:
                await messagelink.remove_reaction(reaction.emoji, ctx.guild.me)
            except (discord.Forbidden, discord.HTTPException):
                pass
        return await ctx.approve(f"Removed **all reaction roles** from that message.")

    @reactionrole.command(name="reset", aliases=["clear"], description="Clear every reaction role in this server")
    @has_permissions(manage_guild=True, manage_roles=True)
    async def reactionrole_reset(self, ctx: Context):
        if ctx.guild is None:
            return
        self._forget_reaction_roles(ctx.guild.id)
        await self.bot.pool.execute(
            "DELETE FROM reaction_roles WHERE guild_id = $1", ctx.guild.id
        )
        await self.bot.pool.execute(
            "DELETE FROM reaction_role_holdings WHERE guild_id = $1", ctx.guild.id
        )
        return await ctx.approve(f"Removed **all reaction roles** in this server.")

    @reactionrole.command(name="restore", aliases=["rejoin"], description="Restore reaction roles when members rejoin")
    @has_permissions(manage_guild=True, manage_roles=True)
    async def reactionrole_restore(self, ctx: Context, option: str):
        if ctx.guild is None:
            return
        normalized = option.lower()
        if normalized not in {"on", "off", "yes", "no", "true", "false"}:
            return await ctx.warn("Choose `on` or `off`.")
        enabled = normalized in {"on", "yes", "true"}

        await self.bot.pool.execute(
            "INSERT INTO rr_settings (guild_id, restore) VALUES ($1, $2) ON CONFLICT (guild_id) DO UPDATE SET restore = EXCLUDED.restore",
            ctx.guild.id, enabled,
        )
        return await ctx.approve(f"Reaction role restoring on rejoin is now **{'enabled' if enabled else 'disabled'}**.")

    @reactionrole.command(name="list", aliases=["all"], description="View every reaction role in this server")
    @has_permissions(manage_guild=True, manage_roles=True)
    async def reactionrole_list(self, ctx: Context):
        if ctx.guild is None:
            return
        rows = await self.bot.pool.fetch(
            "SELECT channel_id, message_id, emoji, role_id FROM reaction_roles WHERE guild_id = $1 ORDER BY message_id",
            ctx.guild.id,
        )
        if not rows:
            return await ctx.warn("There are no **reaction roles** set up in this server.")

        grouped: dict[tuple, list] = {}
        for row in rows:
            grouped.setdefault((row["channel_id"], row["message_id"]), []).append(row)

        embeds = []
        for (channel_id, message_id), entries in grouped.items():
            lines = []
            for entry in entries:
                role = ctx.guild.get_role(entry["role_id"])
                lines.append(f"{entry['emoji']} → {role.mention if role else 'Deleted role'}")
            embeds.append(
                Embed(
                    color=COLORS.neutral,
                    title="Reaction roles",
                    description=f"[Message in #{ctx.guild.get_channel(channel_id).name if ctx.guild.get_channel(channel_id) else 'unknown'}]({self._jump_url(ctx.guild.id, channel_id, message_id)})",
                )
            )
            embeds[-1].description += "\n" + "\n".join(lines)

        if len(embeds) > 1:
            await ctx.paginate(embeds)
        else:
            await ctx.send(embed=embeds[0])

    @staticmethod
    def _jump_url(guild_id: int, channel_id: int, message_id: int) -> str:
        return f"https://discord.com/channels/{guild_id}/{channel_id}/{message_id}"

    @group(
        name="buttonrole",
        aliases=["buttonroles"],
        invoke_without_command=True,
        description="Set up self-assignable roles with buttons",
        example="<message link> <role> [style] [emoji] [label]",
    )
    @has_permissions(manage_guild=True, manage_roles=True)
    async def buttonrole(self, ctx: Context):
        return await ctx.send_help(ctx.command)

    async def _refresh_button_view(self, message: discord.Message) -> None:
        rows = await self.bot.pool.fetch(
            "SELECT * FROM button_roles WHERE message_id = $1 ORDER BY id", message.id
        )
        old = self._button_views.pop(message.id, None)
        if old is not None:
            old.stop()

        view = ButtonRoleView(self, rows) if rows else None
        await message.edit(view=view)
        if view is not None:
            self._button_views[message.id] = view
            self.bot.add_view(view)

    @buttonrole.command(name="add", description="Add a button role to a message")
    @has_permissions(manage_guild=True, manage_roles=True)
    async def buttonrole_add(
        self,
        ctx: Context,
        message_link: discord.Message,
        role: Role,
        style: str = "secondary",
        emoji: discord.PartialEmoji = None,
        *,
        label: str = None,
    ):
        if ctx.guild is None:
            return
        if message_link.guild.id != ctx.guild.id:
            return await ctx.warn("The message must be in **this server**.")
        if role.managed or role >= ctx.guild.me.top_role:
            return await ctx.warn("That role is **managed** or above my top role.")

        style_key = style.lower().replace("button", "")
        if style_key not in BUTTON_STYLES:
            return await ctx.warn(f"Invalid **button style** `{style}`. Choose: `primary`, `secondary`, `success`, `danger`.")
        if emoji is None and not label:
            return await ctx.warn("The button needs at least an **emoji** or a **label**.")
        if label and len(label) > 80:
            return await ctx.warn("Button **labels** must be 80 characters or fewer.")

        count = await self.bot.pool.fetchval(
            "SELECT COUNT(*) FROM button_roles WHERE message_id = $1", message_link.id
        )
        if count >= 25:
            return await ctx.warn("That message already has the maximum of **25 buttons**.")

        if await self.bot.pool.fetchrow(
            "SELECT 1 FROM button_roles WHERE message_id = $1 AND role_id = $2",
            message_link.id, role.id,
        ):
            return await ctx.warn(f"{role.mention} already has a **button** on that message.")

        await self.bot.pool.execute(
            "INSERT INTO button_roles (guild_id, channel_id, message_id, role_id, style, emoji, label) VALUES ($1, $2, $3, $4, $5, $6, $7)",
            ctx.guild.id, message_link.channel.id, message_link.id, role.id,
            BUTTON_STYLES[style_key], str(emoji) if emoji else None, label,
        )
        try:
            await self._refresh_button_view(message_link)
        except discord.Forbidden:
            await self.bot.pool.execute(
                "DELETE FROM button_roles WHERE message_id = $1 AND role_id = $2",
                message_link.id, role.id,
            )
            return await ctx.warn("I need **Manage Messages** in that channel to edit the buttons.")
        except discord.HTTPException as exc:
            await self.bot.pool.execute(
                "DELETE FROM button_roles WHERE message_id = $1 AND role_id = $2",
                message_link.id, role.id,
            )
            return await ctx.warn(f"Couldn't update that message: `{exc}`")

        return await ctx.approve(f"Added a **button role** for {role.mention} to [that message]({message_link.jump_url}).")

    @buttonrole.command(name="remove", aliases=["delete", "del"], description="Remove a button role from a message")
    @has_permissions(manage_guild=True, manage_roles=True)
    async def buttonrole_remove(self, ctx: Context, message_link: discord.Message, index: int):
        if ctx.guild is None:
            return
        rows = await self.bot.pool.fetch(
            "SELECT * FROM button_roles WHERE message_id = $1 AND guild_id = $2 ORDER BY id",
            message_link.id, ctx.guild.id,
        )
        if not rows:
            return await ctx.warn("That message has no **button roles**.")
        if not 1 <= index <= len(rows):
            return await ctx.warn(f"Index must be between **1** and **{len(rows)}**.")

        target = rows[index - 1]
        await self.bot.pool.execute("DELETE FROM button_roles WHERE id = $1", target["id"])
        try:
            await self._refresh_button_view(message_link)
        except (discord.Forbidden, discord.HTTPException):
            pass
        return await ctx.approve(f"Removed **button {index}** ({target['label'] or target['emoji'] or 'role button'}) from that message.")

    @buttonrole.command(name="removeall", aliases=["deleteall", "delall"], description="Remove all button roles from a message")
    @has_permissions(manage_guild=True, manage_roles=True)
    async def buttonrole_removeall(self, ctx: Context, message_link: discord.Message):
        if ctx.guild is None:
            return
        status = await self.bot.pool.execute(
            "DELETE FROM button_roles WHERE guild_id = $1 AND message_id = $2",
            ctx.guild.id, message_link.id,
        )
        if status.endswith(" 0"):
            return await ctx.warn("That message has no **button roles**.")

        view = self._button_views.pop(message_link.id, None)
        if view is not None:
            view.stop()
        try:
            await message_link.edit(view=None)
        except (discord.Forbidden, discord.HTTPException):
            pass
        return await ctx.approve(f"Removed **all button roles** from that message.")

    @buttonrole.command(name="reset", aliases=["clear"], description="Clear every button role in this server")
    @has_permissions(manage_guild=True, manage_roles=True)
    async def buttonrole_reset(self, ctx: Context):
        if ctx.guild is None:
            return
        await self.bot.pool.execute("DELETE FROM button_roles WHERE guild_id = $1", ctx.guild.id)
        return await ctx.approve(f"Removed **all button roles** in this server.")

    @buttonrole.command(name="list", aliases=["all"], description="View every button role in this server")
    @has_permissions(manage_guild=True, manage_roles=True)
    async def buttonrole_list(self, ctx: Context):
        if ctx.guild is None:
            return
        rows = await self.bot.pool.fetch(
            "SELECT id, channel_id, message_id, role_id, style, emoji, label FROM button_roles WHERE guild_id = $1 ORDER BY message_id, id",
            ctx.guild.id,
        )
        if not rows:
            return await ctx.warn("There are no **button roles** set up in this server.")

        style_names = {1: "primary", 2: "secondary", 3: "success", 4: "danger"}
        grouped: dict[tuple, list] = {}
        for row in rows:
            grouped.setdefault((row["channel_id"], row["message_id"]), []).append(row)

        embeds = []
        for (channel_id, message_id), entries in grouped.items():
            channel = ctx.guild.get_channel(channel_id)
            lines = []
            for index, entry in enumerate(entries, start=1):
                role = ctx.guild.get_role(entry["role_id"])
                display = f"{entry['emoji'] + ' ' if entry['emoji'] else ''}{entry['label'] or '(emoji only)'}"
                lines.append(
                    f"`{index}` [**{discord.utils.escape_markdown(display)}**]({self._jump_url(ctx.guild.id, channel_id, message_id)}) • {style_names.get(entry['style'], 'secondary')} • {role.mention if role else 'Deleted role'}"
                )
            embed = Embed(
                color=COLORS.neutral,
                title=f"Button roles • #{channel.name if channel else 'unknown'}",
                description="\n".join(lines),
            ).set_footer(text=f"Message {message_id}")
            embeds.append(embed)

        if len(embeds) > 1:
            await ctx.paginate(embeds)
        else:
            await ctx.send(embed=embeds[0])
