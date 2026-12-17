async def setup(bot) -> None:
    from .engagement import Engagement

    await bot.add_cog(Engagement(bot))
