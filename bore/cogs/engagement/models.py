"""Typed rows and tuning constants for the Engagement package.

Column names mirror the live schema owned by ``base/schema/schema.sql`` (the
authoritative DDL for this bot): ``giveaways.status`` / ``giveaways.winners``
instead of the spec's ``ended``/``cancelled``/``winner_count``, and
``level_settings.levelup_message`` instead of ``message_template``.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Optional

# ---------------------------------------------------------------- constants #

# Giveaways
MAX_WINNERS = 50
MAX_ACTIVE_GIVEAWAYS = 25
MIN_DURATION_SECONDS = 10
MAX_DURATION_SECONDS = 90 * 86400          # 90 days
MAX_MEDIA_BYTES = 8_000_000                # largest image we re-upload for embeds
ENTRY_EMBED_DEBOUNCE_SECONDS = 10          # live entry count edit batching

# Leveling
XP_MIN = 15
XP_MAX = 25
XP_COOLDOWN_SECONDS = 60
XP_RATE_MIN = 0.1
XP_RATE_MAX = 10.0
MAX_LEVEL = 500
MESSAGE_MODES = ("channel", "pm", "context", "none")
TOGGLE_ON = {"on", "yes", "true", "enable", "enabled", "1"}
TOGGLE_OFF = {"off", "no", "false", "disable", "disabled", "0"}
LEADERBOARD_PAGE_SIZE = 10
LEADERBOARD_ROW_LIMIT = 200
COOLDOWN_PRUNE_THRESHOLD = 10_000

DEFAULT_LEVELUP_MESSAGE = (
    "🎉 {user.mention} just reached **level {level}** in **{guild.name}**! ({xp} XP)"
)


# -------------------------------------------------------------------- models #

@dataclass(slots=True)
class Giveaway:
    """A single giveaway row (``giveaways`` table)."""

    id: int
    guild_id: int
    channel_id: int
    message_id: int
    host_ids: list[int]
    prize: str
    description: Optional[str]
    color: Optional[int]
    image_url: Optional[str]
    thumbnail_url: Optional[str]
    winners: int
    award_role_ids: list[int]
    required_role_ids: list[int]
    min_level: Optional[int]
    max_level: Optional[int]
    min_account_age_days: Optional[int]
    min_stay_days: Optional[int]
    status: str
    winner_ids: list[int]
    created_by: Optional[int]
    ends_at: datetime
    ended_at: Optional[datetime] = None
    created_at: Optional[datetime] = None

    @property
    def active(self) -> bool:
        return self.status == "active"

    @property
    def ended(self) -> bool:
        return self.status == "ended"

    @property
    def cancelled(self) -> bool:
        return self.status == "cancelled"

    @classmethod
    def from_record(cls, row) -> "Giveaway":
        return cls(
            id=row["id"],
            guild_id=row["guild_id"],
            channel_id=row["channel_id"],
            message_id=row["message_id"],
            host_ids=list(row["host_ids"] or []),
            prize=row["prize"],
            description=row["description"],
            color=row["color"],
            image_url=row["image_url"],
            thumbnail_url=row["thumbnail_url"],
            winners=row["winners"],
            award_role_ids=list(row["award_role_ids"] or []),
            required_role_ids=list(row["required_role_ids"] or []),
            min_level=row["min_level"],
            max_level=row["max_level"],
            min_account_age_days=row["min_account_age_days"],
            min_stay_days=row["min_stay_days"],
            status=row["status"],
            winner_ids=list(row["winner_ids"] or []),
            created_by=row["created_by"],
            ends_at=row["ends_at"],
            ended_at=row["ended_at"],
            created_at=row["created_at"],
        )


@dataclass(slots=True)
class LevelSettings:
    """Guild configuration for the leveling system (``level_settings`` row)."""

    # The live table defaults ``enabled`` to FALSE: servers opt in with
    # `levels unlock`, matching the existing `levels lock/unlock` commands.
    enabled: bool = False
    xp_rate: float = 1.0
    message_mode: str = "channel"
    message_template: Optional[str] = None
    stack_roles: bool = True
    leaderboard_title: Optional[str] = None

    @classmethod
    def from_record(cls, row) -> "LevelSettings":
        return cls(
            enabled=row["enabled"],
            xp_rate=float(row["xp_rate"]),
            message_mode=row["message_mode"] or "channel",
            message_template=row["levelup_message"],
            stack_roles=row["stack_roles"],
            leaderboard_title=row["leaderboard_title"],
        )

    @classmethod
    def fallback(cls) -> "LevelSettings":
        return cls()
