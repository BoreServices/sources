from __future__ import annotations

import asyncio
import base64
import binascii
import json
from datetime import datetime, timezone
from typing import Any
from urllib.parse import quote, urlencode

import aiohttp
import discord
from discord.ext import commands
from discord.utils import format_dt
from loguru import logger

from base.config import COLORS
from base.context import Context


MC_PROFILE = "https://api.mojang.com/users/profiles/minecraft/{username}"
MC_HISTORY = "https://api.mojang.com/user/profile/{uuid}"
MC_SESSION = "https://sessionserver.mojang.com/session/minecraft/profile/{uuid}"
MC_STATUS = "https://api.mcsrvstat.us/3/{address}"
SKINRENDER = "https://skinrender.dev/render"

MC_SCHEMA = """
CREATE TABLE IF NOT EXISTS minecraft_links (
    user_id BIGINT PRIMARY KEY,
    minecraft_uuid TEXT NOT NULL,
    minecraft_username TEXT NOT NULL,
    linked_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS minecraft_links_uuid ON minecraft_links(minecraft_uuid);

CREATE TABLE IF NOT EXISTS minecraft_servers (
    guild_id BIGINT NOT NULL,
    name TEXT NOT NULL,
    address TEXT NOT NULL,
    added_by BIGINT NOT NULL,
    added_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (guild_id, name)
);
"""

RENDER_LABELS = {
    "skin": "skin",
    "avatar": "avatar",
    "head": "head render",
    "bust": "bust render",
    "body": "body render",
    "cape": "cape",
}


