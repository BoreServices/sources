"""Webhook: create your own webhooks and post through them from chat.

A row stores both the Discord webhook id and its token, so sending rebuilds a
`discord.Webhook.partial` locally instead of calling `channel.webhooks()` for
every message.

This is a command mixin merged into the Server cog (Server(PingOnJoinMixin,
WebhookMixin, CogMeta)). The owning cog supplies self.bot and calls webhook_load
from its own cog_load.
"""

from __future__ import annotations

import secrets
from typing import Any, Dict, List, Optional, Union

import discord
from discord import AllowedMentions, Embed, Member, Message
from discord.ext import commands
from discord.utils import format_dt
from loguru import logger

from base.config import COLORS
from base.context import Context
from base.managers.EmbedBuilder import EmbedScript
from base.managers.predicates import has_permissions

MAX_NAME_LENGTH = 100
ID_ATTEMPTS = 5
FIELDS_PER_PAGE = 25

# A partial webhook carries no client default, so Discord's permissive mention
# rules would let user text ping everyone or roles.
MENTIONS = AllowedMentions(everyone=False, roles=False, users=True)

# Whitelisted columns. Values are never interpolated into SQL; only these
# identifiers are allowed to reach the column position of an UPDATE.
_COLUMNS = ("locked", "name", "avatar_url")

# Admins may remove or rename any webhook, but only the creator may speak
# through one: a webhook posts with the identity its owner chose.
_ADMIN_ACTIONS = ("delete", "rename")

SCHEMA = """
CREATE TABLE IF NOT EXISTS webhooks (
    guild_id      BIGINT       NOT NULL,
    identifier    TEXT         NOT NULL,
    channel_id    BIGINT       NOT NULL,
    webhook_id    BIGINT       NOT NULL,
    webhook_token TEXT         NOT NULL,
    owner_id      BIGINT       NOT NULL,
    locked        BOOL         NOT NULL DEFAULT FALSE,
    avatar_url    TEXT,
    name          TEXT         NOT NULL,
    created_at    TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
    PRIMARY KEY (guild_id, identifier)
);

CREATE INDEX IF NOT EXISTS webhooks_channel ON webhooks(guild_id, channel_id);
CREATE INDEX IF NOT EXISTS webhooks_owner ON webhooks(guild_id, owner_id);
"""


def _in_guild() -> Any:
    # Webhooks only exist inside a guild, and has_permissions reads guild
    # attributes, so this ships as a local check like pingonjoin's.
    async def predicate(ctx: Context) -> bool:
        if ctx.guild is None:
            await ctx.warn("This command can only be used in a **server**.")
            return False
        return True

    return commands.check(predicate)


