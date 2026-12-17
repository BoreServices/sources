from base.bore import Bot
from base.managers.types import CogMeta
from cogs.integrations.services.fortnite.fortnite import FortniteService
from cogs.integrations.services.minecraft.minecraft import MinecraftService
from cogs.integrations.services.pinterest.pinterest import PinterestService
from cogs.integrations.services.roblox.roblox import RobloxService
from cogs.integrations.services.tiktok.tiktok import TikTokService


class Integration(RobloxService, MinecraftService, FortniteService, PinterestService, TikTokService, CogMeta):
    """Third-party account integrations, including Roblox, Minecraft, Fortnite, Pinterest, and TikTok."""

    async def cog_load(self) -> None:
        # Discord only calls the first cog_load in the MRO, so each mixin that
        # owns a session or schema is bootstrapped explicitly.
        await RobloxService.cog_load(self)
        await self._mc_ensure_schema()
        await self._fn_ensure_schema()
        await PinterestService.cog_load(self)
        await TikTokService.cog_load(self)

    async def cog_unload(self) -> None:
        await RobloxService.cog_unload(self)
        await self._mc_close()
        await self._fn_close()
        await PinterestService.cog_unload(self)
        await TikTokService.cog_unload(self)


async def setup(bot: Bot) -> None:
    if bot.get_cog("Integration") is None:
        await bot.add_cog(Integration(bot))
