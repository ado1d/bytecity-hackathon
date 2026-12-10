"""Dhaka-time helpers.

Every window in the rule language is measured on the Dhaka clock, and the
night itself starts and ends in Dhaka time. We therefore work exclusively in
UTC+06:00 and never depend on the host's local timezone.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

#: Bangladesh Standard Time. Fixed offset, no DST.
DHAKA = timezone(timedelta(hours=6), name="Asia/Dhaka")

MINUTE = timedelta(minutes=1)
DAY = timedelta(days=1)


def parse_ts(value: Any) -> datetime | None:
    """Parse an event timestamp into an aware datetime.

    Timestamps arrive as ISO-8601 with an explicit offset (e.g.
    ``2026-12-10T22:30:00+06:00``). A timestamp without an offset is read as
    Dhaka time, which is the only sane reading for this problem.
    """
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=DHAKA)
    if not isinstance(value, str) or not value:
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=DHAKA)
    return parsed


def to_dhaka(moment: datetime) -> datetime:
    """Express an aware datetime on the Dhaka clock."""
    return moment.astimezone(DHAKA)


def dhaka_hour(moment: datetime) -> int:
    """The hour a Dhaka clock showed, 0-23."""
    return to_dhaka(moment).hour


def dhaka_date(moment: datetime) -> Any:
    """The calendar date on the Dhaka clock."""
    return to_dhaka(moment).date()


def whole_minutes_between(earlier: datetime, later: datetime) -> int:
    """Whole minutes from ``earlier`` to ``later``, rounded down.

    Rule Language §1.6: "Whole minutes, rounded down". A difference of 90
    seconds is 1 minute, not 2.
    """
    seconds = (later - earlier).total_seconds()
    return int(seconds // 60)


def in_window(moment: datetime, start: datetime, end: datetime) -> bool:
    """Whether ``moment`` falls inside ``[start, end]`` -- both ends included.

    Rule Language §1.6 item 4: a window's bounds are both included.
    """
    return start <= moment <= end


def days_between_dates(earlier_day: Any, later_day: Any) -> int:
    """Whole days from one Dhaka calendar date to another."""
    return (later_day - earlier_day).days
