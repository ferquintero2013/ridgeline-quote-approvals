"""Time handling.

The approval policy fixes "now" for the sample run (Mon 2026-10-12 09:30 Central), so
"now" is injected everywhere instead of read from the system clock.

"Today" (contract validity, out-of-office dates) is the calendar date of `now` in its
own UTC offset. Timestamps are passed with the Central offset (-05:00), so that is
Ridgeline's business date. Production would use ZoneInfo("America/Chicago"); this
Windows Python has no tz database and we avoid adding the tzdata package just for that.
"""
from __future__ import annotations

from datetime import date, datetime


def parse_timestamp(value: str) -> datetime:
    """Parse an ISO 8601 timestamp; it must carry a UTC offset."""
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        raise ValueError(f"timestamp without UTC offset: {value!r}")
    return dt


def current_time(processing_now: str | None) -> datetime:
    """The fixed processing time if configured, otherwise the real local time."""
    if processing_now:
        return parse_timestamp(processing_now)
    return datetime.now().astimezone()


def business_date(now: datetime) -> date:
    return now.date()


def hours_between(earlier: datetime, later: datetime) -> float:
    return (later - earlier).total_seconds() / 3600
