"""VoiceMaster temporary voice channels adapted for Borebot."""
from __future__ import annotations

import re
from contextlib import suppress

import discord
from discord import Embed, Interaction
from discord.ext import commands
from discord.ext.commands import BucketType, CommandError, cooldown, group, Cog
from discord.utils import format_dt

from base.bore import Bot
from base.config import COLORS, EMOJIS
from base.context import Context
from base.managers.types import CogMeta
from base.managers.predicates import has_permissions


REGIONS = {
    "brazil", "hongkong", "india", "japan", "rotterdam", "singapore",
    "southafrica", "sydney", "us-central", "us-east", "us-south", "us-west",
}
ACTIVITIES = [
    ("Watch Together", 880218394199220334, "📺"),
    ("Poker Night", 755827207812677713, "🃏"),
    ("Chess in the Park", 832012774040141894, "♟️"),
    ("Checkers in the Park", 832013003968348200, "🔴"),
    ("Sketch Heads", 902271654783242291, "✏️"),
    ("Gartic Phone", 1007373802981822582, "🎨"),
]


def _ephemeral_embed(interaction: Interaction, text: str, *, style: str = "approve") -> Embed:
    color, emoji = {
        "approve": (COLORS.approve, EMOJIS.APPROVE),
        "warn": (COLORS.warn, EMOJIS.WARN),
    }.get(style, (COLORS.neutral, ""))
    prefix = f"{emoji} " if emoji else ""
    return Embed(color=color, description=f"{prefix}{interaction.user.mention}: {text}")


async def _ephemeral(interaction: Interaction, text: str, *, style: str = "approve", view=None):
    embed = _ephemeral_embed(interaction, text, style=style)
    if interaction.response.is_done():
        return await interaction.followup.send(embed=embed, view=view, ephemeral=True)
    return await interaction.response.send_message(embed=embed, view=view, ephemeral=True)


def parse_bitrate(value: str) -> int:
    match = re.fullmatch(r"\s*(\d{1,3})\s*(?:k(?:bps)?|kbps)?\s*", value.lower())
    if not match:
        raise commands.BadArgument("Enter a bitrate such as `64`, `80kbps`, or `96k`.")
    return int(match.group(1))