class WebhookRepo:
    """Async database layer for webhooks.

    Every read and write goes through this class so the SQL is written once and
    the rest of the mixin deals in typed rows.
    """

    def __init__(self, pool) -> None:
        self.pool = pool

    async def insert(
        self,
        guild_id: int,
        identifier: str,
        channel_id: int,
        webhook_id: int,
        webhook_token: str,
        owner_id: int,
        name: str,
    ) -> None:
        await self.pool.execute(
            """INSERT INTO webhooks (guild_id, identifier, channel_id, webhook_id, webhook_token, owner_id, name)
               VALUES ($1, $2, $3, $4, $5, $6, $7)""",
            guild_id,
            identifier,
            channel_id,
            webhook_id,
            webhook_token,
            owner_id,
            name,
        )

    async def get(self, guild_id: int, identifier: str) -> Optional[Dict[str, Any]]:
        row = await self.pool.fetchrow(
            "SELECT * FROM webhooks WHERE guild_id = $1 AND identifier = $2",
            guild_id,
            identifier,
        )
        return dict(row) if row else None

    async def get_by_webhook_id(self, guild_id: int, webhook_id: int) -> Optional[Dict[str, Any]]:
        row = await self.pool.fetchrow(
            "SELECT * FROM webhooks WHERE guild_id = $1 AND webhook_id = $2",
            guild_id,
            webhook_id,
        )
        return dict(row) if row else None

    async def list(self, guild_id: int, owner_id: Optional[int] = None) -> List[Dict[str, Any]]:
        if owner_id is None:
            rows = await self.pool.fetch(
                "SELECT * FROM webhooks WHERE guild_id = $1 ORDER BY created_at", guild_id
            )
        else:
            rows = await self.pool.fetch(
                "SELECT * FROM webhooks WHERE guild_id = $1 AND owner_id = $2 ORDER BY created_at",
                guild_id,
                owner_id,
            )
        return [dict(row) for row in rows]

    async def set_field(self, guild_id: int, identifier: str, column: str, value: Any) -> None:
        if column not in _COLUMNS:
            raise ValueError(f"Unknown webhook column: {column}")
        await self.pool.execute(
            f"UPDATE webhooks SET {column} = $3 WHERE guild_id = $1 AND identifier = $2",
            guild_id,
            identifier,
            value,
        )

    async def recreate(
        self, guild_id: int, identifier: str, webhook_id: int, webhook_token: str
    ) -> None:
        # One UPDATE so a row can never end up with a new id and an old token.
        await self.pool.execute(
            """UPDATE webhooks SET webhook_id = $3, webhook_token = $4
               WHERE guild_id = $1 AND identifier = $2""",
            guild_id,
            identifier,
            webhook_id,
            webhook_token,
        )

    async def delete(self, guild_id: int, identifier: str) -> bool:
        result = await self.pool.execute(
            "DELETE FROM webhooks WHERE guild_id = $1 AND identifier = $2",
            guild_id,
            identifier,
        )
        return result.endswith("1")


