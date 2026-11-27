"""Settings the owner can change, with their defaults. Stored in the state database.

The agent has no tool that writes these.
"""

from __future__ import annotations

import math
import sqlite3
from typing import Any

from gobrrr import db

DEFAULTS: dict[str, Any] = {
    # Empty means the claude CLI's own default model.
    "agent.model": "",
    "agent.timeout_minutes": 30,
    "agent.claude_bin": "claude",
    # Off until the owner turns it on: each cycle spends Claude usage.
    "agent.enabled": False,
    "agent.cycle_minutes": 120,
    # Fetch signal sources as they come due.
    "schedule.sources": True,
    # New York times on weekdays at which prices are refreshed and the book settled. The
    # afternoon slot lets close-entry triggers act before the close; the evening slot picks
    # up the day's final bars; the morning slot catches late corrections.
    "schedule.market_times": "08:00,15:40,18:30",
    # How many days back each refresh re-checks.
    "schedule.market_days": 7,
}


def get(state: sqlite3.Connection, key: str) -> Any:
    return db.get_setting(state, key, DEFAULTS[key])


def parse(key: str, text: str) -> Any:
    """Convert a string from the command line or the UI to the setting's type."""
    if key not in DEFAULTS:
        raise ValueError(f"unknown setting; known: {', '.join(DEFAULTS)}")
    default = DEFAULTS[key]
    if isinstance(default, bool):
        if text.lower() not in ("true", "false"):
            raise ValueError("expected true or false")
        return text.lower() == "true"
    if isinstance(default, int):
        value = float(text)
        if not math.isfinite(value) or value <= 0:
            raise ValueError("expected a number above zero")
        return int(value) if value.is_integer() else value
    if key == "schedule.market_times":
        parse_times(text)
    return text


def parse_times(text: str) -> list[tuple[int, int]]:
    """'08:00,15:40' -> [(8, 0), (15, 40)]. Raises ValueError on anything else."""
    times = []
    for part in filter(None, (p.strip() for p in text.split(","))):
        hour, _, minute = part.partition(":")
        if not (hour.isdigit() and minute.isdigit() and int(hour) < 24 and int(minute) < 60):
            raise ValueError(f"not a time of day: {part!r} (use HH:MM)")
        times.append((int(hour), int(minute)))
    return sorted(times)