class DisconnectMembers(discord.ui.Select):
    def __init__(self, bot: Bot, member: discord.Member):
        self.bot = bot
        self.member = member
        self.channel = member.voice.channel
        options = [
            discord.SelectOption(label=str(m)[:100], value=str(m.id), description=f"ID: {m.id}")
            for m in self.channel.members if not m.bot and m.id != member.id
        ][:25]
        super().__init__(placeholder="Choose members to disconnect…", min_values=1,
                         max_values=max(1, len(options)), options=options)

    async def callback(self, interaction: Interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        if not interaction.guild or not isinstance(interaction.user, discord.Member) or not interaction.user.voice:
            return await _ephemeral(interaction, "Join your VoiceMaster channel first.", style="warn")
        if interaction.user.voice.channel.id != self.channel.id:
            return await _ephemeral(interaction, "You must still be in the channel this menu was opened for.", style="warn")
        owner_id = await self.bot.pool.fetchval("SELECT owner_id FROM voicemaster_channels WHERE guild_id = $1 AND channel_id = $2", interaction.guild.id, self.channel.id)
        if owner_id != interaction.user.id:
            return await _ephemeral(interaction, "You do not own this VoiceMaster channel.", style="warn")
        done, failed = 0, 0
        guild = interaction.guild
        if guild is None:
            return await _ephemeral(interaction, "This can only be used in a server.", style="warn")
        for raw_id in self.values:
            member = guild.get_member(int(raw_id))
            if not member or member == interaction.user or not member.voice or member.voice.channel != self.channel:
                failed += 1
                continue
            try:
                await member.move_to(None, reason=f"VoiceMaster: disconnected by {interaction.user}")
                done += 1
            except (discord.HTTPException, discord.Forbidden):
                failed += 1
        await _ephemeral(interaction, f"Disconnected **{done}** member(s); **{failed}** failed.")


class ActivitySelect(discord.ui.Select):
    def __init__(self, bot: Bot, member: discord.Member):
        self.bot = bot
        self.member = member
        options = [discord.SelectOption(label=name, value=str(app_id), emoji=emoji) for name, app_id, emoji in ACTIVITIES]
        super().__init__(placeholder="Choose a voice activity…", min_values=1, max_values=1, options=options)

    async def callback(self, interaction: Interaction):
        # Ack first: the DB lookup + invite creation can take >3s, and an
        # unacknowledged interaction just spins on "thinking" in the client.
        await interaction.response.defer(ephemeral=True, thinking=True)
        if not interaction.guild or not isinstance(interaction.user, discord.Member) or not interaction.user.voice:
            return await _ephemeral(interaction, "Join your VoiceMaster channel first.", style="warn")
        channel = interaction.user.voice.channel
        owner_id = await self.bot.pool.fetchval("SELECT owner_id FROM voicemaster_channels WHERE guild_id = $1 AND channel_id = $2", interaction.guild.id, channel.id)
        if owner_id != interaction.user.id:
            return await _ephemeral(interaction, "You do not own this VoiceMaster channel.", style="warn")
        try:
            invite = await channel.create_invite(
                max_age=0, target_type=discord.InviteTarget.embedded_application,
                target_application_id=int(self.values[0]),
                reason=f"VoiceMaster: {interaction.user} started an activity",
            )
        except Exception:
            return await _ephemeral(interaction, "I couldn't create an invite for that activity. Check my channel permissions and try again.", style="warn")
        await _ephemeral(interaction, f"[Click here to join the activity]({invite})")


class Interface(discord.ui.View):
    """Persistent button interface; ownership is verified for every interaction."""
    def __init__(self, bot: Bot):
        self.bot = bot
        super().__init__(timeout=None)

    async def valid_owner(self, interaction: Interaction, *, allow_claim: bool = False) -> bool:
        if not interaction.guild or not isinstance(interaction.user, discord.Member):
            await _ephemeral(interaction, "This interface only works inside a server.", style="warn")
            return False
        member = interaction.user
        if not member.voice or not member.voice.channel:
            await _ephemeral(interaction, "Join a voice channel first.", style="warn")
            return False
        channel = member.voice.channel
        owner_id = await self.bot.pool.fetchval(
            "SELECT owner_id FROM voicemaster_channels WHERE guild_id = $1 AND channel_id = $2",
            interaction.guild.id, channel.id,
        )
        if owner_id is None:
            await _ephemeral(interaction, "You're not in a VoiceMaster channel.", style="warn")
            return False
        if allow_claim:
            if member.id == owner_id:
                await _ephemeral(interaction, "You already own this voice channel.", style="warn")
                return False
            if any(m.id == owner_id for m in channel.members):
                await _ephemeral(interaction, "The current owner is still in this channel.", style="warn")
                return False
            return True
        if member.id != owner_id:
            await _ephemeral(interaction, "You don't own this voice channel.", style="warn")
            return False
        return True

    async def respond(self, interaction: Interaction, text: str, *, ok: bool = True):
        await _ephemeral(interaction, text, style="approve" if ok else "warn")

    @discord.ui.button(label="Lock", emoji=EMOJIS.VOICEMASTER.LOCK, style=discord.ButtonStyle.secondary, custom_id="voicemaster:lock")
    async def lock(self, interaction: Interaction, button: discord.ui.Button):
        if not await self.valid_owner(interaction): return
        await interaction.user.voice.channel.set_permissions(interaction.guild.default_role, connect=False, reason=f"VoiceMaster: locked by {interaction.user}")
        await self.respond(interaction, "Your voice channel is now locked.")

    @discord.ui.button(label="Unlock", emoji=EMOJIS.VOICEMASTER.UNLOCK, style=discord.ButtonStyle.secondary, custom_id="voicemaster:unlock")
    async def unlock(self, interaction: Interaction, button: discord.ui.Button):
        if not await self.valid_owner(interaction): return
        await interaction.user.voice.channel.set_permissions(interaction.guild.default_role, connect=None, reason=f"VoiceMaster: unlocked by {interaction.user}")
        await self.respond(interaction, "Your voice channel is now unlocked.")

    @discord.ui.button(label="Hide", emoji=EMOJIS.VOICEMASTER.GHOST, style=discord.ButtonStyle.secondary, custom_id="voicemaster:ghost")
    async def ghost(self, interaction: Interaction, button: discord.ui.Button):
        if not await self.valid_owner(interaction): return
        await interaction.user.voice.channel.set_permissions(interaction.guild.default_role, view_channel=False, reason=f"VoiceMaster: hidden by {interaction.user}")
        await self.respond(interaction, "Your voice channel is now hidden.")

    @discord.ui.button(label="Reveal", emoji=EMOJIS.VOICEMASTER.REVEAL, style=discord.ButtonStyle.secondary, custom_id="voicemaster:reveal")
    async def reveal(self, interaction: Interaction, button: discord.ui.Button):
        if not await self.valid_owner(interaction): return
        await interaction.user.voice.channel.set_permissions(interaction.guild.default_role, view_channel=None, reason=f"VoiceMaster: revealed by {interaction.user}")
        await self.respond(interaction, "Your voice channel is now visible.")

    @discord.ui.button(label="Claim", emoji=EMOJIS.VOICEMASTER.CLAIM, style=discord.ButtonStyle.secondary, custom_id="voicemaster:claim")
    async def claim(self, interaction: Interaction, button: discord.ui.Button):
        if not await self.valid_owner(interaction, allow_claim=True): return
        member = interaction.user
        channel = member.voice.channel
        await self.bot.pool.execute("UPDATE voicemaster_channels SET owner_id = $1 WHERE guild_id = $2 AND channel_id = $3", member.id, interaction.guild.id, channel.id)
        if channel.name.endswith("'s channel") or channel.name.endswith("channel"):
            with suppress(discord.HTTPException): await channel.edit(name=f"{member.display_name}'s channel")
        await self.respond(interaction, "You are now the owner of this voice channel.")

    @discord.ui.button(label="Disconnect", emoji=EMOJIS.VOICEMASTER.HAMMER, style=discord.ButtonStyle.secondary, custom_id="voicemaster:disconnect")
    async def disconnect(self, interaction: Interaction, button: discord.ui.Button):
        if not await self.valid_owner(interaction): return
        channel = interaction.user.voice.channel
        options = [discord.SelectOption(label=str(m)[:100], value=str(m.id), description=f"ID: {m.id}") for m in channel.members if not m.bot and m.id != interaction.user.id][:25]
        if not options:
            return await self.respond(interaction, "There are no other members to disconnect.", ok=False)
        view = discord.ui.View(timeout=120)
        view.add_item(DisconnectMembers(self.bot, interaction.user))
        await _ephemeral(interaction, "Choose members to disconnect:", style="info", view=view)

    @discord.ui.button(label="Activity", emoji=EMOJIS.VOICEMASTER.ACTIVITY, style=discord.ButtonStyle.secondary, custom_id="voicemaster:activity")
    async def activity(self, interaction: Interaction, button: discord.ui.Button):
        if not await self.valid_owner(interaction): return
        view = discord.ui.View(timeout=120)
        view.add_item(ActivitySelect(self.bot, interaction.user))
        await _ephemeral(interaction, "Choose an activity to start:", style="info", view=view)

    @discord.ui.button(label="Info", emoji=EMOJIS.VOICEMASTER.INFORMATION, style=discord.ButtonStyle.secondary, custom_id="voicemaster:information")
    async def information(self, interaction: Interaction, button: discord.ui.Button):
        if not await self.valid_owner(interaction): return
        channel = interaction.user.voice.channel
        owner_id = await self.bot.pool.fetchval("SELECT owner_id FROM voicemaster_channels WHERE guild_id = $1 AND channel_id = $2", interaction.guild.id, channel.id)
        embed = Embed(title=channel.name, description=(f"**Owner:** <@{owner_id}> (`{owner_id}`)\n**Locked:** {'Yes' if channel.permissions_for(interaction.guild.default_role).connect is False else 'No'}\n**Created:** {format_dt(channel.created_at, style='R')}\n**Bitrate:** {channel.bitrate // 1000} kbps\n**Connected:** {len(channel.members)}" + (f" / {channel.user_limit}" if channel.user_limit else "")), color=discord.Color.blurple())
        roles = [target.mention for target, ow in channel.overwrites.items() if isinstance(target, discord.Role) and ow.connect is True]
        members = [target.mention for target, ow in channel.overwrites.items() if isinstance(target, discord.Member) and ow.connect is True and target != interaction.user]
        if roles: embed.add_field(name="Permitted roles", value=", ".join(roles)[:1024], inline=False)
        if members: embed.add_field(name="Permitted members", value=", ".join(members)[:1024], inline=False)
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @discord.ui.button(label="Limit +", emoji=EMOJIS.VOICEMASTER.INCREASE, style=discord.ButtonStyle.secondary, custom_id="voicemaster:increase")
    async def increase(self, interaction: Interaction, button: discord.ui.Button):
        if not await self.valid_owner(interaction): return
        channel = interaction.user.voice.channel
        limit = channel.user_limit or 0
        if limit >= 99: return await self.respond(interaction, "Channel limit cannot exceed 99 members.", ok=False)
        await channel.edit(user_limit=limit + 1, reason=f"VoiceMaster: limit increased by {interaction.user}")
        await self.respond(interaction, f"Channel limit updated to {limit + 1}.")

    @discord.ui.button(label="Limit −", emoji=EMOJIS.VOICEMASTER.DECREASE, style=discord.ButtonStyle.secondary, custom_id="voicemaster:decrease")
    async def decrease(self, interaction: Interaction, button: discord.ui.Button):
        if not await self.valid_owner(interaction): return
        channel = interaction.user.voice.channel
        limit = channel.user_limit or 0
        if limit == 0: return await self.respond(interaction, "The channel already has no member limit.", ok=False)
        await channel.edit(user_limit=limit - 1, reason=f"VoiceMaster: limit decreased by {interaction.user}")
        await self.respond(interaction, "Member limit removed." if limit == 1 else f"Channel limit updated to {limit - 1}.")


class VoiceMaster(CogMeta):
    def __init__(self, bot: Bot):
        super().__init__(bot)
        self.bot.add_view(Interface(bot))
        # Voice state updates fire for every member in every guild. Caching the
        # config row (including "this guild has none") keeps that off the pool.
        self._config_cache: dict[int, object] = {}

    async def _ensure_tables(self):
        await self.bot.pool.execute("""
            CREATE TABLE IF NOT EXISTS voicemaster_configuration (
                guild_id BIGINT PRIMARY KEY,
                category_id BIGINT,
                interface_id BIGINT,
                channel_id BIGINT,
                role_id BIGINT,
                region TEXT,
                bitrate INTEGER
            )
        """)
        await self.bot.pool.execute("""
            CREATE TABLE IF NOT EXISTS voicemaster_channels (
                guild_id BIGINT NOT NULL,
                channel_id BIGINT PRIMARY KEY,
                owner_id BIGINT NOT NULL
            )
        """)

    async def _config(self, guild_id: int):
        if guild_id not in self._config_cache:
            self._config_cache[guild_id] = await self.bot.pool.fetchrow(
                "SELECT * FROM voicemaster_configuration WHERE guild_id = $1", guild_id
            )
        return self._config_cache[guild_id]

    def _forget_config(self, guild_id: int) -> None:
        self._config_cache.pop(guild_id, None)

    async def _owned_channel(self, ctx: Context) -> discord.VoiceChannel:
        if not ctx.guild or not ctx.author.voice or not ctx.author.voice.channel:
            raise CommandError("You're not connected to a voice channel.")
        channel = ctx.author.voice.channel
        owner_id = await self.bot.pool.fetchval("SELECT owner_id FROM voicemaster_channels WHERE guild_id = $1 AND channel_id = $2", ctx.guild.id, channel.id)
        if owner_id is None:
            raise CommandError("You're not in a VoiceMaster channel.")
        if owner_id != ctx.author.id:
            raise CommandError("You don't own this voice channel.")
        return channel

    async def cog_load(self):
        # Database pool is initialized after extensions load in Borebot, so cleanup is deferred.
        return

    @commands.Cog.listener()
    async def on_ready(self):
        await self._ensure_tables()
        self._config_cache.clear()
        rows = await self.bot.pool.fetch("SELECT guild_id, channel_id FROM voicemaster_channels")
        stale = []
        for row in rows:
            channel = self.bot.get_channel(row["channel_id"])
            if isinstance(channel, discord.VoiceChannel) and not channel.members:
                with suppress(discord.HTTPException): await channel.delete(reason="VoiceMaster: removed empty channel during startup cleanup")
                stale.append(row["channel_id"])
            elif channel is None:
                stale.append(row["channel_id"])

        if stale:
            await self.bot.pool.execute(
                "DELETE FROM voicemaster_channels WHERE channel_id = ANY($1)", stale
            )

    async def _create_channel(
        self,
        member: discord.Member,
        config,
        join_channel: discord.VoiceChannel,
        role,
    ) -> None:
        bitrate = min(int(config["bitrate"] or member.guild.bitrate_limit), int(member.guild.bitrate_limit))
        category = member.guild.get_channel(config["category_id"]) if config["category_id"] else join_channel.category
        channel = None
        try:
            channel = await member.guild.create_voice_channel(
                name=f"{member.display_name}'s channel", category=category,
                bitrate=max(8000, bitrate), rtc_region=config["region"] or None,
                reason=f"VoiceMaster: created channel for {member}",
            )
            await member.move_to(channel, reason="VoiceMaster: moved to personal channel")
        except discord.HTTPException:
            if channel is not None:
                with suppress(discord.HTTPException):
                    await channel.delete(reason="VoiceMaster: failed to move member")
            return

        await channel.set_permissions(member, view_channel=True, connect=True, reason="VoiceMaster: channel owner permissions")
        await self.bot.pool.execute(
            "INSERT INTO voicemaster_channels (guild_id, channel_id, owner_id) VALUES ($1, $2, $3) "
            "ON CONFLICT (channel_id) DO UPDATE SET owner_id = EXCLUDED.owner_id",
            member.guild.id, channel.id, member.id,
        )
        if role and role not in member.roles:
            with suppress(discord.HTTPException):
                await member.add_roles(role, reason="VoiceMaster: default voice role")

    @Cog.listener()
    async def on_voice_state_update(self, member: discord.Member, before: discord.VoiceState, after: discord.VoiceState):
        if member.bot:
            return

        config = await self._config(member.guild.id)
        if config is None:
            return

        role = member.guild.get_role(config["role_id"]) if config["role_id"] else None

        if after.channel and (before.channel is None or before.channel.id != after.channel.id):
            if config["channel_id"] == after.channel.id:
                owned = await self.bot.pool.fetchval(
                    "SELECT channel_id FROM voicemaster_channels WHERE guild_id = $1 AND channel_id = $2",
                    member.guild.id, after.channel.id,
                )
                if owned is None:
                    await self._create_channel(member, config, after.channel, role)
            else:
                managed = await self.bot.pool.fetchval(
                    "SELECT channel_id FROM voicemaster_channels WHERE guild_id = $1 AND channel_id = $2",
                    member.guild.id, after.channel.id,
                )
                if managed and role and role not in member.roles:
                    with suppress(discord.HTTPException):
                        await member.add_roles(role, reason="VoiceMaster: entered temporary voice channel")

        if before.channel and (after.channel is None or before.channel.id != after.channel.id):
            owner_id = await self.bot.pool.fetchval(
                "SELECT owner_id FROM voicemaster_channels WHERE guild_id = $1 AND channel_id = $2",
                member.guild.id, before.channel.id,
            )
            if owner_id is None:
                return

            if role and role in member.roles:
                with suppress(discord.HTTPException):
                    await member.remove_roles(role, reason="VoiceMaster: left voice channel")

            # Forget the channel only once nobody is left in it. An owner who
            # steps out while others stay keeps the channel and its owner row.
            if not any(not m.bot for m in before.channel.members):
                await self.bot.pool.execute(
                    "DELETE FROM voicemaster_channels WHERE guild_id = $1 AND channel_id = $2",
                    member.guild.id, before.channel.id,
                )
                with suppress(discord.HTTPException):
                    await before.channel.delete(reason="VoiceMaster: empty temporary channel")

    @group(name="voicemaster", aliases=["voice", "vm", "vc"], invoke_without_command=True, description="Create and manage temporary voice channels")
    async def voicemaster(self, ctx: Context):
        await ctx.send_help(ctx.command)

    def _interface_embed(self, guild: discord.Guild) -> Embed:
        embed = Embed(title="VoiceMaster Interface", description="Use these buttons to manage your temporary voice channel.", color=discord.Color.blurple())
        embed.set_author(name=guild.name, icon_url=guild.icon.url if guild.icon else None)
        embed.set_thumbnail(url=self.bot.user.display_avatar.url)
        vm = EMOJIS.VOICEMASTER
        embed.add_field(name="Controls", value=f"{vm.LOCK} Lock\n{vm.UNLOCK} Unlock\n{vm.GHOST} Hide\n{vm.REVEAL} Reveal\n{vm.CLAIM} Claim\n{vm.HAMMER} Disconnect\n{vm.ACTIVITY} Activity\n{vm.INFORMATION} Info\n{vm.INCREASE} Increase limit\n{vm.DECREASE} Decrease limit", inline=False)
        return embed

    @voicemaster.command(name="setup")
    @has_permissions(manage_guild=True)
    @cooldown(1, 30, BucketType.guild)
    async def voicemaster_setup(self, ctx: Context):
        await self._ensure_tables()
        if await self._config(ctx.guild.id):
            return await ctx.warn("VoiceMaster is already configured. Run `voicemaster reset` first to replace the setup.")
        category = await ctx.guild.create_category("Voice Channels", reason="VoiceMaster setup")
        interface_channel = await category.create_text_channel("interface", reason="VoiceMaster setup")
        join_channel = await category.create_voice_channel("Join to Create", reason="VoiceMaster setup")
        await interface_channel.send(embed=self._interface_embed(ctx.guild), view=Interface(self.bot))
        await self.bot.pool.execute("INSERT INTO voicemaster_configuration (guild_id, category_id, interface_id, channel_id) VALUES ($1, $2, $3, $4)", ctx.guild.id, category.id, interface_channel.id, join_channel.id)
        self._forget_config(ctx.guild.id)
        await ctx.approve("VoiceMaster setup is complete. Join **Join to Create** to create a temporary voice channel.")

    @voicemaster.command(name="interface", aliases=["panel"])
    @has_permissions(manage_guild=True)
    async def voicemaster_interface(self, ctx: Context):
        await self._ensure_tables()
        await ctx.channel.send(embed=self._interface_embed(ctx.guild), view=Interface(self.bot))
        await ctx.approve("VoiceMaster interface sent to this channel.")

    @voicemaster.command(name="reset", aliases=["resetserver"])
    @has_permissions(manage_guild=True)
    @cooldown(1, 60, BucketType.guild)
    async def voicemaster_reset(self, ctx: Context):
        await self._ensure_tables()
        config = await self._config(ctx.guild.id)
        if not config: return await ctx.warn("This server is not configured for VoiceMaster.")
        rows = await self.bot.pool.fetch("DELETE FROM voicemaster_channels WHERE guild_id = $1 RETURNING channel_id", ctx.guild.id)
        for row in rows:
            channel = ctx.guild.get_channel(row["channel_id"])
            if channel:
                with suppress(discord.HTTPException): await channel.delete(reason="VoiceMaster reset")
        await self.bot.pool.execute("DELETE FROM voicemaster_configuration WHERE guild_id = $1", ctx.guild.id)
        self._forget_config(ctx.guild.id)
        for channel_id in (config["interface_id"], config["channel_id"]):
            channel = ctx.guild.get_channel(channel_id) if channel_id else None
            if channel:
                with suppress(discord.HTTPException): await channel.delete(reason="VoiceMaster reset")
        category = ctx.guild.get_channel(config["category_id"]) if config["category_id"] else None
        if isinstance(category, discord.CategoryChannel) and not category.channels:
            with suppress(discord.HTTPException): await category.delete(reason="VoiceMaster reset")
        await ctx.approve("VoiceMaster configuration has been reset.")

    @voicemaster.command(name="category")
    @has_permissions(manage_guild=True)
    async def voicemaster_category(self, ctx: Context, *, channel: discord.CategoryChannel):
        await self._ensure_tables()
        status = await self.bot.pool.execute("UPDATE voicemaster_configuration SET category_id = $1 WHERE guild_id = $2", channel.id, ctx.guild.id)
        if status.endswith("0"): return await ctx.warn("Run `voicemaster setup` before configuring the category.")
        self._forget_config(ctx.guild.id)
        await ctx.approve(f"New temporary voice channels will be created in {channel.mention}.")

    @voicemaster.command(name="defaultrole", aliases=["role"])
    @has_permissions(manage_guild=True, manage_roles=True)
    async def voicemaster_defaultrole(self, ctx: Context, *, role: discord.Role):
        await self._ensure_tables()
        status = await self.bot.pool.execute("UPDATE voicemaster_configuration SET role_id = $1 WHERE guild_id = $2", role.id, ctx.guild.id)
        if status.endswith("0"): return await ctx.warn("Run `voicemaster setup` first.")
        self._forget_config(ctx.guild.id)
        await ctx.approve(f"{role.mention} will be assigned while members are in temporary voice channels.")

    @voicemaster.command(name="defaultregion", aliases=["region"])
    @has_permissions(manage_guild=True)
    async def voicemaster_defaultregion(self, ctx: Context, region: str):
        await self._ensure_tables()
        region = region.lower().replace("_", "-")
        if region not in REGIONS: return await ctx.warn("Invalid region. Valid options: " + ", ".join(sorted(REGIONS)))
        status = await self.bot.pool.execute("UPDATE voicemaster_configuration SET region = $1 WHERE guild_id = $2", region, ctx.guild.id)
        if status.endswith("0"): return await ctx.warn("Run `voicemaster setup` first.")
        self._forget_config(ctx.guild.id)
        await ctx.approve(f"Default voice region set to `{region}`.")

    @voicemaster.command(name="defaultbitrate", aliases=["bitrate-default"])
    @has_permissions(manage_guild=True)
    async def voicemaster_defaultbitrate(self, ctx: Context, bitrate: str):
        await self._ensure_tables()
        try: value = parse_bitrate(bitrate) * 1000
        except commands.BadArgument as exc: return await ctx.warn(str(exc))
        if value < 8000 or value > ctx.guild.bitrate_limit: return await ctx.warn(f"Bitrate must be between 8 and {ctx.guild.bitrate_limit // 1000} kbps in this server.")
        status = await self.bot.pool.execute("UPDATE voicemaster_configuration SET bitrate = $1 WHERE guild_id = $2", value, ctx.guild.id)
        if status.endswith("0"): return await ctx.warn("Run `voicemaster setup` first.")
        self._forget_config(ctx.guild.id)
        await ctx.approve(f"Default voice channel bitrate set to **{value // 1000} kbps**.")

    @voicemaster.command(name="configuration", aliases=["config", "show", "view", "info"])
    async def voicemaster_configuration(self, ctx: Context):
        if not ctx.author.voice or not ctx.author.voice.channel: return await ctx.warn("Join a voice channel first.")
        channel = ctx.author.voice.channel
        owner_id = await self.bot.pool.fetchval("SELECT owner_id FROM voicemaster_channels WHERE guild_id = $1 AND channel_id = $2", ctx.guild.id, channel.id)
        if owner_id is None: return await ctx.warn("You're not in a VoiceMaster channel.")
        embed = Embed(title=channel.name, description=f"**Owner:** <@{owner_id}> (`{owner_id}`)\n**Locked:** {'Yes' if channel.permissions_for(ctx.guild.default_role).connect is False else 'No'}\n**Created:** {format_dt(channel.created_at, style='R')}\n**Bitrate:** {channel.bitrate // 1000} kbps\n**Connected:** {len(channel.members)}" + (f" / {channel.user_limit}" if channel.user_limit else ""), color=discord.Color.blurple())
        roles = [target.mention for target, ow in channel.overwrites.items() if isinstance(target, discord.Role) and ow.connect is True]
        members = [target.mention for target, ow in channel.overwrites.items() if isinstance(target, discord.Member) and ow.connect is True and target.id != ctx.author.id]
        if roles: embed.add_field(name="Permitted roles", value=", ".join(roles)[:1024], inline=False)
        if members: embed.add_field(name="Permitted members", value=", ".join(members)[:1024], inline=False)
        await ctx.send(embed=embed)

    @voicemaster.command(name="claim")
    async def voicemaster_claim(self, ctx: Context):
        if not ctx.author.voice or not ctx.author.voice.channel: return await ctx.warn("Join a voice channel first.")
        channel = ctx.author.voice.channel
        owner = await self.bot.pool.fetchval("SELECT owner_id FROM voicemaster_channels WHERE guild_id = $1 AND channel_id = $2", ctx.guild.id, channel.id)
        if owner is None: return await ctx.warn("You're not in a VoiceMaster channel.")
        if owner == ctx.author.id: return await ctx.warn("You already own this channel.")
        if any(m.id == owner for m in channel.members): return await ctx.warn("The current owner is still in the channel.")
        await self.bot.pool.execute("UPDATE voicemaster_channels SET owner_id = $1 WHERE guild_id = $2 AND channel_id = $3", ctx.author.id, ctx.guild.id, channel.id)
        with suppress(discord.HTTPException): await channel.edit(name=f"{ctx.author.display_name}'s channel")
        await ctx.approve("You are now the owner of this voice channel.")

    @voicemaster.command(name="transfer")
    async def voicemaster_transfer(self, ctx: Context, *, member: discord.Member):
        channel = await self._owned_channel(ctx)
        if member.bot or member.id == ctx.author.id: return await ctx.warn("Choose another non-bot member.")
        if not member.voice or member.voice.channel != channel: return await ctx.warn(f"{member.mention} must be in your voice channel.")
        await self.bot.pool.execute("UPDATE voicemaster_channels SET owner_id = $1 WHERE guild_id = $2 AND channel_id = $3", member.id, ctx.guild.id, channel.id)
        with suppress(discord.HTTPException): await channel.edit(name=f"{member.display_name}'s channel")
        await ctx.approve(f"{member.mention} now owns this voice channel.")

    @voicemaster.command(name="name", aliases=["rename"])
    async def voicemaster_name(self, ctx: Context, *, name: str):
        channel = await self._owned_channel(ctx)
        if not name.strip() or len(name) > 100: return await ctx.warn("Channel names must be between 1 and 100 characters.")
        try: await channel.edit(name=name, reason=f"VoiceMaster: renamed by {ctx.author}")
        except discord.Forbidden: return await ctx.warn("I don't have permission to rename this channel.")
        except discord.HTTPException: return await ctx.warn("Discord rejected that channel name. Try another one.")
        await ctx.approve(f"Voice channel renamed to **{discord.utils.escape_markdown(name)}**.")

    @voicemaster.command(name="bitrate", aliases=["quality"])
    async def voicemaster_bitrate(self, ctx: Context, bitrate: str):
        channel = await self._owned_channel(ctx)
        try: value = parse_bitrate(bitrate) * 1000
        except commands.BadArgument as exc: return await ctx.warn(str(exc))
        if value < 8000 or value > ctx.guild.bitrate_limit: return await ctx.warn(f"Bitrate must be between 8 and {ctx.guild.bitrate_limit // 1000} kbps.")
        try: await channel.edit(bitrate=value, reason=f"VoiceMaster: bitrate changed by {ctx.author}")
        except discord.Forbidden: return await ctx.warn("I don't have permission to edit this channel.")
        await ctx.approve(f"Voice channel bitrate set to **{value // 1000} kbps**.")

    @voicemaster.command(name="limit", aliases=["userlimit"])
    async def voicemaster_limit(self, ctx: Context, limit: int):
        channel = await self._owned_channel(ctx)
        if not 0 <= limit <= 99: return await ctx.warn("Member limit must be between 0 (unlimited) and 99.")
        await channel.edit(user_limit=limit, reason=f"VoiceMaster: member limit changed by {ctx.author}")
        await ctx.approve("Member limit removed." if limit == 0 else f"Member limit set to **{limit}**.")

    @voicemaster.command(name="lock")
    async def voicemaster_lock(self, ctx: Context):
        channel = await self._owned_channel(ctx)
        await channel.set_permissions(ctx.guild.default_role, connect=False, reason=f"VoiceMaster: locked by {ctx.author}")
        await ctx.approve("Your voice channel is now locked.")

    @voicemaster.command(name="unlock")
    async def voicemaster_unlock(self, ctx: Context):
        channel = await self._owned_channel(ctx)
        await channel.set_permissions(ctx.guild.default_role, connect=None, reason=f"VoiceMaster: unlocked by {ctx.author}")
        await ctx.approve("Your voice channel is now unlocked.")

    @voicemaster.command(name="ghost", aliases=["hide"])
    async def voicemaster_ghost(self, ctx: Context):
        channel = await self._owned_channel(ctx)
        await channel.set_permissions(ctx.guild.default_role, view_channel=False, reason=f"VoiceMaster: hidden by {ctx.author}")
        await ctx.approve("Your voice channel is now hidden.")

    @voicemaster.command(name="unghost", aliases=["reveal", "unhide"])
    async def voicemaster_unghost(self, ctx: Context):
        channel = await self._owned_channel(ctx)
        await channel.set_permissions(ctx.guild.default_role, view_channel=None, reason=f"VoiceMaster: revealed by {ctx.author}")
        await ctx.approve("Your voice channel is now visible.")

    @voicemaster.command(name="permit", aliases=["allow"])
    async def voicemaster_permit(self, ctx: Context, *, target: str):
        channel = await self._owned_channel(ctx)
        target_obj = await self._resolve_target(ctx, target)
        if not target_obj: return await ctx.warn("Mention a valid member or role, or provide its ID.")
        await channel.set_permissions(target_obj, connect=True, view_channel=True, reason=f"VoiceMaster: permitted by {ctx.author}")
        await ctx.approve(f"Granted {target_obj.mention} permission to join this voice channel.")

    @voicemaster.command(name="reject", aliases=["remove", "deny", "kick"])
    async def voicemaster_reject(self, ctx: Context, *, target: str):
        channel = await self._owned_channel(ctx)
        target_obj = await self._resolve_target(ctx, target)
        if not target_obj: return await ctx.warn("Mention a valid member or role, or provide its ID.")
        await channel.set_permissions(target_obj, connect=False, view_channel=None, reason=f"VoiceMaster: rejected by {ctx.author}")
        if isinstance(target_obj, discord.Member) and target_obj.voice and target_obj.voice.channel == channel:
            with suppress(discord.HTTPException): await target_obj.move_to(None, reason=f"VoiceMaster: rejected by {ctx.author}")
        await ctx.approve(f"Removed {target_obj.mention}'s permission to join this voice channel.")

    async def _resolve_target(self, ctx: Context, raw: str):
        raw = raw.strip()
        match = re.fullmatch(r"<@!?([0-9]{15,22})>", raw) or re.fullmatch(r"<@&([0-9]{15,22})>", raw) or re.fullmatch(r"[0-9]{15,22}", raw)
        if not match: return None
        ident = int(match.group(1) if match.lastindex else raw)
        member = ctx.guild.get_member(ident)
        if member: return member
        return ctx.guild.get_role(ident)
