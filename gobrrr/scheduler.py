"""The scheduler: what makes the system run unattended.

Three jobs, each independent and each allowed to fail without stopping the others:

    sources  fetch signal sources as they come due
    market   at set New York times on weekdays: refresh prices, place trigger bets, settle
    agent    run a research cycle every so often, if the owner has turned it on

`tick` does one pass and is safe to call at any time. `run_forever` calls it on a loop.
Everything it does is recorded in job_log.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from gobrrr import agent, book, db, ingest, market, settings, sources

TICK_SECONDS = 30
# After a failed market refresh, wait this long before trying the same slot again.
RETRY_MINUTES = 10


def _stamp(state, key: str) -> datetime | None:
    value = db.get_setting(state, key)
    return datetime.fromisoformat(value) if value else None


def market_slot_due(now: datetime, times: str, done: datetime | None) -> datetime | None:
    """The latest scheduled time today (New York) that has passed and not been served.

    Weekends have no slots. If several slots were missed, only the latest is returned: one
    refresh covers them all.
    """
    local = now.astimezone(market.NEW_YORK)
    if local.weekday() >= 5:
        return None
    passed = [
        local.replace(hour=hour, minute=minute, second=0, microsecond=0)
        for hour, minute in settings.parse_times(times)
    ]
    passed = [slot for slot in passed if slot <= local]
    if not passed:
        return None
    latest = max(passed)
    return latest if done is None or done < latest else None


def run_sources() -> dict[str, Any]:
    state = db.connect()
    results = sources.run_due(state)
    return {
        "ran": len(results),
        "new_events": sum(r.new for r in results),
        "failed": [r.slug for r in results if not r.ok],
    }


def run_market() -> dict[str, Any]:
    state = db.connect()
    summary = ingest.update(int(settings.get(state, "schedule.market_days")))
    duck = market.connect()
    try:
        summary["triggers"] = book.run_triggers(state, duck)
        summary["settled"] = book.settle(state, duck)
    finally:
        duck.close()
    if summary["failed"]:
        raise RuntimeError(f"{summary['failed']} fetches failed: {summary['first_error']}")
    return summary


def run_agent() -> dict[str, Any]:
    run = agent.cycle()
    if run["status"] != "ok":
        raise RuntimeError(f"run #{run['id']} {run['status']}: {run['error']}")
    return {"run": run["id"], "tool_calls": run["tool_calls"], "turns": run["turns"]}


JOBS: dict[str, Callable[[], dict[str, Any]]] = {
    "sources": run_sources,
    "market": run_market,
    "agent": run_agent,
}


def _attempt(state, name: str) -> dict[str, Any]:
    """Run one job, record the outcome, never raise."""
    started = time.monotonic()
    try:
        detail: Any = JOBS[name]()
        ok = True
    except Exception as exc:  # noqa: BLE001 - one failing job must not stop the others
        detail, ok = f"{type(exc).__name__}: {exc}"[:1000], False
    seconds = round(time.monotonic() - started, 2)
    text = detail if isinstance(detail, str) else json.dumps(detail, default=str)
    state.execute(
        "INSERT INTO job_log (at, job, ok, seconds, detail) VALUES (?, ?, ?, ?, ?)",
        (db.now(), name, int(ok), seconds, text),
    )
    return {"job": name, "ok": ok, "seconds": seconds, "detail": detail}


def tick(now: datetime | None = None) -> list[dict[str, Any]]:
    """One pass: run whichever jobs are due. Returns what ran."""
    now = now or datetime.now(UTC)
    state = db.connect()
    ran = []

    if settings.get(state, "schedule.sources") and sources.due_sources(state, now):
        ran.append(_attempt(state, "sources"))

    slot = market_slot_due(
        now, str(settings.get(state, "schedule.market_times")), _stamp(state, "job.market.done")
    )
    last_try = _stamp(state, "job.market.tried")
    if slot and (last_try is None or now - last_try >= timedelta(minutes=RETRY_MINUTES)):
        db.set_setting(state, "job.market.tried", now.isoformat())
        result = _attempt(state, "market")
        if result["ok"]:
            db.set_setting(state, "job.market.done", now.isoformat())
        ran.append(result)

    if settings.get(state, "agent.enabled"):
        last = _stamp(state, "job.agent.started")
        every = timedelta(minutes=float(settings.get(state, "agent.cycle_minutes")))
        if last is None or now - last >= every:
            # Stamped before running, so a failing cycle is not retried on every tick.
            db.set_setting(state, "job.agent.started", now.isoformat())
            ran.append(_attempt(state, "agent"))
    return ran


def run_forever(sleep: Callable[[float], None] = time.sleep) -> None:
    print(f"scheduler running; checking every {TICK_SECONDS}s (ctrl-c to stop)", flush=True)
    try:
        while True:
            for result in tick():
                mark = "ok" if result["ok"] else "FAILED"
                print(
                    f"{db.now()} {result['job']} {mark} in {result['seconds']}s: "
                    f"{json.dumps(result['detail'], default=str)[:300]}",
                    flush=True,
                )
            sleep(TICK_SECONDS)
    except KeyboardInterrupt:
        print("scheduler stopped")