class WebhookMixin:
    """Webhook commands, mixed into the Server cog."""

    async def webhook_load(self) -> None:
        self.webhook_repo = WebhookRepo(self.bot.pool)
        await self.bot.pool.execute(SCHEMA)

    # ------------------------------------------------------------- commands #

    @commands.group(
        name="webhook",
        aliases=["webhooks", "hook", "whook"],
        invoke_without_command=True,
        description="Create webhooks and post through them",
        example="create",
    )
    @_in_guild()
    async def webhook(self, ctx: Context):
        return await ctx.send_help(ctx.command)

    @webhook.command(name="create", aliases=["add", "new"], description="Create a webhook in this channel", example="Bore Logs")
    @has_permissions(manage_webhooks=True)
    @_in_guild()
    async def webhook_create(self, ctx: Context, *, name: str):
        if not hasattr(ctx.channel, "create_webhook"):
            return await ctx.warn("This **channel** does not support webhooks.")

        cleaned = name.strip()
        if not cleaned:
            return await ctx.warn("Give the **webhook** a name.")
        if len(cleaned) > MAX_NAME_LENGTH:
            return await ctx.warn(f"A webhook **name** is limited to **{MAX_NAME_LENGTH}** characters.")

        identifier = await self._new_identifier(ctx.guild.id)
        if identifier is None:
            return await ctx.warn("Could not find a free **identifier**, try again.")

        try:
            created = await ctx.channel.create_webhook(
                name=cleaned, reason=f"Webhook created for {ctx.author} via ,webhook create"
            )
        except discord.Forbidden:
            return await ctx.deny("I am missing **Manage Webhooks** in this channel.")
        except discord.HTTPException as exc:
            return await ctx.warn(f"Discord refused to create the **webhook**: {exc}")

        await self.webhook_repo.insert(
            ctx.guild.id,
            identifier,
            ctx.channel.id,
            created.id,
            created.token,
            ctx.author.id,
            cleaned,
        )
        return await ctx.approve(
            f"Created webhook `{identifier}` in {ctx.channel.mention}. "
            f"Use `,webhook send {identifier} <message>` to send through it."
        )

    @webhook.command(name="delete", aliases=["remove", "del"], description="Delete a webhook and forget it", example="a1b2c3")
    @has_permissions(manage_webhooks=True)
    @_in_guild()
    async def webhook_delete(self, ctx: Context, identifier: str):
        row = await self._resolve_webhook(ctx, identifier)
        if row is None:
            return
        if not self._can_webhook_action("delete", ctx.author, row):
            return await self._deny_action(ctx, "delete", row)

        stale = False
        try:
            await self._webhook_partial(row).delete()
        except discord.NotFound:
            stale = True
        except discord.Forbidden:
            return await ctx.deny("I am missing **Manage Webhooks** to delete that webhook.")
        except discord.HTTPException as exc:
            return await ctx.warn(f"Discord refused to delete the **webhook**: {exc}")

        await self.webhook_repo.delete(ctx.guild.id, row["identifier"])
        if stale:
            return await ctx.approve(
                f"Removed **stale entry** `{row['identifier']}`. That webhook no longer existed on Discord."
            )
        return await ctx.approve(f"Webhook `{row['identifier']}` has been **deleted**.")

    @webhook.command(name="list", aliases=["all"], description="List the webhooks you can use")
    @_in_guild()
    async def webhook_list(self, ctx: Context):
        # An admin sees the whole guild, anyone else only their own rows.
        owner_id = None if ctx.author.guild_permissions.manage_webhooks else ctx.author.id
        rows = await self.webhook_repo.list(ctx.guild.id, owner_id)
        if not rows:
            return await ctx.warn("There are no **webhooks** to show you.")

        embeds: List[Embed] = []
        for index in range(0, len(rows), FIELDS_PER_PAGE):
            embed = Embed(
                title=f"Webhooks in {ctx.guild.name} ({len(rows)})",
                color=COLORS.neutral,
            )
            for row in rows[index : index + FIELDS_PER_PAGE]:
                channel = ctx.guild.get_channel(row["channel_id"])
                owner = ctx.guild.get_member(row["owner_id"])
                target = f"#{channel.name}" if channel else "a deleted channel"
                owner_label = owner.mention if owner else f"<@{row['owner_id']}>"
                state = "locked" if row["locked"] else "unlocked"
                embed.add_field(
                    name=f"`{row['identifier']}`",
                    value=f"{target}, owned by {owner_label}, {state}",
                )
            embeds.append(embed)
        return await ctx.paginate(embeds)

    @webhook.command(name="send", aliases=["post", "say"], description="Send a message through one of your webhooks", example="a1b2c3 hello there")
    @has_permissions(manage_webhooks=True)
    @_in_guild()
    async def webhook_send(self, ctx: Context, identifier: str, *, script: EmbedScript = None):  # type: ignore
        row = await self._resolve_webhook(ctx, identifier)
        if row is None:
            return
        if not self._can_webhook_action("send", ctx.author, row):
            return await self._deny_action(ctx, "send", row)
        if script is None:
            return await ctx.warn("Enter a **message** or an embed script.")

        payload = self._script_payload(script)
        if payload is None:
            return await ctx.warn("That **message** was empty.")

        try:
            await self._send_via_webhook(row, username=row["name"], **payload)
        except discord.NotFound:
            return await ctx.warn(
                f"Webhook `{row['identifier']}` is **stale** and its channel is gone. Nothing was sent."
            )
        except discord.Forbidden:
            return await ctx.deny("That webhook can no longer post in its **channel**.")
        except discord.HTTPException as exc:
            return await ctx.warn(f"Discord refused the **webhook send**: {exc}")

    @webhook.command(name="edit", aliases=["update"], description="Edit a message that one of your webhooks sent", example="<message link> edited text")
    @has_permissions(manage_webhooks=True)
    @_in_guild()
    async def webhook_edit(self, ctx: Context, message_ref: Message, *, script: EmbedScript = None):  # type: ignore
        if message_ref.guild != ctx.guild:
            return await ctx.warn("That message is in another **server**.")
        if message_ref.webhook_id is None:
            return await ctx.warn("That message was not sent by a **webhook**.")

        row = await self.webhook_repo.get_by_webhook_id(ctx.guild.id, message_ref.webhook_id)
        if row is None:
            return await ctx.warn("That message was sent by a webhook I do not **store**.")
        if not self._can_webhook_action("edit", ctx.author, row):
            return await self._deny_action(ctx, "edit", row)
        if script is None:
            return await ctx.warn("Enter a **message** or an embed script.")

        payload = self._script_payload(script)
        if payload is None:
            return await ctx.warn("That **message** was empty.")

        try:
            await self._send_via_webhook(row, message_id=message_ref.id, **payload)
        except discord.NotFound:
            return await ctx.warn(
                f"Either webhook `{row['identifier']}` or that **message** is gone. Nothing was edited."
            )
        except discord.Forbidden:
            return await ctx.deny("That webhook can no longer edit messages in its **channel**.")
        except discord.HTTPException as exc:
            return await ctx.warn(f"Discord refused the **webhook edit**: {exc}")
        return await ctx.approve(f"Edited webhook **message**: {message_ref.jump_url}")

    @webhook.command(name="lock", aliases=["freeze"], description="Lock a webhook so only you may send through it", example="a1b2c3")
    @has_permissions(manage_webhooks=True)
    @_in_guild()
    async def webhook_lock(self, ctx: Context, identifier: str):
        row = await self._resolve_webhook(ctx, identifier)
        if row is None:
            return
        if not self._can_webhook_action("lock", ctx.author, row):
            return await self._deny_action(ctx, "lock", row)

        await self.webhook_repo.set_field(ctx.guild.id, row["identifier"], "locked", True)
        return await ctx.approve(
            f"Webhook `{row['identifier']}` is **locked**. Only you may send through it now."
        )

    @webhook.command(name="unlock", aliases=["unfreeze"], description="Unlock one of your webhooks", example="a1b2c3")
    @has_permissions(manage_webhooks=True)
    @_in_guild()
    async def webhook_unlock(self, ctx: Context, identifier: str):
        row = await self._resolve_webhook(ctx, identifier)
        if row is None:
            return
        if not self._can_webhook_action("unlock", ctx.author, row):
            return await self._deny_action(ctx, "unlock", row)

        await self.webhook_repo.set_field(ctx.guild.id, row["identifier"], "locked", False)
        return await ctx.approve(f"Webhook `{row['identifier']}` is **unlocked**.")

    @webhook.command(name="avatar", aliases=["icon"], description="Change the avatar a webhook posts with", example="a1b2c3 <url or attachment>")
    @has_permissions(manage_webhooks=True)
    @_in_guild()
    async def webhook_avatar(self, ctx: Context, identifier: str, source: Union[discord.Attachment, str] = None):
        row = await self._resolve_webhook(ctx, identifier)
        if row is None:
            return
        if not self._can_webhook_action("avatar", ctx.author, row):
            return await self._deny_action(ctx, "avatar", row)

        miscellaneous = self.bot.get_cog("Miscellaneous")
        if miscellaneous is None:
            return await ctx.warn("The image helper is unavailable, so I cannot read that **source**.")
        # `customize avatar` already resolves attachments and URLs into bytes and
        # enforces Discord's image type and 8 MB limits, so borrow it.
        data = await miscellaneous._fetch_image(ctx, source)
        if data is None:
            return

        try:
            edited = await self._webhook_partial(row).edit(
                avatar=data, reason=f"Webhook avatar changed for {ctx.author}"
            )
        except discord.NotFound:
            return await ctx.warn(
                f"Webhook `{row['identifier']}` no longer exists. Run `,webhook recreate {row['identifier']}` first."
            )
        except discord.Forbidden:
            return await ctx.deny("I am missing **Manage Webhooks** to change that webhook's **avatar**.")
        except discord.HTTPException as exc:
            return await ctx.warn(f"Discord refused the **avatar** change: {exc}")

        avatar_url = edited.avatar.url if edited.avatar else None
        await self.webhook_repo.set_field(ctx.guild.id, row["identifier"], "avatar_url", avatar_url)
        return await ctx.approve(f"Updated the **avatar** of webhook `{row['identifier']}`.")

    @webhook.command(name="recreate", aliases=["fix", "refresh"], description="Rebuild a webhook that no longer exists", example="a1b2c3")
    @has_permissions(manage_webhooks=True)
    @_in_guild()
    async def webhook_recreate(self, ctx: Context, identifier: str):
        row = await self._resolve_webhook(ctx, identifier)
        if row is None:
            return
        if not self._can_webhook_action("recreate", ctx.author, row):
            return await self._deny_action(ctx, "recreate", row)

        if not await self._webhook_recreate_internal(row):
            return await ctx.warn(
                f"The **channel** for webhook `{row['identifier']}` no longer exists, so its entry was left untouched."
            )
        return await ctx.approve(
            f"Webhook `{row['identifier']}` was **recreated** with the same name in that channel."
        )

    @webhook.command(name="info", aliases=["show", "view"], description="Inspect a single webhook", example="a1b2c3")
    @_in_guild()
    async def webhook_info(self, ctx: Context, identifier: str):
        row = await self._resolve_webhook(ctx, identifier)
        if row is None:
            return

        channel = ctx.guild.get_channel(row["channel_id"])
        # info only reads, so the gate is visibility: you own the row or you can
        # see the channel it posts in.
        if ctx.author.id != row["owner_id"] and not (
            channel is not None and channel.permissions_for(ctx.author).view_channel
        ):
            return await ctx.deny("You can neither **own** that webhook nor see its channel.")

        fields = [
            {"name": "Identifier", "value": f"`{row['identifier']}`", "inline": True},
            {"name": "Name", "value": row["name"], "inline": True},
            {
                "name": "Channel",
                "value": channel.mention if channel else "Deleted channel",
                "inline": True,
            },
            {"name": "Owner", "value": f"<@{row['owner_id']}>", "inline": True},
            {"name": "Created", "value": format_dt(row["created_at"], style="R"), "inline": True},
            {
                "name": "Status",
                "value": "Locked" if row["locked"] else "Unlocked",
                "inline": True,
            },
            {
                "name": "Jump",
                "value": channel.jump_url if channel else "Unavailable",
                "inline": True,
            },
        ]
        if row["avatar_url"]:
            fields.append({"name": "Avatar", "value": f"<{row['avatar_url']}>", "inline": False})

        return await ctx.embed(
            title=f"Webhook `{row['identifier']}`",
            fields=fields,
            color=COLORS.neutral,
            thumbnail=row["avatar_url"],
        )

    @webhook.command(name="rename", aliases=["name"], description="Rename one of your webhooks", example="a1b2c3 Bore Logs")
    @has_permissions(manage_webhooks=True)
    @_in_guild()
    async def webhook_rename(self, ctx: Context, identifier: str, *, name: str):
        row = await self._resolve_webhook(ctx, identifier)
        if row is None:
            return
        if not self._can_webhook_action("rename", ctx.author, row):
            return await self._deny_action(ctx, "rename", row)

        cleaned = name.strip()
        if not cleaned:
            return await ctx.warn("Give the **webhook** a new name.")
        if len(cleaned) > MAX_NAME_LENGTH:
            return await ctx.warn(f"A webhook **name** is limited to **{MAX_NAME_LENGTH}** characters.")

        try:
            await self._webhook_partial(row).edit(
                name=cleaned, reason=f"Webhook renamed by {ctx.author}"
            )
        except discord.NotFound:
            return await ctx.warn(
                f"Webhook `{row['identifier']}` no longer exists. Run `,webhook recreate {row['identifier']}` first."
            )
        except discord.Forbidden:
            return await ctx.deny("I am missing **Manage Webhooks** to rename that webhook.")
        except discord.HTTPException as exc:
            return await ctx.warn(f"Discord refused the **rename**: {exc}")

        await self.webhook_repo.set_field(ctx.guild.id, row["identifier"], "name", cleaned)
        return await ctx.approve(f"Webhook `{row['identifier']}` is now named **{cleaned}**.")

    # -------------------------------------------------------------- helpers #

    def _script_payload(self, script: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        # EmbedScript can also build a view. Webhooks cannot host components
        # reliably through a partial, so only content and embed reach the payload.
        content, embed = script.get("content"), script.get("embed")
        if content is None and embed is None:
            return None
        return {"content": content, "embed": embed}

    def _webhook_partial(self, row: Dict[str, Any]) -> discord.Webhook:
        # The stored token lets a send authenticate directly. Rebuilding the
        # object is free; fetching channel.webhooks() on every send would not be,
        # and it needs Manage Channels access the owner may not have.
        return discord.Webhook.partial(
            row["webhook_id"], row["webhook_token"], session=self.bot.http._HTTPClient__session
        )

    def _can_webhook_action(self, action: str, invoker: Member, row: Dict[str, Any]) -> bool:
        if invoker.id == row["owner_id"]:
            return True
        return action in _ADMIN_ACTIONS and invoker.guild_permissions.manage_webhooks

    async def _deny_action(self, ctx: Context, action: str, row: Dict[str, Any]) -> Message:
        return await ctx.deny(
            f"Webhook `{row['identifier']}` belongs to <@{row['owner_id']}>: only its **owner** may **{action}** it."
        )

    async def _resolve_webhook(self, ctx: Context, identifier: str) -> Optional[Dict[str, Any]]:
        row = await self.webhook_repo.get(ctx.guild.id, identifier.lower())
        if row is None:
            await ctx.warn(f"No **webhook** found with identifier `{identifier}`.")
        return row

    async def _new_identifier(self, guild_id: int) -> Optional[str]:
        for _ in range(ID_ATTEMPTS):
            identifier = secrets.token_hex(3)
            if await self.webhook_repo.get(guild_id, identifier) is None:
                return identifier
        return None

    async def _send_via_webhook(
        self, row: Dict[str, Any], *, message_id: Optional[int] = None, **payload
    ):
        payload.setdefault("allowed_mentions", MENTIONS)
        webhook = self._webhook_partial(row)
        try:
            if message_id is None:
                return await webhook.send(wait=True, **payload)
            return await webhook.edit_message(message_id, **payload)
        except discord.NotFound:
            # One retry, no loop: the usual cause is a webhook deleted in the
            # Discord UI, which recreate fixes. Anything still NotFound after
            # that is a missing message or lost access and must surface.
            if not await self._webhook_recreate_internal(row):
                raise
            fresh = await self.webhook_repo.get(row["guild_id"], row["identifier"])
            webhook = self._webhook_partial(fresh)
            if message_id is None:
                return await webhook.send(wait=True, **payload)
            return await webhook.edit_message(message_id, **payload)

    async def _webhook_recreate_internal(self, row: Dict[str, Any]) -> bool:
        # Same identifier, name and channel: only webhook_id and webhook_token
        # change. Shared by `webhook recreate` and the NotFound retry above so
        # both paths rebuild a stale row the same way.
        channel = self.bot.get_channel(row["channel_id"])
        if channel is None or not hasattr(channel, "create_webhook"):
            return False

        try:
            await self._webhook_partial(row).delete()
        except discord.NotFound:
            pass
        except discord.Forbidden as exc:
            # Losing the stale webhook is survivable, keeping the row working is not.
            logger.debug(f"Webhook {row['webhook_id']} could not be deleted before recreate: {exc}")

        created = await channel.create_webhook(
            name=row["name"], reason=f"Webhook recreated for {row['owner_id']}"
        )
        await self.webhook_repo.recreate(row["guild_id"], row["identifier"], created.id, created.token)
        return True
