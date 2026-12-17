"""Unit tests for the pure helpers in cogs.engagement.utils.

Run with: python -m pytest tests/test_engagement_utils.py
or:       python tests/test_engagement_utils.py
"""
from __future__ import annotations

import os
import sys
from datetime import datetime, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from cogs.engagement.utils import (  # noqa: E402
    level_for_total_xp,
    parse_duration,
    parse_hex_color,
    parse_message_link,
    parse_when,
    progress_to_next_level,
    render_template,
    total_xp_for_level,
)


def test_parse_duration_simple():
    assert parse_duration("2h") == 7200
    assert parse_duration("90s") == 90
    assert parse_duration("1 day 20 hrs") == 86400 + 20 * 3600


def test_parse_duration_compact():
    # "1d2h30m" must be consumed whole, not stop at the first unit.
    assert parse_duration("1d2h30m") == 86400 + 2 * 3600 + 30 * 60


def test_parse_duration_invalid():
    assert parse_duration("") is None
    # humanfriendly accepts a bare number as seconds.
    assert parse_duration("5") == 5
    assert parse_duration("2 parsecs") is None
    assert parse_duration("abc") is None


def test_parse_when_duration_and_absolute():
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    assert parse_when("2h", now) == datetime(2026, 1, 1, 2, tzinfo=timezone.utc)
    # Naive timestamps are treated as UTC.
    assert parse_when("2026-01-02 03:04:05", now) == datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
    assert parse_when("not a date", now) is None


def test_parse_hex_color():
    assert parse_hex_color("#ff0000") == 0xFF0000
    assert parse_hex_color("f00") == 0xFF0000
    assert parse_hex_color("0xff0000") == 0xFF0000
    assert parse_hex_color("red") is None


def test_parse_message_link():
    link = "https://discord.com/channels/123456789012345678/123456789012345678/123456789012345678"
    assert parse_message_link(link) == (123456789012345678, 123456789012345678, 123456789012345678)
    assert parse_message_link("123456789012345678") == (None, None, 123456789012345678)
    assert parse_message_link("not a link") is None


def test_level_round_trip():
    assert total_xp_for_level(0) == 0
    assert level_for_total_xp(0) == 0
    assert level_for_total_xp(-50) == 0
    assert level_for_total_xp(total_xp_for_level(1) - 1) == 0
    assert level_for_total_xp(total_xp_for_level(1)) == 1
    for level in (0, 1, 2, 5, 10, 50):
        assert level_for_total_xp(total_xp_for_level(level)) == level


def test_progress_to_next_level():
    earned, needed = progress_to_next_level(2, total_xp_for_level(2) + 10)
    assert earned == 10
    assert needed > 0
    earned, needed = progress_to_next_level(2, 0)
    assert earned == 0 and needed > 0


def test_render_template_keeps_braces():
    out = render_template(
        "{user} is now level {level} ({xp} xp) {guild.name}",
        user="alice",
        level=3,
        xp=500,
        guild_name="example",
    )
    assert out == "alice is now level 3 (500 xp) example"
    # Unknown tokens are left alone for the embed parser.
    assert "{title: hi}" in render_template("{title: hi}", user="bob", level=1, xp=0, guild_name="g")


if __name__ == "__main__":
    test_parse_duration_simple()
    test_parse_duration_compact()
    test_parse_duration_invalid()
    test_parse_when_duration_and_absolute()
    test_parse_hex_color()
    test_parse_message_link()
    test_level_round_trip()
    test_progress_to_next_level()
    test_render_template_keeps_braces()
    print("all tests passed")
