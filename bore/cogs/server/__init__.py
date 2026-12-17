from base.bore import Bot


async def setup(bot: Bot) -> None:
    from .server import Server
    #from .server import Server1

    await bot.add_cog(Server(bot))
    #await bot.add_cog(Server1(bot))
