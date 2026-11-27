"""Calendar facts about a date, for hypotheses of the "it is a full moon" kind.

Pure functions of the date, so the same values can be produced for any day in history and
never depend on when they were computed.
"""

from __future__ import annotations

import math
from datetime import UTC, date, datetime, timedelta

SYNODIC_MONTH = 29.530588853
# A new moon: 2000-01-06 18:14 UTC.
NEW_MOON_EPOCH = datetime(2000, 1, 6, 18, 14, tzinfo=UTC)
MOON_PHASES = (
    "new",
    "waxing crescent",
    "first quarter",
    "waxing gibbous",
    "full",
    "waning gibbous",
    "last quarter",
    "waning crescent",
)


def moon_age(day: date) -> float:
    """Days since the last new moon, at noon UTC. Good to about half a day."""
    noon = datetime(day.year, day.month, day.day, 12, tzinfo=UTC)
    return (noon - NEW_MOON_EPOCH).total_seconds() / 86400 % SYNODIC_MONTH


def third_friday(year: int, month: int) -> date:
    first = date(year, month, 1)
    return first + timedelta(days=(4 - first.weekday()) % 7 + 14)


def is_early_close(day: date) -> bool:
    """True on days US exchanges close at 13:00 New York instead of 16:00.

    The day after Thanksgiving, Christmas Eve, and July 3rd. Deliberately generous: July 3rd
    is not always a half day. Calling a full day short only makes the book wait a session
    longer for a fill; calling a short day full would let it fill at a price already set.
    """
    if day.weekday() >= 5:
        return False
    if (day.month, day.day) in ((12, 24), (7, 3)):
        return True
    if day.month == 11 and day.weekday() == 4:
        first = date(day.year, 11, 1)
        thanksgiving = first + timedelta(days=(3 - first.weekday()) % 7 + 21)
        return day == thanksgiving + timedelta(days=1)
    return False


def facts(day: date) -> dict[str, object]:
    age = moon_age(day)
    fraction = age / SYNODIC_MONTH
    next_month = date(day.year + day.month // 12, day.month % 12 + 1, 1)
    opex = third_friday(day.year, day.month)
    return {
        "date": day.isoformat(),
        "weekday": day.strftime("%A"),
        "day_of_month": day.day,
        "days_to_month_end": (next_month - day).days - 1,
        "month": day.month,
        "quarter": (day.month - 1) // 3 + 1,
        "day_of_year": day.timetuple().tm_yday,
        "is_friday_13th": day.day == 13 and day.weekday() == 4,
        # Monthly options expire on the third Friday.
        "is_opex_day": day == opex,
        "is_opex_week": opex - timedelta(days=4) <= day <= opex,
        "is_triple_witching": day == opex and day.month % 3 == 0,
        "is_early_close": is_early_close(day),
        "moon_age_days": round(age, 2),
        "moon_illumination": round((1 - math.cos(2 * math.pi * fraction)) / 2, 3),
        "moon_phase": MOON_PHASES[int(fraction * 8 + 0.5) % 8],
        "days_to_full_moon": round((SYNODIC_MONTH / 2 - age) % SYNODIC_MONTH, 2),
    }
