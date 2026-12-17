from base.bore import Bot


async def setup(bot: Bot) -> None:
    # Borebot's recursive loader may load both this package and integration.py.
    if bot.get_cog("Integration") is None:
        from .integration import Integration
        await bot.add_cog(Integration(bot))