class MinecraftService:
    """Minecraft command mixin. The owning Integration cog supplies self.bot."""

    _mc_http: aiohttp.ClientSession | None = None
    _mc_sem: asyncio.Semaphore | None = None

    async def _mc_ensure_schema(self) -> None:
        await self.bot.pool.execute(MC_SCHEMA)

    async def _mc_close(self) -> None:
        if self._mc_http and not self._mc_http.closed:
            await self._mc_http.close()

    def _mc_session(self) -> aiohttp.ClientSession:
        if self._mc_http is None or self._mc_http.closed:
            self._mc_http = aiohttp.ClientSession(
                headers={"User-Agent": "Borebot/1.0 (Minecraft integration)"}
            )
        return self._mc_http

    def _mc_guard(self) -> asyncio.Semaphore:
        if self._mc_sem is None:
            self._mc_sem = asyncio.Semaphore(3)
        return self._mc_sem

    async def _mc_get(self, url: str) -> Any | None:
        session = self._mc_session()
        # Mojang allows roughly 600 requests per 10 minutes per IP. Three
        # concurrent calls spaced 200 ms apart stay well under that burst.
        async with self._mc_guard():
            await asyncio.sleep(0.2)
            try:
                async with session.get(
                    url, timeout=aiohttp.ClientTimeout(total=15)
                ) as response:
                    if response.status in (204, 404):
                        return None
                    if response.status == 429:
                        logger.warning("Minecraft API rate limited: {}", url)
                        return None
                    if response.status >= 400:
                        logger.warning(
                            "Minecraft API returned HTTP {} for {}", response.status, url
                        )
                        return None
                    return await response.json(content_type=None)
            except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
                logger.warning("Minecraft API request failed for {}: {}", url, exc)
                return None

    async def _mc_lookup(self, username: str) -> dict | None:
        username = username.strip().lstrip("@")
        if not username:
            return None
        data = await self._mc_get(MC_PROFILE.format(username=quote(username, safe="")))
        if not isinstance(data, dict) or not data.get("id") or not data.get("name"):
            return None
        return {
            "uuid": self._mc_add_dashes(str(data["id"]).lower()),
            "username": data["name"],
        }

    async def _mc_get_history(self, uuid: str) -> list[dict] | None:
        data = await self._mc_get(MC_HISTORY.format(uuid=self._mc_strip_dashes(uuid)))
        if isinstance(data, dict):
            # The current endpoint returns one profile object instead of the
            # legacy name-history array, so treat it as a single entry.
            name = data.get("name")
            return [{"name": name, "changedToAt": None}] if name else None
        if isinstance(data, list):
            entries = [
                {"name": item.get("name"), "changedToAt": item.get("changedToAt")}
                for item in data
                if isinstance(item, dict) and item.get("name")
            ]
            return entries or None
        return None

    def _mc_add_dashes(self, uuid: str) -> str:
        uuid = uuid.replace("-", "").lower()
        return f"{uuid[:8]}-{uuid[8:12]}-{uuid[12:16]}-{uuid[16:20]}-{uuid[20:]}"

    def _mc_strip_dashes(self, uuid: str) -> str:
        return uuid.replace("-", "").lower()

    def _mc_render_url(self, uuid: str, kind: str, **params: Any) -> str:
        # Crafatar redirects Discord's image proxy to a GitHub issue, so use a
        # renderer that serves plain PNGs to Discord.
        render = {
            "avatar": "face",
            "head": "head",
            "bust": "bust",
            "body": "body",
            "skin": "skin",
            "cape": "cape",
        }[kind]
        size = {"avatar": 128, "skin": 256}.get(kind, 512)
        query = {"size": str(size)}
        query.update({key: str(value) for key, value in params.items()})
        return f"{SKINRENDER}/{self._mc_strip_dashes(uuid)}/{render}?{urlencode(query)}"

    async def _mc_get_textures(self, uuid: str) -> dict:
        data = await self._mc_get(MC_SESSION.format(uuid=self._mc_strip_dashes(uuid)))
        if not isinstance(data, dict):
            return {}
        for prop in data.get("properties") or []:
            if prop.get("name") != "textures" or not isinstance(prop.get("value"), str):
                continue
            try:
                decoded = json.loads(base64.b64decode(prop["value"]))
            except (ValueError, binascii.Error):
                continue
            return decoded.get("textures") or {}
        return {}

    async def _mc_server_status(self, address: str) -> dict | None:
        data = await self._mc_get(
            MC_STATUS.format(address=quote(address.strip(), safe=".:"))
        )
        if not isinstance(data, dict) or "online" not in data:
            return None
        return data

    def _mc_validate_address(self, address: str) -> tuple[str, int] | None:
        address = address.strip()
        if not address or not address.isascii():
            return None
        if any(character.isspace() for character in address):
            return None
        if address.startswith(".") or address.endswith("."):
            return None
        host, separator, port_text = address.rpartition(":")
        if separator:
            if not port_text.isdigit():
                return None
            port = int(port_text)
            if not 1 <= port <= 65535:
                return None
        else:
            host, port = address, 25565
        if not host or host.startswith(".") or host.endswith("."):
            return None
        return host, port

    async def _mc_get_link(self, user_id: int) -> dict | None:
        row = await self.bot.pool.fetchrow(
            "SELECT user_id, minecraft_uuid, minecraft_username FROM minecraft_links WHERE user_id=$1",
            user_id,
        )
        return dict(row) if row else None

    async def _mc_resolve_target(
        self, ctx: Context, member: discord.Member | None
    ) -> dict | None:
        target = member or ctx.author
        link = await self._mc_get_link(target.id)
        if not link:
            await ctx.warn(
                f"{target.mention} hasn't linked their **Minecraft account**. "
                f"Use `,minecraft link <username>`."
            )
            return None
        return link

    async def _mc_resolve_account(
        self, ctx: Context, username: str | None
    ) -> dict | None:
        if username:
            account = await self._mc_lookup(username)
            if not account:
                await ctx.warn(f"No Minecraft account found for `{username}`.")
            return account
        link = await self._mc_resolve_target(ctx, None)
        if not link:
            return None
        return {
            "uuid": link["minecraft_uuid"],
            "username": link["minecraft_username"],
        }

    async def _mc_send_profile(
        self, ctx: Context, uuid: str, name: str
    ) -> None:
        history = await self._mc_get_history(uuid)
        changes = max(len(history) - 1, 0) if history else 0
        dashed = self._mc_add_dashes(uuid)
        profile_url = f"https://namemc.com/profile/{dashed}"
        fields = []
        if history and history[-1].get("changedToAt") is not None:
            changed_at = datetime.fromtimestamp(
                history[-1]["changedToAt"] / 1000, tz=timezone.utc
            )
            fields.append(
                {"name": "Created", "value": format_dt(changed_at, "D"), "inline": True}
            )
        await ctx.embed(
            title=name,
            url=profile_url,
            description=(
                f"Name: **{name}**\n"
                f"UUID: `{dashed}`\n"
                f"Name changes: {changes}\n"
                f"NameMC: [Open]({profile_url})"
            ),
            thumbnail=self._mc_render_url(uuid, "avatar"),
            image=self._mc_render_url(uuid, "skin"),
            fields=fields,
            color=COLORS.neutral,
        )

    async def _mc_send_render(
        self, ctx: Context, kind: str, username: str | None
    ) -> None:
        account = await self._mc_resolve_account(ctx, username)
        if not account:
            return
        if kind == "cape":
            textures = await self._mc_get_textures(account["uuid"])
            if not textures.get("CAPE"):
                return await ctx.warn(f"**{account['username']}** has no cape.")
        url = self._mc_render_url(account["uuid"], kind)
        label = RENDER_LABELS[kind]
        await ctx.embed(
            title=f"{account['username']}'s {label}",
            description=(
                f"{label.capitalize()} for **{account['username']}**. [Download]({url})"
            ),
            image=url,
            color=COLORS.neutral,
        )

    @commands.group(
        name="minecraft",
        aliases=["mine"],
        invoke_without_command=True,
        description="Look up Minecraft accounts, renders, and servers.",
        example="Notch",
    )
    async def minecraft(self, ctx: Context, username: str | None = None) -> None:
        """Look up a Minecraft profile by username."""
        if username is None:
            return await ctx.send_help(ctx.command)
        account = await self._mc_lookup(username)
        if not account:
            return await ctx.warn(f"No Minecraft account found for `{username}`.")
        await self._mc_send_profile(ctx, account["uuid"], account["username"])

    @minecraft.command(
        name="uuid",
        description="Get the dashed UUID for a Minecraft username.",
        example="Notch",
    )
    async def minecraft_uuid(self, ctx: Context, *, username: str) -> None:
        """Show a Minecraft account's canonical UUID."""
        account = await self._mc_lookup(username)
        if not account:
            return await ctx.warn(f"No Minecraft account found for `{username}`.")
        await ctx.approve(f"**{account['username']}**\n```{account['uuid']}```")

    @minecraft.command(
        name="fromuuid",
        description="Look up the username for a Minecraft UUID.",
        example="069a79f4-44e9-4726-a5be-fca90e38aaf5",
    )
    async def minecraft_fromuuid(self, ctx: Context, *, uuid: str) -> None:
        """Resolve a dashed or undashed UUID to a username."""
        raw = self._mc_strip_dashes(uuid)
        if len(raw) != 32 or any(character not in "0123456789abcdef" for character in raw):
            return await ctx.warn("Provide a valid **Minecraft UUID**.")
        data = await self._mc_get(MC_SESSION.format(uuid=raw))
        if not isinstance(data, dict) or not data.get("name"):
            return await ctx.warn("No account found for that UUID.")
        await ctx.approve(f"**{data['name']}** (`{self._mc_add_dashes(raw)}`).")

    @minecraft.command(
        name="history",
        description="List recorded name changes for a Minecraft account.",
        example="Notch",
    )
    async def minecraft_history(self, ctx: Context, *, username: str) -> None:
        """Show a Minecraft account's recorded name changes."""
        account = await self._mc_lookup(username)
        if not account:
            return await ctx.warn(f"No Minecraft account found for `{username}`.")
        history = await self._mc_get_history(account["uuid"])
        if not history or len(history) <= 1:
            return await ctx.warn("No name changes on record.")
        entries = []
        for previous, current in zip(history, history[1:]):
            changed_at = current.get("changedToAt")
            when = (
                format_dt(
                    datetime.fromtimestamp(changed_at / 1000, tz=timezone.utc), "R"
                )
                if changed_at is not None
                else "Unknown date"
            )
            entries.append(
                {
                    "name": f"`{previous['name']}` → `{current['name']}`",
                    "value": when,
                    "inline": False,
                }
            )
        pages = []
        total = -(-len(entries) // 10)
        for index in range(0, len(entries), 10):
            embed = discord.Embed(
                title=f"Name history for {account['username']}",
                color=COLORS.neutral,
            )
            for field in entries[index : index + 10]:
                embed.add_field(**field)
            embed.set_footer(text=f"Page {index // 10 + 1}/{total}")
            pages.append(embed)
        await ctx.paginate(pages)

    @minecraft.command(
        name="stats",
        description="Show Minecraft profile, UUID, name changes, and renders.",
        example="Notch",
    )
    async def minecraft_stats(self, ctx: Context, *, username: str) -> None:
        """Summarise a Minecraft account's identity and renders."""
        account = await self._mc_lookup(username)
        if not account:
            return await ctx.warn(f"No Minecraft account found for `{username}`.")
        history = await self._mc_get_history(account["uuid"])
        changes = max(len(history) - 1, 0) if history else 0
        textures = await self._mc_get_textures(account["uuid"])
        cape = bool(textures.get("CAPE"))
        skin = self._mc_render_url(account["uuid"], "skin")
        profile_url = f"https://namemc.com/profile/{account['uuid']}"
        await ctx.embed(
            title=f"Stats for {account['username']}",
            url=profile_url,
            description=f"UUID: `{account['uuid']}`",
            thumbnail=self._mc_render_url(account["uuid"], "avatar"),
            image=skin,
            fields=[
                {"name": "Profile", "value": f"[NameMC]({profile_url})", "inline": True},
                {"name": "Name changes", "value": str(changes), "inline": True},
                {"name": "Skin", "value": f"[Download]({skin})", "inline": True},
                {
                    "name": "Cape",
                    "value": "Available" if cape else "None",
                    "inline": True,
                },
            ],
            color=COLORS.neutral,
        )

    @minecraft.command(
        name="profile",
        description="Show a member's linked Minecraft profile.",
        example="@member",
    )
    async def minecraft_profile(
        self, ctx: Context, member: discord.Member | None = None
    ) -> None:
        """Show a member's linked Minecraft profile."""
        link = await self._mc_resolve_target(ctx, member)
        if not link:
            return
        await self._mc_send_profile(
            ctx, link["minecraft_uuid"], link["minecraft_username"]
        )

    @minecraft.command(
        name="skin",
        description="Show a Minecraft account's full skin.",
        example="Notch",
    )
    async def minecraft_skin(self, ctx: Context, *, username: str | None = None) -> None:
        """Show a Minecraft skin as a raw PNG."""
        await self._mc_send_render(ctx, "skin", username)

    @minecraft.command(
        name="avatar",
        description="Show a flat 128x128 Minecraft avatar.",
        example="Notch",
    )
    async def minecraft_avatar(
        self, ctx: Context, *, username: str | None = None
    ) -> None:
        """Show a flat Minecraft head avatar."""
        await self._mc_send_render(ctx, "avatar", username)

    @minecraft.command(
        name="head",
        description="Show an isometric 3D Minecraft head render.",
        example="Notch",
    )
    async def minecraft_head(self, ctx: Context, *, username: str | None = None) -> None:
        """Show an isometric head render, unlike the flat avatar."""
        await self._mc_send_render(ctx, "head", username)

    @minecraft.command(
        name="bust",
        description="Show an isometric Minecraft bust render.",
        example="Notch",
    )
    async def minecraft_bust(self, ctx: Context, *, username: str | None = None) -> None:
        """Show a head and torso render."""
        await self._mc_send_render(ctx, "bust", username)

    @minecraft.command(
        name="body",
        description="Show a Minecraft full body render.",
        example="Notch",
    )
    async def minecraft_body(self, ctx: Context, *, username: str | None = None) -> None:
        """Show a full body render."""
        await self._mc_send_render(ctx, "body", username)

    @minecraft.command(
        name="cape",
        description="Show a Minecraft account's cape if it has one.",
        example="jeb_",
    )
    async def minecraft_cape(self, ctx: Context, *, username: str | None = None) -> None:
        """Show a Minecraft cape, warning when the account has none."""
        await self._mc_send_render(ctx, "cape", username)

    @minecraft.command(
        name="link",
        description="Link your Discord account to a Minecraft account.",
        example="Notch",
    )
    async def minecraft_link(self, ctx: Context, *, username: str) -> None:
        """Link a Minecraft account to the invoker."""
        account = await self._mc_lookup(username)
        if not account:
            return await ctx.warn(f"No Minecraft account found for `{username}`.")
        previous = await self._mc_get_link(ctx.author.id)
        await self.bot.pool.execute(
            """INSERT INTO minecraft_links (user_id, minecraft_uuid, minecraft_username)
               VALUES ($1, $2, $3)
               ON CONFLICT (user_id) DO UPDATE
               SET minecraft_uuid=EXCLUDED.minecraft_uuid,
                   minecraft_username=EXCLUDED.minecraft_username,
                   linked_at=NOW()""",
            ctx.author.id,
            account["uuid"],
            account["username"],
        )
        message = f"Linked to **{account['username']}** (`{account['uuid']}`)."
        if previous:
            message += (
                f" Replaced **{previous['minecraft_username']}** "
                f"(`{previous['minecraft_uuid']}`)."
            )
        await ctx.approve(message)

    @minecraft.command(
        name="unlink",
        aliases=["remove", "disconnect", "del"],
        description="Remove your Minecraft account link.",
        example="",
    )
    async def minecraft_unlink(self, ctx: Context) -> None:
        """Remove the invoker's Minecraft account link."""
        result = await self.bot.pool.execute(
            "DELETE FROM minecraft_links WHERE user_id=$1", ctx.author.id
        )
        if result.endswith("0"):
            return await ctx.warn("You do not have a **Minecraft account** linked.")
        await ctx.approve("Your **Minecraft account** link was removed.")

    @minecraft.command(
        name="whois",
        description="Show a member's linked Minecraft account.",
        example="@member",
    )
    async def minecraft_whois(
        self, ctx: Context, member: discord.Member | None = None
    ) -> None:
        """Show a member's linked Minecraft username and UUID."""
        target = member or ctx.author
        link = await self._mc_get_link(target.id)
        if not link:
            return await ctx.warn(
                f"{target.mention} hasn't linked their **Minecraft account**."
            )
        await ctx.send(
            f"{target.mention} is linked to **{link['minecraft_username']}** "
            f"(`{link['minecraft_uuid']}`)."
        )

    @minecraft.command(
        name="linked",
        description="List members with linked Minecraft accounts.",
        example="",
    )
    async def minecraft_linked(self, ctx: Context) -> None:
        """List linked Minecraft accounts in the current guild."""
        if ctx.guild is None:
            return await ctx.warn("This command can only be used in a server.")
        member_ids = [member.id for member in ctx.guild.members]
        if not member_ids:
            return await ctx.warn(
                "No members have linked their **Minecraft account**."
            )
        rows = await self.bot.pool.fetch(
            """SELECT user_id, minecraft_username FROM minecraft_links
               WHERE user_id = ANY($1::bigint[])
               ORDER BY linked_at DESC""",
            member_ids,
        )
        if not rows:
            return await ctx.warn(
                "No members have linked their **Minecraft account**."
            )
        lines = []
        for row in rows:
            member = ctx.guild.get_member(row["user_id"])
            if member:
                lines.append(
                    f"{member.mention} → **{row['minecraft_username']}**"
                )
        if not lines:
            return await ctx.warn(
                "No members have linked their **Minecraft account**."
            )
        total = -(-len(lines) // 20)
        pages = [
            discord.Embed(
                title="Linked Minecraft accounts",
                description="\n".join(lines[index : index + 20]),
                color=COLORS.neutral,
            ).set_footer(text=f"Page {index // 20 + 1}/{total}")
            for index in range(0, len(lines), 20)
        ]
        await ctx.paginate(pages)

    @minecraft.group(
        name="server",
        invoke_without_command=True,
        description="Check a Minecraft server, or manage saved servers.",
        example="play.hypixel.net",
    )
    async def minecraft_server(
        self, ctx: Context, address: str | None = None
    ) -> None:
        """Show live status for a Minecraft server."""
        if address is None:
            return await ctx.send_help(ctx.command)
        if not self._mc_validate_address(address):
            return await ctx.warn("Provide a valid **server address**.")
        status = await self._mc_server_status(address)
        if status is None:
            return await ctx.warn(
                f"Could not reach **{address}**. Check the address and try again."
            )
        online = bool(status.get("online"))
        fields = [
            {
                "name": "Status",
                "value": "🟢 Online" if online else "🔴 Offline",
                "inline": True,
            }
        ]
        if online:
            players = status.get("players") or {}
            version = status.get("version")
            if isinstance(version, dict):
                version = version.get("name_clean") or version.get("name")
            platform = "Bedrock" if (status.get("debug") or {}).get("bedrock") else "Java"
            fields.extend(
                [
                    {
                        "name": "Players",
                        "value": f"{players.get('online', 0)}/{players.get('max', 0)}",
                        "inline": True,
                    },
                    {
                        "name": "Version",
                        "value": str(version or "Unknown")[:1024],
                        "inline": True,
                    },
                    {"name": "Platform", "value": platform, "inline": True},
                ]
            )
        motd = ((status.get("motd") or {}).get("clean") or [])
        await ctx.embed(
            title=address,
            description=("\n".join(motd) or "No MOTD returned.")[:4000],
            fields=fields,
            thumbnail=status.get("icon"),
            color=COLORS.neutral,
        )

    @minecraft_server.command(
        name="list",
        description="List saved Minecraft servers for this guild.",
        example="",
    )
    async def minecraft_server_list(self, ctx: Context) -> None:
        """List saved servers with live player counts."""
        if ctx.guild is None:
            return await ctx.warn("This command can only be used in a server.")
        rows = await self.bot.pool.fetch(
            """SELECT name, address FROM minecraft_servers
               WHERE guild_id=$1
               ORDER BY name""",
            ctx.guild.id,
        )
        if not rows:
            return await ctx.warn(
                "No servers saved. Use `,minecraft server add <address> <name>`."
            )
        chunks = [rows[index : index + 10] for index in range(0, len(rows), 10)]
        pages = []
        for page_index, chunk in enumerate(chunks, start=1):
            lines = []
            for row in chunk:
                status = await self._mc_server_status(row["address"])
                if status and status.get("online"):
                    players = status.get("players") or {}
                    state = f"{players.get('online', 0)}/{players.get('max', 0)}"
                else:
                    state = "Offline"
                lines.append(f"**{row['name']}** (`{row['address']}`) → {state}")
            embed = discord.Embed(
                title="Saved Minecraft servers",
                description="\n".join(lines),
                color=COLORS.neutral,
            ).set_footer(text=f"Page {page_index}/{len(chunks)}")
            pages.append(embed)
        await ctx.paginate(pages)

    @minecraft_server.command(
        name="add",
        description="Save a Minecraft server for this guild.",
        example="play.hypixel.net Hypixel",
    )
    async def minecraft_server_add(
        self, ctx: Context, address: str, *, name: str
    ) -> None:
        """Save a Minecraft server under a guild-local name."""
        if ctx.guild is None:
            return await ctx.warn("This command can only be used in a server.")
        if not self._mc_validate_address(address):
            return await ctx.warn("Provide a valid **server address**.")
        name = name.strip()
        if not name or len(name) > 64:
            return await ctx.warn("Server names must be **1-64 characters**.")
        status = await self._mc_server_status(address)
        if status is None:
            return await ctx.warn(
                f"Could not reach **{address}**. Check the address and try again."
            )
        await self.bot.pool.execute(
            """INSERT INTO minecraft_servers (guild_id, name, address, added_by)
               VALUES ($1, $2, $3, $4)
               ON CONFLICT (guild_id, name) DO UPDATE
               SET address=EXCLUDED.address,
                   added_by=EXCLUDED.added_by,
                   added_at=NOW()""",
            ctx.guild.id,
            name,
            address,
            ctx.author.id,
        )
        await ctx.approve(f"Saved **{name}** (`{address}`).")

    @minecraft_server.command(
        name="remove",
        aliases=["delete", "del"],
        description="Remove a saved Minecraft server.",
        example="Hypixel",
    )
    async def minecraft_server_remove(self, ctx: Context, *, name: str) -> None:
        """Remove a saved Minecraft server by name."""
        if ctx.guild is None:
            return await ctx.warn("This command can only be used in a server.")
        result = await self.bot.pool.execute(
            "DELETE FROM minecraft_servers WHERE guild_id=$1 AND name=$2",
            ctx.guild.id,
            name,
        )
        if result.endswith("0"):
            return await ctx.warn(f"No saved server called **{name}**.")
        await ctx.approve(f"Removed **{name}**.")
