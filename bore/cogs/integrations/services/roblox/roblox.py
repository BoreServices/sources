from __future__ import annotations

import asyncio
import io
import re
from typing import Any

import aiohttp
import discord
from discord.ext import commands

from base.context import Context


ROBLOX_USERS = "https://users.roblox.com"
ROBLOX_THUMBNAILS = "https://thumbnails.roblox.com"
ROBLOX_AVATAR = "https://avatar.roblox.com"
ROBLOX_INVENTORY = "https://inventory.roblox.com"
ROBLOX_CATALOG = "https://catalog.roblox.com"
ROBLOX_ASSETS = "https://economy.roblox.com"
ROBLOX_ASSET_DOWNLOAD = "https://assetdelivery.roblox.com/v1/asset/"
DEVEX_RATE = 0.0035  # approximate current cash-out value per earned Robux


class RobloxService:
    """Roblox command mixin. The owning Integration cog supplies self.bot."""

    _http: aiohttp.ClientSession | None = None

    async def cog_load(self) -> None:
        self._http = aiohttp.ClientSession(
            headers={"User-Agent": "Borebot/1.0 (Roblox integration)"}
        )
        async with self.bot.pool.acquire() as conn:
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS roblox_links (
                    discord_id BIGINT PRIMARY KEY,
                    roblox_id BIGINT NOT NULL UNIQUE,
                    roblox_username TEXT NOT NULL,
                    linked_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
            """)
        await super().cog_load()

    async def cog_unload(self) -> None:
        if self._http and not self._http.closed:
            await self._http.close()
        await super().cog_unload()

    async def _get(self, url: str, *, params: dict | None = None) -> Any:
        if self._http is None or self._http.closed:
            self._http = aiohttp.ClientSession()
        async with self._http.get(url, params=params, timeout=aiohttp.ClientTimeout(total=15)) as response:
            if response.status == 404:
                return None
            if response.status == 429:
                raise RuntimeError("Roblox is rate-limiting requests. Try again shortly.")
            if response.status >= 400:
                body = (await response.text())[:250]
                raise RuntimeError(f"Roblox API returned HTTP {response.status}: {body}")
            return await response.json(content_type=None)

    async def _post(self, url: str, *, json_body: dict) -> Any:
        if self._http is None or self._http.closed:
            self._http = aiohttp.ClientSession()
        async with self._http.post(url, json=json_body, timeout=aiohttp.ClientTimeout(total=15)) as response:
            if response.status >= 400:
                body = (await response.text())[:250]
                raise RuntimeError(f"Roblox API returned HTTP {response.status}: {body}")
            return await response.json(content_type=None)

    async def _user(self, username: str) -> dict | None:
        username = username.strip().lstrip("@")
        if username.isdigit():
            return await self._get(f"{ROBLOX_USERS}/v1/users/{username}")
        data = await self._post(
            f"{ROBLOX_USERS}/v1/usernames/users",
            json_body={"usernames": [username], "excludeBannedUsers": False},
        )
        users = data.get("data", []) if data else []
        if not users:
            return None
        return await self._get(f"{ROBLOX_USERS}/v1/users/{users[0]['id']}")

    async def _linked(self, discord_id: int) -> dict | None:
        row = await self.bot.pool.fetchrow(
            "SELECT discord_id, roblox_id, roblox_username FROM roblox_links WHERE discord_id=$1",
            discord_id,
        )
        return dict(row) if row else None

    @commands.group(name="roblox", aliases=["rblx"], invoke_without_command=True)
    async def roblox(self, ctx: Context, *, username: str | None = None) -> None:
        """Get a Roblox profile, or manage Roblox integrations."""
        if not username:
            return await ctx.warn("Provide a Roblox username. Example: `,roblox Builderman`")
        try:
            user = await self._user(username)
            if not user:
                return await ctx.warn(f"No Roblox user found for `{username}`.")
            thumb = await self._get(
                f"{ROBLOX_THUMBNAILS}/v1/users/avatar-headshot",
                params={"userIds": user["id"], "size": "420x420", "format": "Png", "isCircular": "false"},
            )
            avatar = ((thumb or {}).get("data") or [{}])[0].get("imageUrl")
            created = user.get("created", "Unknown")
            description = user.get("description") or "No profile description."
            if len(description) > 800:
                description = description[:797] + "..."
            await ctx.embed(
                title=f"{user.get('displayName', user['name'])} (@{user['name']})",
                url=f"https://www.roblox.com/users/{user['id']}/profile",
                description=description,
                thumbnail=avatar,
                fields=[
                    {"name": "User ID", "value": f"`{user['id']}`", "inline": True},
                    {"name": "Display name", "value": user.get("displayName", user["name"]), "inline": True},
                    {"name": "Banned", "value": "Yes" if user.get("isBanned") else "No", "inline": True},
                    {"name": "Created", "value": str(created)[:10], "inline": True},
                ],
                buttons=[{"label": "Roblox profile", "url": f"https://www.roblox.com/users/{user['id']}/profile"}],
            )
        except (aiohttp.ClientError, asyncio.TimeoutError, RuntimeError) as exc:
            await ctx.warn(f"Could not fetch Roblox profile: {exc}")

    @roblox.command(name="outfits", aliases=["outfit"])
    async def roblox_outfits(self, ctx: Context, *, username: str) -> None:
        """View public outfits for a Roblox user."""
        try:
            user = await self._user(username)
            if not user:
                return await ctx.warn(f"No Roblox user found for `{username}`.")
            result = await self._get(
                f"{ROBLOX_AVATAR}/v1/users/{user['id']}/outfits",
                params={"itemsPerPage": 25, "isEditable": "false"},
            )
            outfits = (result or {}).get("data", [])
            if not outfits:
                return await ctx.warn(f"No public outfits were found for `{user['name']}`.")
            fields = []
            for outfit in outfits[:10]:
                fields.append({
                    "name": outfit.get("name", "Unnamed outfit")[:256],
                    "value": f"[View outfit](https://www.roblox.com/users/{user['id']}/outfits/{outfit['id']}) · ID `{outfit['id']}`",
                    "inline": False,
                })
            await ctx.embed(
                title=f"Outfits for {user['name']}",
                description=f"Showing {min(len(outfits), 10)} of {len(outfits)} returned outfits.",
                fields=fields,
                url=f"https://www.roblox.com/users/{user['id']}/profile",
            )
        except (aiohttp.ClientError, asyncio.TimeoutError, RuntimeError) as exc:
            await ctx.warn(f"Could not fetch outfits: {exc}")

    @roblox.command(name="check")
    async def roblox_check(self, ctx: Context, username: str, *, asset_id_or_name: str) -> None:
        """Check whether an asset appears in a user's public inventory."""
        try:
            user = await self._user(username)
            if not user:
                return await ctx.warn(f"No Roblox user found for `{username}`.")
            if not asset_id_or_name.isdigit():
                return await ctx.warn("Use an asset ID for this check; Roblox inventory APIs do not reliably search by item name.")
            asset_id = int(asset_id_or_name)
            result = await self._get(
                f"{ROBLOX_INVENTORY}/v1/users/{user['id']}/assets/{asset_id}/is-owned"
            )
            if isinstance(result, dict):
                owned = bool(result.get("owned", result.get("isOwned", False)))
            else:
                owned = bool(result)
            await ctx.embed(
                title="Roblox inventory check",
                description=f"**{user['name']}** {'owns' if owned else 'does not appear to own'} asset [`{asset_id}`](https://www.roblox.com/catalog/{asset_id}).",
            )
        except (aiohttp.ClientError, asyncio.TimeoutError, RuntimeError) as exc:
            await ctx.warn(f"Could not check the inventory: {exc}")

    @roblox.command(name="devex")
    async def roblox_devex(self, ctx: Context, robux: int) -> None:
        """Estimate the DevEx cash-out value of earned Robux."""
        if robux < 0:
            return await ctx.warn("Robux amount must be zero or greater.")
        amount = robux * DEVEX_RATE
        await ctx.embed(
            title="Robux → USD estimate",
            description=f"**{robux:,} Robux ≈ ${amount:,.2f} USD**",
            footer={"text": "Estimate only, using an approximate $0.0035 per earned Robux DevEx rate. Not the price of purchasing Robux."},
        )

    @roblox.command(name="item")
    async def roblox_item(self, ctx: Context, *, query: str) -> None:
        """Search Roblox catalog items, including limiteds."""
        try:
            data = await self._get(
                f"{ROBLOX_CATALOG}/v1/search/items/details",
                params={"Category": "Collectibles", "Keyword": query, "Limit": 10, "SortType": 3},
            )
            items = (data or {}).get("data", [])
            if not items:
                # Fall back to the broader catalog category if Collectibles has no results.
                data = await self._get(
                    f"{ROBLOX_CATALOG}/v1/search/items/details",
                    params={"Keyword": query, "Limit": 10, "SortType": 3},
                )
                items = (data or {}).get("data", [])
            if not items:
                return await ctx.warn(f"No catalog items found for `{query}`.")
            fields = []
            for item in items[:8]:
                item_id = item.get("id")
                price = item.get("price")
                price_text = f"{price:,} Robux" if isinstance(price, int) else "Off sale / unavailable"
                fields.append({
                    "name": str(item.get("name", "Unknown item"))[:256],
                    "value": f"ID: `{item_id}` · Price: **{price_text}**\n[Open catalog item](https://www.roblox.com/catalog/{item_id})",
                    "inline": False,
                })
            await ctx.embed(title=f"Roblox catalog: {query}", fields=fields)
        except (aiohttp.ClientError, asyncio.TimeoutError, RuntimeError) as exc:
            await ctx.warn(f"Could not search the catalog: {exc}")

    @roblox.command(name="inventory", aliases=["rap"])
    async def roblox_inventory(self, ctx: Context, *, username: str) -> None:
        """View a Roblox user's public collectible inventory."""
        try:
            user = await self._user(username)
            if not user:
                return await ctx.warn(f"No Roblox user found for `{username}`.")
            data = await self._get(
                f"{ROBLOX_INVENTORY}/v1/users/{user['id']}/assets/collectibles",
                params={"limit": 10, "sortOrder": "Desc"},
            )
            items = (data or {}).get("data", [])
            if not items:
                return await ctx.warn("No public collectible inventory was returned. The inventory may be private or empty.")
            fields = []
            total_rap = 0
            for item in items[:10]:
                rap = item.get("recentAveragePrice") or 0
                total_rap += rap
                fields.append({
                    "name": str(item.get("name", "Unknown item"))[:256],
                    "value": f"Asset ID: `{item.get('assetId', 'N/A')}` · RAP: **{rap:,} Robux**",
                    "inline": False,
                })
            await ctx.embed(
                title=f"Collectible inventory for {user['name']}",
                description=f"Showing up to 10 items returned by Roblox. RAP in this page: **{total_rap:,} Robux**.",
                fields=fields,
                url=f"https://www.roblox.com/users/{user['id']}/inventory",
            )
        except (aiohttp.ClientError, asyncio.TimeoutError, RuntimeError) as exc:
            await ctx.warn(f"Could not fetch inventory: {exc}")

    @roblox.command(name="template", aliases=["asset", "a"])
    async def roblox_template(self, ctx: Context, asset_id: int) -> None:
        """Download a Roblox asset file when the asset endpoint permits it."""
        if asset_id <= 0:
            return await ctx.warn("Asset ID must be a positive integer.")
        try:
            if self._http is None or self._http.closed:
                self._http = aiohttp.ClientSession()
            async with self._http.get(
                ROBLOX_ASSET_DOWNLOAD,
                params={"id": asset_id},
                timeout=aiohttp.ClientTimeout(total=20),
                allow_redirects=True,
            ) as response:
                if response.status >= 400:
                    return await ctx.warn(
                        f"Roblox would not serve this asset (HTTP {response.status}). Some asset types require authorization or are not downloadable."
                    )
                raw = await response.read()
                if not raw:
                    return await ctx.warn("Roblox returned an empty asset.")
                if len(raw) > 8 * 1024 * 1024:
                    return await ctx.warn("This asset is larger than Discord's 8 MiB upload safety limit.")
                filename = f"roblox_asset_{asset_id}.bin"
                await ctx.send(
                    content=f"Asset `{asset_id}` download (file type depends on the asset):",
                    file=discord.File(io.BytesIO(raw), filename=filename),
                )
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            await ctx.warn(f"Could not download asset: {exc}")

    @roblox.command(name="link")
    async def roblox_link(self, ctx: Context, *, username: str) -> None:
        """Link your Discord account to a Roblox username for reverse lookups."""
        try:
            user = await self._user(username)
            if not user:
                return await ctx.warn(f"No Roblox user found for `{username}`.")
            await self.bot.pool.execute(
                """INSERT INTO roblox_links (discord_id, roblox_id, roblox_username)
                   VALUES ($1, $2, $3)
                   ON CONFLICT (discord_id) DO UPDATE
                   SET roblox_id=EXCLUDED.roblox_id,
                       roblox_username=EXCLUDED.roblox_username,
                       linked_at=NOW()""",
                ctx.author.id, user["id"], user["name"],
            )
            await ctx.approve(f"Linked your Discord account to **{user['name']}**. This is self-asserted; no Roblox ownership verification is performed.")
        except (aiohttp.ClientError, asyncio.TimeoutError, RuntimeError) as exc:
            await ctx.warn(f"Could not link Roblox account: {exc}")

    @roblox.command(name="unlink")
    async def roblox_unlink(self, ctx: Context) -> None:
        """Remove your Roblox account link."""
        result = await self.bot.pool.execute(
            "DELETE FROM roblox_links WHERE discord_id=$1", ctx.author.id
        )
        if result.endswith("0"):
            return await ctx.warn("You do not have a Roblox account linked.")
        await ctx.approve("Your Roblox account link was removed.")

    @roblox.command(name="todiscord")
    async def roblox_todiscord(self, ctx: Context, *, username: str) -> None:
        """Find a Discord account linked to a Roblox username."""
        try:
            user = await self._user(username)
            if not user:
                return await ctx.warn(f"No Roblox user found for `{username}`.")
            row = await self.bot.pool.fetchrow(
                "SELECT discord_id FROM roblox_links WHERE roblox_id=$1", user["id"]
            )
            if not row:
                return await ctx.warn("No Discord account is linked to that Roblox user.")
            member = ctx.guild.get_member(row["discord_id"]) if ctx.guild else None
            value = member.mention if member else f"<@{row['discord_id']}>"
            await ctx.embed(title=f"Discord link for {user['name']}", description=value)
        except (aiohttp.ClientError, asyncio.TimeoutError, RuntimeError) as exc:
            await ctx.warn(f"Could not look up the linked account: {exc}")

    @roblox.command(name="fromdiscord")
    async def roblox_fromdiscord(self, ctx: Context, user_id: int) -> None:
        """Find the Roblox account linked to a Discord user ID."""
        row = await self.bot.pool.fetchrow(
            "SELECT roblox_id, roblox_username FROM roblox_links WHERE discord_id=$1",
            user_id,
        )
        if not row:
            return await ctx.warn("No Roblox account is linked to that Discord user.")
        await ctx.embed(
            title=f"Roblox account for Discord ID {user_id}",
            description=f"**{row['roblox_username']}**\n[Open Roblox profile](https://www.roblox.com/users/{row['roblox_id']}/profile)",
        )
