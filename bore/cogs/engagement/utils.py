"""Pure helpers shared by the Engagement package (no discord imports, so this
module stays unit-testable on its own).
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Optional, Tuple

import humanfriendly

# ---------------------------------------------------------------- durations #

# A bare integer is meaningless without a unit, so all patterns require one.
_RELATIVE_RE = re.compile(
    r"^\s*(?P<quantity>\d+(?:\.\d+)?)\s*(?P<unit>[a-zA-Z]+)\s*$"
)
_DURATION_PART = re.compile(r"(?P<quantity>\d+(?:\.\d+)?)\s*(?P<unit>[a-zA-Z]+)")
_HEX_COLOR_RE = re.compile(r"^#?(?:0x)?(?P<code>[0-9a-fA-F]{3}|[0-9a-fA-F]{6})$")
_MESSAGE_LINK_RE = re.compile(
    r"https?://\S*discord(?:app)?\.com/channels/"
    r"(?P<guild>\d{15,25})/(?P<channel>\d{15,25})/(?P<message>\d{15,25})"
)

# Compact spelling ("1d2h30m") fails humanfriendly's tokenizer, so normalize it
# to the spaced form it understands ("1d 2h 30m") before delegating.
_DIGIT_UNIT = re.compile(r"(?<=\d)(?=[a-zA-Z])")

_UNITS = {
    "s": 1, "sec": 1, "secs": 1, "second": 1, "seconds": 1,
    "m": 60, "min": 60, "mins": 1 * 60, "minute": 60, "minutes": 60,
    "h": 3600, "hr": 3600, "hrs": 3600, "hour": 3600, "hours": 3600,
    "d": 86400, "day": 86400, "days": 86400,
    "w": 604800, "week": 604800, "weeks": 604800,
}

_ABSOLUTE_FORMATS = (
    "%d/%m/%Y %H:%M:%S", "%d/%m/%Y %H:%M", "%d/%m/%Y",
    "%d-%m-%Y %H:%M:%S", "%d-%m-%Y %H:%M", "%d-%m-%Y",
    "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M", "%Y-%m-%d",
)


def parse_duration(text: str) -> Optional[float]:
    """Parse a duration such as ``2h``, ``1d2h30m`` or ``1 day 20 hrs`` into seconds.

    Returns ``None`` when the text is not a recognizable duration.
    """
    if not text or not text.strip():
        return None

    value = text.strip()

    # humanfriendly only accepts a single unit ("1 day", "2h"), so multi-unit
    # strings are handled here. Every part must use a known unit and the whole
    # string must be consumed.
    total = 0.0
    remainder = value
    for match in _DURATION_PART.finditer(value):
        factor = _UNITS.get(match["unit"].lower())
        if factor is None:
            break
        total += float(match["quantity"]) * factor
        remainder = remainder.replace(match.group(0), "", 1)
    else:
        if total > 0 and not remainder.strip(" ,"):
            return total

    normalized = _DIGIT_UNIT.sub(" ", value)
    try:
        return float(humanfriendly.parse_timespan(normalized))
    except Exception:
        pass

    # Fallback for the exact "2h" / "90d" spellings humanfriendly refuses.
    match = _RELATIVE_RE.fullmatch(value)
    if match and match["unit"].lower() in _UNITS:
        return float(match["quantity"]) * _UNITS[match["unit"].lower()]

    return None


def parse_when(
    text: str, now: Optional[datetime] = None
) -> Optional[datetime]:
    """Parse a duration from ``now`` or an absolute date into a UTC datetime.

    Durations win over dates (`2h` is always "two hours from now"). Naive
    timestamps are treated as UTC. Returns ``None`` when nothing parses.
    """
    reference = now or datetime.now(timezone.utc)

    seconds = parse_duration(text)
    if seconds is not None:
        return reference + timedelta(seconds=seconds)

    value = text.strip()
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        parsed = None

    if parsed is None:
        for fmt in _ABSOLUTE_FORMATS:
            try:
                parsed = datetime.strptime(value, fmt)
                break
            except ValueError:
                continue

    if parsed is None:
        return None

    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


# --------------------------------------------------------------------- misc #

def parse_hex_color(text: str) -> Optional[int]:
    """Turn `#ff0000`, `ff0000`, `#f00` or `0xff0000` into an int color."""
    match = _HEX_COLOR_RE.fullmatch(text.strip())
    if not match:
        return None
    code = match["code"]
    if len(code) == 3:
        code = "".join(ch * 2 for ch in code)
    return int(code, 16)


def parse_message_link(text: str) -> Optional[Tuple[Optional[int], Optional[int], int]]:
    """Resolve a Discord message link (or bare message id).

    Returns ``(guild_id, channel_id, message_id)``; guild/channel are ``None``
    for a bare id. Returns ``None`` when the text is neither.
    """
    value = (text or "").strip().strip("<>").strip()
    if not value:
        return None

    match = _MESSAGE_LINK_RE.search(value)
    if match:
        return int(match["guild"]), int(match["channel"]), int(match["message"])

    if value.isdigit() and 15 <= len(value) <= 22:
        return None, None, int(value)

    return None


# ------------------------------------------------------------------ leveling #

def xp_for_level(level: int) -> int:
    """XP required to advance from ``level`` to ``level + 1`` (MEE6-style curve)."""
    return 5 * level * level + 50 * level + 100


def total_xp_for_level(level: int) -> int:
    """Cumulative XP a member needs to reach ``level``."""
    if level <= 0:
        return 0
    # sum(5k^2 + 50k + 100, k=0 .. level-1), in integer math
    return (
        5 * level * (level - 1) * (2 * level - 1) // 6
        + 25 * level * (level - 1)
        + 100 * level
    )


def level_for_total_xp(total: int) -> int:
    """Inverse of :func:`total_xp_for_level`."""
    total = max(0, int(total))
    level = 0
    while total_xp_for_level(level + 1) <= total:
        level += 1
    return level


def progress_to_next_level(level: int, total: int) -> Tuple[int, int]:
    """How much XP a member has earned toward the next level, and the amount needed."""
    current = total_xp_for_level(level)
    nxt = total_xp_for_level(level + 1)
    return max(0, int(total) - current), max(1, nxt - current)


# ----------------------------------------------------------------- templates #

_TEMPLATE_TOKENS = (
    "{user.name}", "{user.mention}", "{user.avatar}",
    "{guild.name}", "{user}", "{level}", "{xp}",
)


def render_template(
    text: str,
    *,
    user,
    level: int,
    xp: int,
    guild_name: str,
) -> str:
    """Restricted variable replacement for level-up messages.

    Only the documented tokens are replaced — user text is never interpolated
    through ``str.format``, so braces like ``{title: ...}`` survive untouched
    (they belong to the bot's embed code, handled by EmbedBuilder later).
    """
    user_name = user if isinstance(user, str) else getattr(user, "name", str(user))
    mention = user_name if isinstance(user, str) else getattr(user, "mention", user_name)
    avatar = "" if isinstance(user, str) else str(getattr(user, "display_avatar", ""))

    mapping = {
        "{user.name}": str(user_name),
        "{user.mention}": str(mention),
        "{user.avatar}": avatar,
        "{guild.name}": guild_name,
        "{user}": str(user_name),
        "{level}": str(level),
        "{xp}": str(xp),
    }

    for token in _TEMPLATE_TOKENS:
        if token in text:
            text = text.replace(token, mapping[token])
    return text
