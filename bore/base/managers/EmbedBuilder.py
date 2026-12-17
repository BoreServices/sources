import re

import discord
from discord.ext import commands
from loguru import logger

_PARSE_ERRORS = (ValueError, TypeError, IndexError)

# Keys a `$v{key:value}` part may start with. Used to split parts without
# breaking a literal `$v` typed inside a value.
_PART_KEYS = "|".join(
    (
        "content",
        "title",
        "description",
        "color",
        "image",
        "thumbnail",
        "author",
        "field",
        "footer",
        "button",
    )
)


class EmbedBuilder:
    @staticmethod
    def ordinal(num: int) -> str:
        """Convert from number to ordinal (10 - 10th)"""
        numb = str(int(num))
        if numb.endswith(("11", "12", "13")):
            return numb + "th"
        if numb.endswith("1"):
            return numb + "st"
        elif numb.endswith("2"):
            return numb + "nd"
        elif numb.endswith("3"):
            return numb + "rd"
        else:
            return numb + "th"

    def get_parts(params):  # type: ignore
        params = params.replace("{embed}", "")  # type: ignore
        # Split only on a `$v` that opens a known key, so a literal `$v` typed
        # inside a value stays part of the value.
        parts = re.split(rf"\$v(?=\{{(?:{_PART_KEYS}):)", params)
        return [
            p.strip().removeprefix("{").removesuffix("}") for p in parts if p.strip()
        ]

    def embed_replacement(user: discord.Member, params: str = None):  # type: ignore
        if params is None:
            return None
        if "{user}" in params:
            params = params.replace(
                "{user}", str(user.name)
            )
        if "{user.mention}" in params:
            params = params.replace("{user.mention}", user.mention)
        if "{user.name}" in params:
            params = params.replace("{user.name}", user.name)
        if "{user.avatar}" in params:
            params = params.replace("{user.avatar}", str(user.display_avatar.url))
        if "{user.joined_at}" in params:
            params = params.replace(
                "{user.joined_at}",
                discord.utils.format_dt(user.joined_at, style="R"),  # type: ignore
            )
        if "{user.created_at}" in params:
            params = params.replace(
                "{user.created_at}", discord.utils.format_dt(user.created_at, style="R")
            )
        if "{user.discriminator}" in params:
            params = params.replace("{user.discriminator}", user.discriminator)
        if "{guild.name}" in params:
            params = params.replace("{guild.name}", user.guild.name)
        if "{guild.count}" in params:
            params = params.replace("{guild.count}", str(user.guild.member_count))
        if "{guild.count.format}" in params:
            params = params.replace(
                "{guild.count.format}",
                EmbedBuilder.ordinal(len(user.guild.members)),  # type: ignore
            )
        if "{guild.id}" in params:
            params = params.replace("{guild.id}", str(user.guild.id))
        if "{guild.created_at}" in params:
            params = params.replace(
                "{guild.created_at}",
                discord.utils.format_dt(user.guild.created_at, style="R"),
            )
        if "{guild.boost_count}" in params:
            params = params.replace(
                "{guild.boost_count}", str(user.guild.premium_subscription_count)
            )
        if "{guild.booster_count}" in params:
            params = params.replace(
                "{guild.booster_count}", str(len(user.guild.premium_subscribers))
            )
        if "{guild.boost_count.format}" in params:
            params = params.replace(
                "{guild.boost_count.format}",
                EmbedBuilder.ordinal(user.guild.premium_subscription_count),  # type: ignore
            )
        if "{guild.booster_count.format}" in params:
            params = params.replace(
                "{guild.booster_count.format}",
                EmbedBuilder.ordinal(len(user.guild.premium_subscribers)),  # type: ignore
            )
        if "{guild.boost_tier}" in params:
            params = params.replace("{guild.boost_tier}", str(user.guild.premium_tier))
        if "{guild.vanity}" in params:
            params = params.replace(
                "{guild.vanity}",
                "/" + (user.guild.vanity_url_code or "none"),
            )
        if "{invisible}" in params:
            params = params.replace("{invisible}", "2B2D31")
        if "{botcolor}" in params:
            params = params.replace("{botcolor}", "7d7ead")
        if "{guild.icon}" in params:
            if user.guild.icon:
                params = params.replace("{guild.icon}", user.guild.icon.url)
            else:
                params = params.replace("{guild.icon}", "https://none.none")

        return params

    async def to_object(params):  # type: ignore
        x = {}
        fields = []
        content = None
        view = discord.ui.View()

        for part in EmbedBuilder.get_parts(params):
            if part.startswith("content:"):
                content = part[len("content:") :]

            if part.startswith("title:"):
                x["title"] = part[len("title:") :]

            if part.startswith("description:"):
                x["description"] = part[len("description:") :]

            if part.startswith("color:"):
                try:
                    x["color"] = int(part[len("color:") :].replace("#", ""), 16)
                except _PARSE_ERRORS:
                    logger.warning("EmbedBuilder: bad color part {!r}", part)
                    x["color"] = 0x2F3136

            if part.startswith("image:"):
                x["image"] = {"url": part[len("image:") :]}

            if part.startswith("thumbnail:"):
                x["thumbnail"] = {"url": part[len("thumbnail:") :]}

            if part.startswith("author:"):
                z = part[len("author:") :].split(" && ")
                try:
                    name = z[0] if z[0] else None
                except _PARSE_ERRORS:
                    name = None
                try:
                    icon_url = z[1] if z[1] else None
                except _PARSE_ERRORS:
                    icon_url = None
                try:
                    url = z[2] if z[2] else None
                except _PARSE_ERRORS:
                    url = None

                x["author"] = {"name": name}
                if icon_url:
                    x["author"]["icon_url"] = icon_url
                if url:
                    x["author"]["url"] = url

            if part.startswith("field:"):
                z = part[len("field:") :].split(" && ")
                try:
                    name = z[0] if z[0] else None
                except _PARSE_ERRORS:
                    name = None
                try:
                    value = z[1] if z[1] else None
                except _PARSE_ERRORS:
                    value = None
                try:
                    inline = z[2] if z[2] else True
                except _PARSE_ERRORS:
                    inline = True

                if isinstance(inline, str):
                    if inline == "true":
                        inline = True

                    elif inline == "false":
                        inline = False

                fields.append({"name": name, "value": value, "inline": inline})

            if part.startswith("footer:"):
                z = part[len("footer:") :].split(" && ")
                try:
                    text = z[0] if z[0] else None
                except _PARSE_ERRORS:
                    text = None
                try:
                    icon_url = z[1] if z[1] else None
                except _PARSE_ERRORS:
                    icon_url = None
                x["footer"] = {"text": text}
                if icon_url:
                    x["footer"]["icon_url"] = icon_url

            if part.startswith("button:"):
                z = part[len("button:") :].split(" && ")
                disabled = True
                style = discord.ButtonStyle.gray
                emoji = None
                label = None
                url = None
                for m in z:
                    if "label:" in m:
                        label = m.replace("label:", "")
                    if "url:" in m:
                        url = m.replace("url:", "").strip()
                        disabled = False
                    if "emoji:" in m:
                        emoji = m.replace("emoji:", "").strip()
                    if "disabled" in m:
                        disabled = True
                    if "style:" in m:
                        if m.replace("style:", "").strip() == "red":
                            style = discord.ButtonStyle.red
                        elif m.replace("style:", "").strip() == "green":
                            style = discord.ButtonStyle.green
                        elif m.replace("style:", "").strip() == "gray":
                            style = discord.ButtonStyle.gray
                        elif m.replace("style:", "").strip() == "blue":
                            style = discord.ButtonStyle.blurple

                view.add_item(
                    discord.ui.Button(
                        style=style,
                        label=label,
                        emoji=emoji,
                        url=url,
                        disabled=disabled,
                    )
                )

        if not x:
            embed = None
        else:
            x["fields"] = fields
            embed = discord.Embed.from_dict(x)
        return content, embed, view


class EmbedScript(commands.Converter):
    async def convert(self, ctx: commands.Context, argument: str):
        x = await EmbedBuilder.to_object(
            EmbedBuilder.embed_replacement(ctx.author, argument)  # type: ignore
        )
        if x[0] or x[1]:
            return {"content": x[0], "embed": x[1], "view": x[2]}
        return {"content": EmbedBuilder.embed_replacement(ctx.author, argument)}  # type: ignore

async def send_embed(destination, message, member):
    processed_message = EmbedBuilder.embed_replacement(member, message)  # type: ignore
    content, embed, view = await EmbedBuilder.to_object(processed_message)
    await destination.send(
        content=content or processed_message,
        embed=embed,
        view=view if content or embed else None,
    )
