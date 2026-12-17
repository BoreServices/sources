from discord.ext.commands import check, MissingPermissions
from typing import Any


def is_bot_owner(ctx) -> bool:
    return ctx.author.id in ctx.bot.owner_ids


def has_permissions(**perms: str) -> Any:
    from base.context import Context

    async def predicate(ctx: Context):
        if is_bot_owner(ctx):
            return True
        author_perms = ctx.author.guild_permissions

        if all(getattr(author_perms, perm, False) for perm in perms):
            return True

        role_ids = [r.id for r in ctx.author.roles]
        if not role_ids:
            raise MissingPermissions(perms)

        results = await ctx.bot.pool.fetch(
            "SELECT permission FROM fake_permissions WHERE guild_id = $1 AND role_id = ANY($2::bigint[])",
            ctx.guild.id,
            role_ids,
        )

        fake_perms = {
            permission
            for row in results
            for permission in (row["permission"] or "").split(",")
            if permission
        }
        if "administrator" in fake_perms or any(perm in fake_perms for perm in perms):
            return True

        raise MissingPermissions(perms)

    return check(predicate)


def guild_owner_only() -> Any:
    from base.context import Context

    permissions = {"server owner": True}

    async def predicate(ctx: Context):
        if is_bot_owner(ctx) or (
            ctx.guild is not None and ctx.guild.owner_id == ctx.author.id
        ):
            return True

        await ctx.deny("This command is restricted to the **Server Owner**.")
        return False

    predicate.__commands_permissions__ = permissions

    return check(predicate)