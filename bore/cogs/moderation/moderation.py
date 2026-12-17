from typing import Union
import io
import time
import aiohttp
import asyncio
import re

from collections import defaultdict
from base.context import Confirmation
from base.managers.types import CogMeta
from base.context import Context
from base.managers.paginator import *
from base.config import *
from random import random, choice
from datetime import timedelta
from humanize import naturaltime
from humanfriendly import format_timespan
import humanize
from datetime import datetime
import humanfriendly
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
    VoiceChannel,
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
from discord.utils import format_dt, oauth_url, utcnow
from base.managers.predicates import has_permissions

from psutil import Process
from difflib import get_close_matches


class Moderation(CogMeta):
    role_lock = defaultdict(asyncio.Lock)

    @command(
        name="ban",
        aliases=["evict", "deport"],
        description="Ban a member from the server",
    )
    @has_permissions(ban_members=True)
    async def ban(
        self,
        ctx: Context,
        user: Union[Member, User],
        *,
        reason: str = "No reason provided.",
    ):
        reason += f" | Executed by {ctx.author}"

        if isinstance(user, Member):
            if user == ctx.guild.owner:  # type: ignore
                return await ctx.warn("You're unable to ban the **server owner.**")
            if user == ctx.author:
                return await ctx.warn("You're unable to ban **yourself**.")
            if ctx.author.top_role.position <= user.top_role.position:  # type: ignore
                return await ctx.warn(
                    "You're unable to ban a user with a **higher role** than **yourself.**"
                )

            if user.premium_since:
                confirmation_view = Confirmation(
                    ctx, user=user, reason=reason, action="ban"
                )
                await confirmation_view.send_confirmation()
            else:
                await user.ban(reason=reason, delete_message_days=0)
                return await ctx.approve(f"{user.mention} has been **banned**.")
        else:
            member = ctx.guild.get_member(user.id)  # type: ignore
            if member is not None:
                if member == ctx.guild.owner:  # type: ignore
                    return await ctx.warn("You're unable to ban the **server owner.**")
                if member == ctx.author:
                    return await ctx.warn("You're unable to ban **yourself**.")
                if ctx.author.top_role.position <= member.top_role.position:  # type: ignore
                    return await ctx.warn(
                        "You're unable to ban a user with a **higher role** than **yourself.**"
                    )
            await ctx.guild.ban(user, reason=reason)  # type: ignore
            return await ctx.approve(f"{user.mention} has been **banned**.")

    @command(name="kick", description="Kicks a user from the server")
    @has_permissions(kick_members=True)
    async def kick(
        self, ctx: Context, user: Member, *, reason: str = "No reason provided."
    ):
        reason += f" | Executed by {ctx.author}"

        if isinstance(user, Member):
            if user == ctx.guild.owner:  # type: ignore
                return await ctx.warn("You're unable to kick the **server owner.**")
            if user == ctx.author:
                return await ctx.warn("You're unable to kick **yourself")
            if ctx.author.top_role.position <= user.top_role.position:  # type: ignore
                return await ctx.warn(
                    "You're unable to kick a user with a **higher role** than **yourself.**"
                )

            if user.premium_since:
                confirmation_view = Confirmation(
                    ctx, user=user, reason=reason, action="kick"
                )
                await confirmation_view.send_confirmation()
            else:
                await user.kick(reason=reason)
                return await ctx.approve(f"{user.mention} has been **kicked**.")

    @command(name="nuke", aliases=["clone"], description="Nukes the channel")
    @has_permissions(manage_guild=True)
    async def nuke(self, ctx: Context, *, channel: TextChannel = None):  # type: ignore
        if channel is None:
            channel = ctx.channel

        confirmation = NukeConfirm(ctx, channel=channel)
        await confirmation.send_confirmation()

    @command(
        name="forcenickname",
        aliases=["fn", "forcenick", "freezenick"],
        description="force a nickname upon a user.",
    )
    @has_permissions(moderate_members=True)
    async def forcenickname(
        self,
        ctx: Context,
        user: discord.Member,
        *,
        name: str = None,  # type: ignore
    ):
        if name is None:
            check = await self.bot.pool.fetchrow(
                "SELECT name FROM forcenick WHERE guild_id = $1 AND user_id = $2",
                ctx.guild.id,
                user.id,
            )
            if check and check["name"]:
                await self.bot.pool.execute(
                    "DELETE FROM forcenick WHERE guild_id = $1 AND user_id = $2",
                    ctx.guild.id,
                    user.id,
                )
                await user.edit(nick=None)
                return await ctx.approve(
                    f"Removed **forced nickname** for {user.mention}!"
                )
            else:
                return await ctx.deny(f"No forced nickname found for {user.mention}.")
        else:
            check = await self.bot.pool.fetchrow(
                "SELECT * FROM forcenick WHERE user_id = $1 AND guild_id = $2",
                user.id,
                ctx.guild.id,  # type: ignore
            )
            if check is None:
                await self.bot.pool.execute(
                    "INSERT INTO forcenick VALUES ($1,$2,$3)",
                    ctx.guild.id,  # type: ignore
                    user.id,
                    name,
                )
            else:
                await self.bot.pool.execute(
                    "UPDATE forcenick SET name = $1 WHERE user_id = $2 AND guild_id = $3",
                    name,
                    user.id,
                    ctx.guild.id,  # type: ignore
                )
            await user.edit(nick=name)
            return await ctx.approve(
                f"Now **forcing nickname** for **{user.name}** to `{name}`"
            )

    @Cog.listener()
    async def on_member_update(self, before: discord.Member, after: discord.Member):
        if str(before.nick) != str(after.nick):
            check = await self.bot.pool.fetchrow(
                "SELECT name FROM forcenick WHERE user_id = $1 AND guild_id = $2",
                before.id,
                before.guild.id,
            )
            if check:
                return await before.edit(nick=check["name"])

    @group(
        name="lockdown",
        aliases=["lock"],
        invoke_without_command=True,
        description="Locks the channel",
    )
    @has_permissions(manage_channels=True)
    async def lockdown(
        self,
        ctx: Context,
        channel: TextChannel = None,
        *,
        reason: str = "Locked channel",
    ):  # type: ignore
        if channel is None:
            channel = ctx.channel

        lockdown_role_id = await self.bot.pool.fetchval(
            """
            SELECT role_id
            FROM lockdown
            WHERE guild_id = $1
            """,
            ctx.guild.id,
        )

        if lockdown_role_id:
            lockdown_role = ctx.guild.get_role(lockdown_role_id)
        else:
            lockdown_role = ctx.guild.default_role

        overwrite = channel.overwrites_for(lockdown_role)
        overwrite.send_messages = False
        await channel.set_permissions(lockdown_role, overwrite=overwrite, reason=reason)

        await ctx.message.add_reaction("🔒")

    @lockdown.command(name="all", description="Locks all the channels.")
    @has_permissions(manage_channels=True)
    async def lockdown_all(self, ctx: Context):
        lockdown_role_id = await self.bot.pool.fetchval(
            """
            SELECT role_id
            FROM lockdown
            WHERE guild_id = $1
            """,
            ctx.guild.id,
        )

        if lockdown_role_id:
            lockdown_role = ctx.guild.get_role(lockdown_role_id)
        else:
            lockdown_role = ctx.guild.default_role
        message = await ctx.reply(
            embed=Embed(
                description=f"{EMOJIS.LOADING} Locking all channels...",
                color=COLORS.neutral,
            ),
        )
        ignored_channels = await self.bot.pool.fetch(
            "SELECT channel_id FROM lockdown WHERE guild_id = $1", ctx.guild.id
        )  # type: ignore
        ignored_channel_ids = {record["channel_id"] for record in ignored_channels}

        locked_channels = 0
        for channel in ctx.guild.channels:  # type: ignore
            if channel.id in ignored_channel_ids:
                continue

            overwrite = channel.overwrites_for(lockdown_role)  # type: ignore
            overwrite.send_messages = False
            await channel.set_permissions(
                lockdown_role,
                overwrite=overwrite,
                reason=f"{ctx.author} locked down all channels.",
            )  # type: ignore
            locked_channels += 1

        await message.delete()
        return await ctx.approve(f"**{locked_channels} channels** have been locked.")

    @lockdown.command(name="ignore", description="Add a channel to the ignored list.")
    @has_permissions(manage_channels=True)
    async def lockdown_ignore(self, ctx: Context, *, channel: TextChannel):
        result = await self.bot.pool.fetch(
            "SELECT channel_id FROM lockdown WHERE guild_id = $1 AND channel_id = $2",
            ctx.guild.id,  # type: ignore
            channel.id,
        )
        if result:
            await self.bot.pool.execute(
                "DELETE FROM lockdown WHERE guild_id = $1 AND channel_id = $2",
                ctx.guild.id,  # type: ignore
                channel.id,
            )
            await ctx.approve(
                f"I will stop **ignoring** {channel.mention} from **lockdown** commands."
            )
        else:
            await self.bot.pool.execute(
                "INSERT INTO lockdown (guild_id, channel_id) VALUES ($1, $2)",
                ctx.guild.id,  # type: ignore
                channel.id,
            )
            await ctx.approve(
                f"I will now **ignore** {channel.mention} from **lockdown** commands."
            )

    @lockdown.command(name="ignored", description="See a list of ignored channels.")
    @has_permissions(manage_channels=True)
    async def lockdown_ignored(self, ctx: Context):
        ignored_channels = await self.bot.pool.fetch(
            "SELECT channel_id FROM lockdown WHERE guild_id = $1", ctx.guild.id
        )  # type: ignore

        if not ignored_channels:
            return await ctx.warn(
                "No channels are currently ignored in lockdown commands."
            )

        entries = []
        count = 0

        for i, record in enumerate(ignored_channels, start=1):
            channel = ctx.guild.get_channel(record["channel_id"])  # type: ignore
            channel_name = (
                channel.mention
                if channel
                else f"Unknown Channel (ID: {record['channel_id']})"
            )
            entries.append(f"`{i}`  {channel_name}")

        embeds = []
        embed = discord.Embed(
            color=COLORS.neutral, title=f"Ignored Channels", description=""
        )
        embed.set_footer(text=f"Page 1/1 (entries: {len(entries)})")

        for entry in entries:
            embed.description += f"{entry}\n"  # type: ignore
            count += 1

            if count == 10:
                embeds.append(embed)
                embed = discord.Embed(
                    color=COLORS.neutral, description="", title=f"Ignored Channels"
                )
                count = 0

        if count > 0:
            embeds.append(embed)

        if len(embeds) > 1:
            await ctx.paginate(embeds)
        else:
            await ctx.send(embed=embeds[0])

    @lockdown.command(name="role", description="Set the default lock role.")
    @has_permissions(manage_channels=True)
    async def lockdown_role(self, ctx: Context, *, role: Role):
        if await self.bot.pool.fetchval(
            """
            SELECT role_id
            FROM lockdown
            WHERE guild_id = $1 AND role_id = $2
            """,
            ctx.guild.id,
            role.id,
        ):
            return await ctx.warn(f"{role.mention} is already the **lockdown role**.")

        await self.bot.pool.execute(
            """
            INSERT INTO lockdown (guild_id, role_id)
            VALUES ($1, $2)
            """,
            ctx.guild.id,
            role.id,
        )
        return await ctx.approve(
            f"{role.mention} is now set as the **default lock role**."
        )

    @group(
        name="unlock",
        aliases=["unlockdown"],
        invoke_without_command=True,
        description="Unlocks a channel.",
    )
    @has_permissions(manage_channels=True)
    async def unlock(
        self,
        ctx: Context,
        channel: TextChannel = None,
        *,
        reason: str = "Unlocked channel",
    ):  # type: ignore
        if channel is None:
            channel = ctx.channel
        lockdown_role_id = await self.bot.pool.fetchval(
            """
            SELECT role_id
            FROM lockdown
            WHERE guild_id = $1
            """,
            ctx.guild.id,
        )

        if lockdown_role_id:
            lockdown_role = ctx.guild.get_role(lockdown_role_id)
        else:
            lockdown_role = ctx.guild.default_role

        overwrite = channel.overwrites_for(lockdown_role)
        overwrite.send_messages = True
        await channel.set_permissions(lockdown_role, overwrite=overwrite, reason=reason)

        await ctx.message.add_reaction("🔓")

    @unlock.command(name="all", description="Unlocks all the channels")
    @has_permissions(manage_channels=True)
    async def unlock_all(self, ctx: Context):
        lockdown_role_id = await self.bot.pool.fetchval(
            """
            SELECT role_id
            FROM lockdown
            WHERE guild_id = $1
            """,
            ctx.guild.id,
        )

        if lockdown_role_id:
            lockdown_role = ctx.guild.get_role(lockdown_role_id)
        else:
            lockdown_role = ctx.guild.default_role
        message = await ctx.reply(
            embed=Embed(
                description=f"{EMOJIS.LOADING} Unlocking all channels... ",
                color=COLORS.neutral,
            )
        )
        ignored_channels = await self.bot.pool.fetch(
            "SELECT channel_id FROM lockdown WHERE guild_id = $1", ctx.guild.id
        )  # type: ignore
        ignored_channel_ids = {record["channel_id"] for record in ignored_channels}

        unlocked_channels = 0
        for channel in ctx.guild.channels:  # type: ignore
            if channel.id in ignored_channel_ids:
                continue

            overwrite = channel.overwrites_for(lockdown_role)  # type: ignore
            overwrite.send_messages = True
            await channel.set_permissions(
                lockdown_role,
                overwrite=overwrite,
                reason=f"{ctx.author} unlocked all channels.",
            )  # type: ignore
            unlocked_channels += 1

        await message.delete()
        return await ctx.approve(
            f"**{unlocked_channels} channels** have been unlocked."
        )

    @group(
        name="purge",
        description="Purge messages.",
        aliases=["c", "prune"],
        invoke_without_command=True,
    )
    @has_permissions(manage_messages=True)
    async def purge(self, ctx: Context, *, amount: int = 15):
        await ctx.message.delete()
        await ctx.channel.purge(  # type: ignore
            limit=amount,
            bulk=True,
            check=lambda m: not m.pinned,
            reason=f"Purged by {ctx.author.name}",
        )

    @purge.command(
        name="user",
        description="Purge messages sent by a certain user.",
        aliases=["member"],
    )
    @has_permissions(manage_messages=True)
    async def purge_user(self, ctx: Context, user: discord.Member, amount: int = 15):
        await ctx.message.delete()
        await ctx.channel.purge(  # type: ignore
            limit=amount,
            bulk=True,
            reason=f"Purged by {ctx.author.name}",
            check=lambda m: m.author == user and not m.pinned,
        )

    @purge.command(name="bots", description="Purge messages sent by bots")
    @has_permissions(manage_messages=True)
    async def purge_bots(self, ctx: Context, amount: int = 15):
        await ctx.message.delete()
        await ctx.channel.purge(  # type: ignore
            limit=amount,
            bulk=True,
            reason=f"Purged by {ctx.author.name}",
            check=lambda m: m.author.bot and not m.pinned,
        )

    @purge.command(name="links", description="Purges messages containing links.")
    @has_permissions(manage_messages=True)
    async def purge_links(self, ctx: Context, amount: int = 15):
        await ctx.message.delete()

        def links(message: discord.Message):
            match = re.search(
                r"(http|ftp|https):\/\/([\w_-]+(?:(?:\.[\w_-]+)+))([\w.,@?^=%&:\/~+#-]*[\w@?^=%&\/~+#-])",
                message.content,
            )

            return message.embeds or match

        await ctx.channel.purge(  # type: ignore
            limit=amount,
            bulk=True,
            reason=f"Purged by {ctx.author.name}",
            check=links,  # type: ignore
        )

    @purge.command(
        name="attachments",
        description="Purge messages containing attachments.",
        aliases=["images", "pictures", "files"],
    )
    @has_permissions(manage_messages=True)
    async def purge_attachments(self, ctx: Context, amount: int = 15):
        await ctx.message.delete()
        await ctx.channel.purge(  # type: ignore
            limit=amount,
            bulk=True,
            reason=f"Purged by {ctx.author.name}",
            check=lambda m: m.attachments,  # type: ignore
        )

    @purge.command(
        name="humans",
        description="Purges messages sent by humans.",
        aliases=["members"],
    )
    @has_permissions(manage_messages=True)
    async def purge_humans(self, ctx: Context, amount: int = 15):
        await ctx.message.delete()
        await ctx.channel.purge(  # type: ignore
            limit=amount,
            bulk=True,
            reason=f"Purged by {ctx.author.name}",
            check=lambda m: not m.author.bot,
        )

    @purge.command(
        name="stickers",
        description="Purges messages containing stickers",
        aliases=["sticker"],
    )
    @has_permissions(manage_messages=True)
    async def purge_stickers(self, ctx: Context, amount: int = 15):
        await ctx.message.delete()
        await ctx.channel.purge(  # type: ignore
            limit=amount,
            bulk=True,
            reason=f"Purged by {ctx.author.name}",
            check=lambda m: m.stickers,  # type: ignore
        )

    @purge.command(name="mentions", description="Purges messages containing mentions.")
    @has_permissions(manage_messages=True)
    async def purge_mentions(self, ctx: Context, amount: int = 15):
        await ctx.message.delete()
        await ctx.channel.purge(  # type: ignore
            limit=amount,
            bulk=True,
            reason=f"Purged by {ctx.author.name}",
            check=lambda m: m.mentions,  # type: ignore
        )

    @command(
        name="stripstaff",
        aliases=["strip"],
        description="Strip dangerous roles from a user",
    )
    @has_permissions(administrator=True)
    async def stripstaff(self, ctx: Context, *, member: Member):
        try:
            dangerous_roles_found = False
            stripped_roles = []
            message = await ctx.send(
                embed=Embed(
                    description=f"{EMOJIS.LOADING} {ctx.author.mention}: Stripping roles from {member.mention} now..."
                )
            )

            for role in member.roles:
                if ctx.is_dangerous(role):
                    await member.remove_roles(
                        role, reason=f"{ctx.author} stripped dangerous permissions."
                    )
                    dangerous_roles_found = True
                    stripped_roles.append(role)

            if not dangerous_roles_found:
                return await ctx.warn(f"There are no **dangerous** roles to strip.")

            await message.delete()

            stripped_roles_mentions = (
                ", ".join([role.mention for role in stripped_roles])
                if stripped_roles
                else "None"
            )
            return await ctx.approve(
                f"Removed {member.mention} from: {stripped_roles_mentions}."
            )
        except Exception as E:
            return await ctx.warn(f"An error occurred: \n```{E}```")

    @command(name="imute", description="Remove a members image permissions")
    @has_permissions(moderate_members=True)
    async def imute(
        self, ctx: Context, *, member: Member, reason: str = "No reason provided."
    ):
        await ctx.channel.set_permissions(
            member,
            attach_files=False,
            embed_links=False,
            reason=f"{reason} | Executed by {ctx.author}",
        )
        return await ctx.embed(
            description=f"{ctx.author.mention}: Removed **attach files & embed links** from **{member.name}**",
            color=0xE60000,
        )

    @command(name="iunmute", description="Restore a members image permissions")
    @has_permissions(moderate_members=True)
    async def iunmute(
        self, ctx: Context, *, member: Member, reason: str = "No reason provided."
    ):
        await ctx.channel.set_permissions(
            member,
            attach_files=True,
            embed_links=True,
            reason=f"{reason} | Executed by {ctx.author}",
        )
        return await ctx.embed(
            description=f"{ctx.author.mention}: Restored **attach files & embed links** to **{member.name}**",
            color=0xE60000,
        )

    @command(
        name="rmute",
        aliases=["reactionmute"],
        description="Remove a members reaction permissions",
    )
    @has_permissions(moderate_members=True)
    async def rmute(
        self, ctx: Context, *, member: Member, reason: str = "No reason provided."
    ):
        await ctx.channel.set_permissions(
            member,
            add_reactions=False,
            use_external_emojis=False,
            reason=f"{reason} | Executed by {ctx.author}",
        )
        return await ctx.embed(
            description=f"Removed {member.mention}'s permissions to **react** and use **external emotes**",
            color=COLORS.red,
        )

    @command(
        name="runmute",
        aliases=["reactionunmute"],
        description="Restore a members reaction permissions",
    )
    @has_permissions(moderate_members=True)
    async def runmute(
        self, ctx: Context, *, member: Member, reason: str = "No reason provided."
    ):
        await ctx.channel.set_permissions(
            member,
            add_reactions=True,
            use_external_emojis=True,
            reason=f"{reason} | Executed by {ctx.author}",
        )
        return await ctx.embed(
            description=f"Restored {member.mention}'s permissions to **react** and use **external emotes**",
            color=COLORS.red,
        )

    @group(
        name="role",
        aliases=["r"],
        invoke_without_command=True,
        description="Role a user.",
    )
    @has_permissions(manage_roles=True)
    async def role(self, ctx: Context, user: Member, role: Role):
        if isinstance(role, str):
            role = ctx.guild.get_role(role)

        if role in user.roles:
            await user.remove_roles(role)
            await ctx.embed(
                description=f"{EMOJIS.REMOVE} {ctx.author.mention}: Removed {role.mention} from {user.mention}",
                color=0x38A9E1,
            )
        else:
            await user.add_roles(role)
            await ctx.embed(
                description=f"{EMOJIS.ADD} {ctx.author.mention}: Added {role.mention} to {user.mention}",
                color=0x38A9E1,
            )

    @role.command(name="add", aliases=["set", "give"], description="Add a role to a member.")
    @has_permissions(manage_roles=True)
    async def role_add(self, ctx: Context, member: Member, *, role: Role):
        if role.is_default() or role.managed or (ctx.guild.me and role >= ctx.guild.me.top_role):
            return await ctx.warn("That role is **managed** or above my top role.")
        if ctx.author.id != ctx.guild.owner_id and role >= ctx.author.top_role:
            return await ctx.warn("That role is equal to or above your top role.")
        if role in member.roles:
            return await ctx.warn(f"{member.mention} already has {role.mention}.")
        try:
            await member.add_roles(role, reason=f"Role added by {ctx.author}")
        except discord.Forbidden:
            return await ctx.warn("I do not have permission to **add** that role.")
        except discord.HTTPException:
            return await ctx.warn("Discord could not **add** that role.")
        return await ctx.approve(f"Added {role.mention} to {member.mention}.")

    @role.command(name="remove", aliases=["rmv", "take"], description="Remove a role from a member.")
    @has_permissions(manage_roles=True)
    async def role_remove(self, ctx: Context, member: Member, *, role: Role):
        if role.is_default() or role.managed or (ctx.guild.me and role >= ctx.guild.me.top_role):
            return await ctx.warn("That role is **managed** or above my top role.")
        if ctx.author.id != ctx.guild.owner_id and role >= ctx.author.top_role:
            return await ctx.warn("That role is equal to or above your top role.")
        if role not in member.roles:
            return await ctx.warn(f"{member.mention} does not have {role.mention}.")
        try:
            await member.remove_roles(role, reason=f"Role removed by {ctx.author}")
        except discord.Forbidden:
            return await ctx.warn("I do not have permission to **remove** that role.")
        except discord.HTTPException:
            return await ctx.warn("Discord could not **remove** that role.")
        return await ctx.approve(f"Removed {role.mention} from {member.mention}.")

    @role.command(name="create", description="Create a role")
    @has_permissions(manage_roles=True)
    async def role_create(self, ctx: Context, *, name: str):
        role = await ctx.guild.create_role(name=name)
        return await ctx.approve(f"Created **role** {role.mention}")

    @role.command(name="delete", aliases=["del"], description="Delete a role")
    @has_permissions(manage_roles=True)
    async def role_delete(self, ctx: Context, *, role: Role):
        if isinstance(role, str):
            role = discord.utils.get(ctx.guild.roles, name=role)

        await role.delete()
        return await ctx.approve(f"Deleted **role** `{role.name}`")

    @role.command(name="all", description="Give everyone a role.")
    @has_permissions(manage_roles=True)
    async def role_all(self, ctx: Context, role: Role):
        tasks = [m for m in ctx.guild.members if role not in m.roles]

        if len(tasks) == 0:
            return await ctx.warn(f"Everyone has this role!")

        message = await ctx.cooldown(
            f"Giving {role.mention} to **{len(tasks)}** members. This may take around **{format_timespan(0.3 * len(tasks))}**"
        )

        async with self.role_lock[ctx.guild.id]:
            semaphore = asyncio.Semaphore(5)

            async def add(member: Member):
                # One failure (hierarchy, missing permissions) should not abort the rest.
                async with semaphore:
                    try:
                        await member.add_roles(role, reason=f"Role all invoked by {ctx.author}")
                        return True
                    except discord.HTTPException:
                        return False

            results = await asyncio.gather(*(add(m) for m in tasks))

        added = sum(results)
        await message.delete()
        return await ctx.embed(
            description=f"{EMOJIS.ADD} {ctx.author.mention}: Added {role.mention} to **{added}** members.",
            color=0x38A9E1,
        )

    @role.command(name="color", aliases=["colour"], description="Edit a role's colour")
    @has_permissions(manage_roles=True)
    async def role_color(self, ctx: Context, hex: str, *, role: Role):
        if isinstance(role, str):
            role = ctx.guild.get_role(role)

        if not re.match(r"^#[0-9A-Fa-f]{6}$", hex):
            return await ctx.warn(f"Invalid **hex code**.")

        if role.position >= ctx.me.top_role.position:
            return await ctx.warn(
                "I cannot modify this role, as it has a **higher** role than me."
            )

        color = discord.Color(int(hex.lstrip("#"), 16))

        await role.edit(color=color)
        return await ctx.approve(f"Role {role.mention}'s **color** changed to `{hex}`")

    @role.command(name="humans", description="Give all humans a role.")
    @has_permissions(manage_roles=True)
    async def role_humans(self, ctx: Context, *, role: Role):
        tasks = [m for m in ctx.guild.members if not m.bot and role not in m.roles]

        if len(tasks) == 0:
            return await ctx.warn(f"All **humans** have this role.")

        message = await ctx.cooldown(
            f"Giving {role.mention} to **{len(tasks)}** members. This may take around **{format_timespan(0.3 * len(tasks))}**"
        )

        async with self.role_lock[ctx.guild.id]:
            semaphore = asyncio.Semaphore(5)

            async def add(member: Member):
                # One failure (hierarchy, missing permissions) should not abort the rest.
                async with semaphore:
                    try:
                        await member.add_roles(role, reason=f"Role added by {ctx.author}")
                        return True
                    except discord.HTTPException:
                        return False

            results = await asyncio.gather(*(add(m) for m in tasks))

        added = sum(results)
        await message.delete()

        return await ctx.embed(
            description=f"{EMOJIS.ADD} {ctx.author.mention}: Added {role.mention} to **{added}** human members.",
            color=0x38A9E1,
        )

    @role.command(name="hoist", description="Hoist / unhoist a role")
    @has_permissions(manage_roles=True)
    async def role_hoist(self, ctx: Context, *, role: Role):
        if isinstance(role, str):
            role = ctx.guild.get_role(role)

        if role.hoist == False:
            await role.edit(hoist=True)
            return await ctx.message.add_reaction("✅")
        else:
            await role.edit(hoist=False)
            return await ctx.message.add_reaction("✅")

    @role.command(name="mentionable", description="Edit a roles mentionability.")
    @has_permissions(manage_roles=True)
    async def role_mentionable(self, ctx: Context, *, role: Role):
        if isinstance(role, str):
            role = ctx.guild.get_role(role)

        if role.mentionable == False:
            await role.edit(mentionable=True)
            return await ctx.message.add_reaction("✅")
        else:
            await role.edit(mentionable=False)
            return await ctx.message.add_reaction("✅")

    @command(name="unban", description="Unbans a user")
    @has_permissions(ban_members=True)
    async def unban(self, ctx: Context, *, user: User):
        await ctx.guild.unban(user)
        return await ctx.approve(f"{user.mention} has been **unbanned.**")

    @command(name="mute", description="mute a member")
    @has_permissions(moderate_members=True)
    async def mute(
        self,
        ctx: Context,
        member: Member,
        *,
        time: str = "60s",
        reason: str = "No reason provided.",
    ):
        if member.id == self.bot.user.id:
            return await ctx.deny("I cannot **mute** myself.")

        if member.id == ctx.author.id:
            return await ctx.deny("You cannot **mute** yourself.")

        if ctx.author.id != ctx.guild.owner_id:
            if member.top_role.position >= ctx.guild.me.top_role.position:
                return await ctx.warn(
                    "You cannot **mute** a member with a higher role than me."
                )
            if member.top_role.position >= ctx.author.top_role.position:
                return await ctx.warn(
                    "You cannot **mute** a member with a higher role than you."
                )
        else:
            pass

        time = humanfriendly.parse_timespan(time)
        try:
            await member.timeout(
                utcnow() + timedelta(seconds=time),
                reason=f"{reason} | Timed out by {ctx.author}",
            )
            return await ctx.embed(
                description=f"{ctx.author.mention}: **{member.name}** is now muted for {humanfriendly.format_timespan(time)}",
                color=COLORS.red,
            )
        except Exception as E:
            return await ctx.warn(f"I'm **unable** to mute this user.")

    @command(name="unmute", description="Unmute a member")
    @has_permissions(moderate_members=True)
    async def unmute(
        self,
        ctx: Context,
        *,
        member: Member,
        reason: str = "No reason provided.",
    ):
        if member.id == self.bot.user.id:
            return await ctx.deny("I cannot **unmute** myself.")

        if member.id == ctx.author.id:
            return await ctx.deny("You cannot **unmute** yourself.")

        if ctx.author.id != ctx.guild.owner_id:
            if member.top_role.position >= ctx.guild.me.top_role.position:
                return await ctx.warn(
                    "You cannot **unmute** a member with a higher role than me."
                )
            if member.top_role.position >= ctx.author.top_role.position:
                return await ctx.warn(
                    "You cannot **unmute** a member with a higher role than you."
                )
        else:
            pass

        await member.timeout(None, reason=f"{reason} | Untimed out by {ctx.author}")
        return await ctx.embed(
            description=f"{ctx.author.mention}: **{member.name}** is now unmuted.",
            color=COLORS.red,
        )

    @group(name="channel", invoke_without_command=True, description="Edit channels.")
    @has_permissions(manage_channels=True)
    async def channel(self, ctx: Context):
        return await ctx.send_help(ctx.command)

    @channel.command(
        name="create", aliases=["add", "make"], description="Create a channel"
    )
    @has_permissions(manage_channels=True)
    async def channel_create(self, ctx: Context, *, name: str):
        await ctx.guild.create_text_channel(name=name)
        await ctx.message.add_reaction("✅")

    @channel.command(name="delete", description="Deletes a channel")
    @has_permissions(manage_channels=True)
    async def channel_delete(
        self, ctx: Context, *, channel: Union[TextChannel, VoiceChannel]
    ):
        try:
            await channel.delete(reason=f"Deleted by {ctx.author}")
            await ctx.message.add_reaction("✅")
        except Exception as E:
            return await ctx.warn(f"I cannot delete {channel.mention}")

    @channel.command(name="rename", description="Rename a channel")
    @has_permissions(manage_channels=True)
    async def channel_rename(self, ctx: Context, channel: TextChannel, *, new: str):
        await channel.edit(name=new)
        return await ctx.message.add_reaction("✅")

    @channel.command(name="nsfw", description="Mark a channel as NSFW / SFW")
    @has_permissions(manage_channels=True)
    async def channel_nsfw(self, ctx: Context, *, channel: TextChannel):
        await channel.edit(
            nsfw=not channel.is_nsfw(),
        )
        return await ctx.approve(
            f"{channel.mention} has been marked as **{'NSFW' if channel.is_nsfw() else 'SFW'}**."
        )

    @command(name="reveal", description="Reveal a channel that's been hidden.")
    @has_permissions(manage_channels=True)
    async def reveal(self, ctx: Context, *, channel: TextChannel = None):
        if channel is None:
            channel = ctx.channel

        await channel.set_permissions(ctx.guild.default_role, view_channel=True)
        return await ctx.approve(f"**{channel.name}** has now been revealed.")

    @command(name="hide", description="Hide a channel..")
    @has_permissions(manage_channels=True)
    async def hide(self, ctx: Context, *, channel: TextChannel = None):
        if channel is None:
            channel = ctx.channel

        await channel.set_permissions(ctx.guild.default_role, view_channel=False)
        return await ctx.approve(f"**{channel.name}** has now been hidden.")


    @command(name="warn", description="Warn a member and notify them.")
    @has_permissions(manage_messages=True)
    async def warn(self, ctx: Context, member: Member, *, reason: str = "No reason provided."):
        if member.bot or member.id == ctx.author.id or member.id == ctx.guild.owner_id:
            return await ctx.warn("You cannot **warn** that member.")
        if member.top_role >= ctx.author.top_role and ctx.author.id != ctx.guild.owner_id:
            return await ctx.warn("You cannot **warn** a member with an equal or higher role.")
        row = await self.bot.pool.fetchrow(
            "INSERT INTO warnings (guild_id, user_id, warns) VALUES ($1, $2, 1) "
            "ON CONFLICT (guild_id, user_id) DO UPDATE SET warns = warnings.warns + 1 "
            "RETURNING warns",
            ctx.guild.id, member.id,
        )
        try:
            await member.send(
                f"You were warned in **{ctx.guild.name}**.\nReason: {reason[:1500]}",
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except discord.HTTPException:
            pass
        return await ctx.approve(f"{member.mention} has been **warned**. They now have **{row['warns']}** warning(s).")

    @command(name="warnings", aliases=["warns"], description="View a member's warning count.")
    @has_permissions(manage_messages=True)
    async def warnings(self, ctx: Context, member: Member = None):
        member = member or ctx.author
        count = await self.bot.pool.fetchval(
            "SELECT warns FROM warnings WHERE guild_id = $1 AND user_id = $2",
            ctx.guild.id, member.id,
        ) or 0
        return await ctx.send(embed=Embed(
            title=f"Warnings for {member}", description=f"**{count}** warning(s).", color=COLORS.neutral
        ))

    @group(name="timeout", invoke_without_command=True, description="Timeout a member for a duration.")
    @has_permissions(moderate_members=True)
    async def timeout_member(self, ctx: Context, member: Member, duration: str, *, reason: str = "No reason provided."):
        if member.id in {ctx.author.id, ctx.guild.owner_id, self.bot.user.id}:
            return await ctx.warn("You cannot **timeout** that member.")
        if ctx.author.id != ctx.guild.owner_id and member.top_role >= ctx.author.top_role:
            return await ctx.warn("You cannot **timeout** a member with an equal or higher role.")
        if ctx.guild.me and member.top_role >= ctx.guild.me.top_role:
            return await ctx.warn("That member's top role is above or equal to my top role.")
        try:
            seconds = humanfriendly.parse_timespan(duration)
        except (humanfriendly.InvalidTimespan, ValueError):
            return await ctx.warn("Provide a valid duration, such as `10m`, `2h`, or `1d`.")
        if seconds <= 0 or seconds > 28 * 24 * 60 * 60:
            return await ctx.warn("Timeout duration must be between **1 second and 28 days**.")
        try:
            await member.timeout(utcnow() + timedelta(seconds=seconds), reason=f"{reason} | By {ctx.author}")
        except discord.Forbidden:
            return await ctx.warn("I do not have permission to **timeout** that member.")
        except discord.HTTPException:
            return await ctx.warn("Discord could not apply that **timeout**.")
        return await ctx.approve(f"{member.mention} has been **timed out** for `{format_timespan(seconds)}`. Reason: {discord.utils.escape_mentions(reason[:500])}")

    @timeout_member.command(name="list", description="List members currently timed out.")
    @has_permissions(moderate_members=True)
    async def timeout_list(self, ctx: Context):
        members = [m for m in ctx.guild.members if m.timed_out_until and m.timed_out_until > utcnow()]
        members.sort(key=lambda m: m.timed_out_until or utcnow())
        if not members:
            return await ctx.warn("There are no members currently **timed out**.")
        lines = [f"{member.mention} until {format_dt(member.timed_out_until, style='R')}" for member in members[:100]]
        return await ctx.send(embed=Embed(title="Timed out members", description="\n".join(lines), color=COLORS.neutral))

    @command(name="untimeout", description="Remove a member's timeout.")
    @has_permissions(moderate_members=True)
    async def untimeout(self, ctx: Context, member: Member, *, reason: str = "No reason provided."):
        if member.id == ctx.guild.owner_id:
            return await ctx.warn("You cannot **untimeout** the server owner.")
        try:
            await member.timeout(None, reason=f"{reason} | By {ctx.author}")
        except discord.Forbidden:
            return await ctx.warn("I do not have permission to remove that **timeout**.")
        except discord.HTTPException:
            return await ctx.warn("Discord could not remove that **timeout**.")
        return await ctx.approve(f"The **timeout** for {member.mention} has been removed.")

    @command(name="rename", aliases=["nick", "nickname"], description="Change a member's nickname.")
    @has_permissions(manage_nicknames=True)
    async def rename(self, ctx: Context, member: Member, *, newnick: str):
        if member.id == ctx.guild.owner_id or (ctx.author.id != ctx.guild.owner_id and member.top_role >= ctx.author.top_role):
            return await ctx.warn("You cannot **rename** that member due to role hierarchy.")
        if ctx.guild.me and member.top_role >= ctx.guild.me.top_role:
            return await ctx.warn("That member's top role is above or equal to my top role.")
        try:
            await member.edit(nick=newnick[:32], reason=f"Nickname changed by {ctx.author}")
        except discord.Forbidden:
            return await ctx.warn("I do not have permission to **rename** that member.")
        except discord.HTTPException:
            return await ctx.warn("Discord could not update that nickname.")
        return await ctx.approve(f"Changed {member.mention}'s **nickname** to `{newnick[:32]}`.")

    @command(name="topic", description="Change the current channel topic.")
    @has_permissions(manage_channels=True)
    async def topic(self, ctx: Context, *, text: str):
        if not isinstance(ctx.channel, discord.TextChannel):
            return await ctx.warn("This command only works in a **text channel**.")
        try:
            await ctx.channel.edit(topic=text[:1024], reason=f"Topic changed by {ctx.author}")
        except discord.Forbidden:
            return await ctx.warn("I do not have permission to change this **topic**.")
        return await ctx.approve(f"Updated the **topic** for {ctx.channel.mention}.")

    @command(name="newmembers", aliases=["newusers"], description="List recently joined members.")
    @has_permissions(manage_guild=True)
    async def newmembers(self, ctx: Context, count: int = 10):
        if not 1 <= count <= 50:
            return await ctx.warn("Choose an amount between **1 and 50**.")
        members = sorted(ctx.guild.members, key=lambda m: m.joined_at or utcnow(), reverse=True)[:count]
        if not members:
            return await ctx.warn("No cached members were found.")
        lines = [f"{i}. {m.mention} joined {format_dt(m.joined_at, style='R') if m.joined_at else 'at an unknown time'}" for i, m in enumerate(members, 1)]
        return await ctx.send(embed=Embed(title="Recently joined members", description="\n".join(lines), color=COLORS.neutral))

    @command(name="recentban", aliases=["chunkban"], description="Ban recently joined members.")
    @has_permissions(ban_members=True)
    async def recentban(self, ctx: Context, count: int = 5, *, reason: str = "Recent join raid"):
        if not 1 <= count <= 25:
            return await ctx.warn("Choose an amount between **1 and 25**.")
        cutoff = utcnow() - timedelta(hours=24)
        candidates = [m for m in ctx.guild.members if m.joined_at and m.joined_at >= cutoff and m.id != ctx.author.id and m.id != ctx.guild.owner_id and m.top_role < ctx.author.top_role and m.top_role < ctx.guild.me.top_role]
        candidates.sort(key=lambda m: m.joined_at or utcnow(), reverse=True)
        targets = candidates[:count]
        if not targets:
            return await ctx.warn("No eligible recently joined members were found.")
        banned = 0
        for member in targets:
            try:
                await member.ban(reason=f"{reason[:400]} | Recent-ban by {ctx.author}", delete_message_seconds=0)
                banned += 1
            except (discord.Forbidden, discord.HTTPException):
                continue
        return await ctx.approve(f"**Banned {banned} of {len(targets)}** selected recently joined members.")

    @command(name="drag", aliases=["d"], description="Move members from your voice channel to another.")
    @has_permissions(move_members=True)
    async def drag(self, ctx: Context, members: str, channel: VoiceChannel):
        if not ctx.author.voice or not ctx.author.voice.channel:
            return await ctx.warn("Join a **voice channel** first.")
        if channel.guild != ctx.guild:
            return await ctx.warn("Choose a voice channel in this server.")
        source = ctx.author.voice.channel
        targets = [m for m in source.members if m != ctx.author and (members.lower() in {"all", "everyone", "members"} or str(m.id) in members or m.name.lower() in members.lower() or m.mention in members)]
        if not targets:
            return await ctx.warn("No matching members were found in your voice channel.")
        moved = 0
        for member in targets:
            try:
                await member.move_to(channel, reason=f"Voice members moved by {ctx.author}")
                moved += 1
            except (discord.Forbidden, discord.HTTPException):
                continue
        return await ctx.approve(f"Moved **{moved}** member(s) to {channel.mention}.")

    @command(name="permissions", aliases=["perms"], description="Check a member's or channel's permissions.")
    @has_permissions(manage_roles=True)
    async def permissions(self, ctx: Context, member: Member = None, channel: discord.TextChannel = None):
        member = member or ctx.author
        channel = channel or ctx.channel
        perms = channel.permissions_for(member)
        enabled = [name.replace('_', ' ').title() for name, value in perms if value]
        description = ", ".join(enabled[:60]) or "No permissions granted."
        return await ctx.send(embed=Embed(title=f"Permissions for {member}", description=description[:4000], color=COLORS.neutral))

    @group(name="slowmode", invoke_without_command=True, description="Manage channel slowmode.")
    @has_permissions(manage_channels=True)
    async def slowmode(self, ctx: Context):
        return await ctx.send_help(ctx.command)

    @slowmode.command(name="on", description="Enable slowmode in a channel.")
    @has_permissions(manage_channels=True)
    async def slowmode_on(self, ctx: Context, delay_time: int, channel: TextChannel = None):
        channel = channel or ctx.channel
        if not 0 <= delay_time <= 21600:
            return await ctx.warn("Slowmode must be between **0 and 21600 seconds**.")
        try:
            await channel.edit(slowmode_delay=delay_time, reason=f"Slowmode enabled by {ctx.author}")
        except discord.Forbidden:
            return await ctx.warn("I do not have permission to change this channel's **slowmode**.")
        return await ctx.approve(f"Slowmode for {channel.mention} is now **{delay_time} second(s)**.")

    @slowmode.command(name="off", description="Disable slowmode in a channel.")
    @has_permissions(manage_channels=True)
    async def slowmode_off(self, ctx: Context, channel: TextChannel = None):
        channel = channel or ctx.channel
        try:
            await channel.edit(slowmode_delay=0, reason=f"Slowmode disabled by {ctx.author}")
        except discord.Forbidden:
            return await ctx.warn("I do not have permission to change this channel's **slowmode**.")
        return await ctx.approve(f"Slowmode has been **disabled** in {channel.mention}.")

    @group(name="thread", invoke_without_command=True, description="Manage threads and forum posts.")
    @has_permissions(manage_threads=True)
    async def thread(self, ctx: Context):
        return await ctx.send_help(ctx.command)

    @thread.command(name="lock", aliases=["close"], description="Lock a thread.")
    @has_permissions(manage_threads=True)
    async def thread_lock(self, ctx: Context, thread: discord.Thread, *, reason: str = "Locked by a moderator"):
        try:
            await thread.edit(locked=True, reason=reason[:500])
        except discord.Forbidden:
            return await ctx.warn("I do not have permission to **lock** that thread.")
        return await ctx.approve(f"{thread.mention} has been **locked**.")

    @thread.command(name="unlock", aliases=["reopen"], description="Unlock a thread.")
    @has_permissions(manage_threads=True)
    async def thread_unlock(self, ctx: Context, thread: discord.Thread, *, reason: str = "Unlocked by a moderator"):
        try:
            await thread.edit(locked=False, reason=reason[:500])
        except discord.Forbidden:
            return await ctx.warn("I do not have permission to **unlock** that thread.")
        return await ctx.approve(f"{thread.mention} has been **unlocked**.")

    @thread.command(name="rename", description="Rename a thread.")
    @has_permissions(manage_threads=True)
    async def thread_rename(self, ctx: Context, thread: discord.Thread, *, new_name: str):
        try:
            await thread.edit(name=new_name[:100], reason=f"Renamed by {ctx.author}")
        except discord.Forbidden:
            return await ctx.warn("I do not have permission to **rename** that thread.")
        return await ctx.approve(f"Thread renamed to **{new_name[:100]}**.")

    @thread.command(name="add", description="Add a member to a thread.")
    @has_permissions(manage_threads=True)
    async def thread_add(self, ctx: Context, thread: discord.Thread, member: Member):
        try:
            await thread.add_user(member)
        except discord.HTTPException:
            return await ctx.warn("I could not **add** that member to the thread.")
        return await ctx.approve(f"Added {member.mention} to {thread.mention}.")

    @thread.command(name="remove", description="Remove a member from a thread.")
    @has_permissions(manage_threads=True)
    async def thread_remove(self, ctx: Context, thread: discord.Thread, member: Member):
        try:
            await thread.remove_user(member)
        except discord.HTTPException:
            return await ctx.warn("I could not **remove** that member from the thread.")
        return await ctx.approve(f"Removed {member.mention} from {thread.mention}.")

    @purge.command(name="contains", description="Purge messages containing a substring.")
    @has_permissions(manage_messages=True)
    async def purge_contains(self, ctx: Context, *, substring: str):
        if not substring:
            return await ctx.warn("Provide a **substring** to search for.")
        deleted = await ctx.channel.purge(limit=100, check=lambda m: not m.pinned and substring.casefold() in m.content.casefold(), reason=f"Purged by {ctx.author}")
        return await ctx.approve(f"Deleted **{len(deleted)}** matching message(s).")

    @purge.command(name="startswith", description="Purge messages starting with a substring.")
    @has_permissions(manage_messages=True)
    async def purge_startswith(self, ctx: Context, *, substring: str):
        deleted = await ctx.channel.purge(limit=100, check=lambda m: not m.pinned and m.content.casefold().startswith(substring.casefold()), reason=f"Purged by {ctx.author}")
        return await ctx.approve(f"Deleted **{len(deleted)}** matching message(s).")

    @purge.command(name="endswith", description="Purge messages ending with a substring.")
    @has_permissions(manage_messages=True)
    async def purge_endswith(self, ctx: Context, *, substring: str):
        deleted = await ctx.channel.purge(limit=100, check=lambda m: not m.pinned and m.content.casefold().endswith(substring.casefold()), reason=f"Purged by {ctx.author}")
        return await ctx.approve(f"Deleted **{len(deleted)}** matching message(s).")

    @purge.command(name="embeds", aliases=["embed"], description="Purge messages containing embeds.")
    @has_permissions(manage_messages=True)
    async def purge_embeds(self, ctx: Context, amount: int = 15):
        if not 1 <= amount <= 100:
            return await ctx.warn("Choose an amount between **1 and 100**.")
        deleted = await ctx.channel.purge(limit=amount, check=lambda m: not m.pinned and bool(m.embeds), reason=f"Purged by {ctx.author}")
        return await ctx.approve(f"Deleted **{len(deleted)}** message(s) containing embeds.")

    @purge.command(name="emotes", aliases=["emote"], description="Purge messages containing custom emotes.")
    @has_permissions(manage_messages=True)
    async def purge_emotes(self, ctx: Context, amount: int = 15):
        if not 1 <= amount <= 100:
            return await ctx.warn("Choose an amount between **1 and 100**.")
        pattern = re.compile(r"<a?:[A-Za-z0-9_]+:\\d+>")
        deleted = await ctx.channel.purge(limit=amount, check=lambda m: not m.pinned and bool(pattern.search(m.content)), reason=f"Purged by {ctx.author}")
        return await ctx.approve(f"Deleted **{len(deleted)}** message(s) containing custom emotes.")

    @purge.command(name="emoji", aliases=["emojis"], description="Purge messages containing Unicode emoji.")
    @has_permissions(manage_messages=True)
    async def purge_emoji(self, ctx: Context, amount: int = 15):
        if not 1 <= amount <= 100:
            return await ctx.warn("Choose an amount between **1 and 100**.")
        deleted = await ctx.channel.purge(limit=amount, check=lambda m: not m.pinned and any(ord(ch) > 0x1F000 for ch in m.content), reason=f"Purged by {ctx.author}")
        return await ctx.approve(f"Deleted **{len(deleted)}** message(s) containing emoji.")

    @purge.command(name="webhooks", description="Purge messages sent by webhooks.")
    @has_permissions(manage_messages=True)
    async def purge_webhooks(self, ctx: Context, amount: int = 15):
        if not 1 <= amount <= 100:
            return await ctx.warn("Choose an amount between **1 and 100**.")
        deleted = await ctx.channel.purge(limit=amount, check=lambda m: not m.pinned and m.webhook_id is not None, reason=f"Purged by {ctx.author}")
        return await ctx.approve(f"Deleted **{len(deleted)}** webhook message(s).")

    @purge.command(name="activity", aliases=["activities"], description="Purge activity messages.")
    @has_permissions(manage_messages=True)
    async def purge_activity(self, ctx: Context, amount: int = 15):
        if not 1 <= amount <= 100:
            return await ctx.warn("Choose an amount between **1 and 100**.")
        deleted = await ctx.channel.purge(limit=amount, check=lambda m: not m.pinned and (m.type != discord.MessageType.default or m.activity is not None), reason=f"Purged by {ctx.author}")
        return await ctx.approve(f"Deleted **{len(deleted)}** activity message(s).")



class NukeConfirm(View):
    def __init__(self, ctx: Context, channel: TextChannel):
        super().__init__()
        self.ctx = ctx
        self.channel = channel
        self.message = None

    async def send_confirmation(self):
        embed = Embed(
            title="",
            description=f"Are you sure you want to nuke {self.channel.mention}?",
            color=COLORS.neutral,
        )
        self.message = await self.ctx.send(embed=embed, view=self)

    @discord.ui.button(label="Yes", style=discord.ButtonStyle.green)
    async def confirm(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ):
        if interaction.user != self.ctx.author:
            await interaction.response.send_message(
                "You cannot confirm this action.", ephemeral=True
            )
            return

        nukedchannel = await self.channel.clone()

        await nukedchannel.edit(
            position=self.channel.position,
            topic=self.channel.topic,  # type: ignore
            overwrites=self.channel.overwrites,
        )
        await self.ctx.bot.pool.execute(
            "UPDATE welcome SET channel_id = $1 WHERE channel_id = $2",
            nukedchannel.id,
            self.channel.id,
        )
        moved = await self.ctx.bot.pool.fetch(
            "UPDATE sticky_messages SET channel_id = $1 WHERE channel_id = $2 RETURNING *",
            nukedchannel.id,
            self.channel.id,
        )
        # The sticky cache is keyed by channel, so move the entries with the rows.
        for row in moved:
            self.ctx.bot.sticky_cache.pop((row["guild_id"], self.channel.id), None)
            self.ctx.bot.sticky_cache[(row["guild_id"], nukedchannel.id)] = dict(row)
        await self.channel.delete()
        await nukedchannel.send(f"First!")

        if self.message:
            await self.message.delete()
        self.stop()

    @button(label="No", style=discord.ButtonStyle.red)  # type: ignore
    async def no_button(self, button: Button, interaction: Interaction):
        if interaction.user != self.ctx.author:
            await interaction.response.send_message(
                "You cannot cancel this action.", ephemeral=True
            )
            return
        await self.ctx.approve(f"Nuke action has been **cancelled**.")
        if self.message:
            await self.message.delete()
        self.stop()
