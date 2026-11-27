import json
from datetime import UTC, date, datetime, time

import pytest

from gobrrr import cli, db, ingest, market, scheduler, settings, sources
from tests.test_ingest import fake_client, quote


def ny(year: int, month: int, day: int, hour: int, minute: int = 0) -> datetime:
    return datetime.combine(date(year, month, day), time(hour, minute), market.NEW_YORK).astimezone(
        UTC
    )


TIMES = "08:00,15:40,18:30"
MONDAY = (2026, 11, 23)


class Jobs(list):
    """The names of the jobs that ran, plus a way to make one fail."""

    def __init__(self) -> None:
        super().__init__()
        self.outcomes: dict[str, Exception | None] = {}


@pytest.fixture
def jobs(var, monkeypatch):
    """Replace the real jobs with counters."""
    ran = Jobs()

    def make(name: str):
        def job() -> dict:
            ran.append(name)
            failure = ran.outcomes.get(name)
            if failure:
                raise failure
            return {"did": name}

        return job

    for name in list(scheduler.JOBS):
        monkeypatch.setitem(scheduler.JOBS, name, make(name))
    db.set_setting(db.connect(), "schedule.sources", False)
    return ran


# ----------------------------------------------------------------- market slots


@pytest.mark.parametrize(
    ("now", "done", "expected"),
    [
        (ny(*MONDAY, 7, 59), None, None),  # before the first slot
        (ny(*MONDAY, 8, 0), None, (8, 0)),
        (ny(*MONDAY, 12, 0), ny(*MONDAY, 8, 1), None),  # morning slot already served
        (ny(*MONDAY, 15, 45), ny(*MONDAY, 8, 1), (15, 40)),
        (ny(*MONDAY, 19, 0), ny(*MONDAY, 8, 1), (18, 30)),  # two missed: only the latest
        (ny(*MONDAY, 19, 0), ny(*MONDAY, 18, 31), None),
        (ny(2026, 11, 24, 8, 30), ny(*MONDAY, 18, 31), (8, 0)),  # next morning
        (ny(2026, 11, 28, 12, 0), None, None),  # Saturday
        (ny(2026, 11, 29, 12, 0), None, None),  # Sunday
    ],
)
def test_market_slot_due(now, done, expected):
    slot = scheduler.market_slot_due(now, TIMES, done)
    assert (slot and (slot.hour, slot.minute)) == expected


def test_slots_follow_new_york_time_across_daylight_saving():
    # 15:40 New York is 20:40 UTC in winter and 19:40 UTC in summer.
    winter = datetime(2026, 1, 12, 20, 39, tzinfo=UTC)
    summer = datetime(2026, 7, 13, 19, 41, tzinfo=UTC)
    morning = datetime(2026, 1, 12, 14, 0, tzinfo=UTC)
    assert scheduler.market_slot_due(winter, "15:40", morning) is None
    assert scheduler.market_slot_due(summer, "15:40", None) is not None


# ------------------------------------------------------------------------- tick


def test_tick_runs_the_market_job_once_per_slot(jobs):
    assert scheduler.tick(ny(*MONDAY, 7, 0)) == []
    (result,) = scheduler.tick(ny(*MONDAY, 8, 0))
    assert (result["job"], result["ok"], result["detail"]) == ("market", True, {"did": "market"})
    assert scheduler.tick(ny(*MONDAY, 8, 1)) == []
    assert scheduler.tick(ny(*MONDAY, 15, 39)) == []
    assert [r["job"] for r in scheduler.tick(ny(*MONDAY, 15, 40))] == ["market"]
    assert jobs == ["market", "market"]


def test_a_failed_market_refresh_is_retried_after_a_pause_not_every_tick(jobs):
    jobs.outcomes["market"] = RuntimeError("api down")
    (first,) = scheduler.tick(ny(*MONDAY, 8, 0))
    assert not first["ok"] and "api down" in first["detail"]
    assert scheduler.tick(ny(*MONDAY, 8, 5)) == []  # still inside the pause
    jobs.outcomes["market"] = None
    (retry,) = scheduler.tick(ny(*MONDAY, 8, 10))
    assert retry["ok"]
    assert scheduler.tick(ny(*MONDAY, 8, 21)) == []  # served now
    log = db.rows(db.connect(), "SELECT job, ok, detail FROM job_log ORDER BY id")
    assert [(r["job"], r["ok"]) for r in log] == [("market", 0), ("market", 1)]
    assert "api down" in log[0]["detail"]


def test_the_agent_is_off_until_enabled_and_then_runs_on_its_interval(jobs):
    weekend = ny(2026, 11, 28, 12, 0)
    assert scheduler.tick(weekend) == []
    state = db.connect()
    db.set_setting(state, "agent.enabled", True)
    db.set_setting(state, "agent.cycle_minutes", 60)
    assert [r["job"] for r in scheduler.tick(weekend)] == ["agent"]
    assert scheduler.tick(ny(2026, 11, 28, 12, 59)) == []
    assert [r["job"] for r in scheduler.tick(ny(2026, 11, 28, 13, 0))] == ["agent"]


def test_a_failing_agent_cycle_is_not_retried_every_tick(jobs):
    state = db.connect()
    db.set_setting(state, "agent.enabled", True)
    jobs.outcomes["agent"] = RuntimeError("usage limit")
    start = ny(2026, 11, 28, 12, 0)
    assert [r["ok"] for r in scheduler.tick(start)] == [False]
    assert scheduler.tick(ny(2026, 11, 28, 12, 1)) == []


def test_one_failing_job_does_not_stop_the_others(jobs):
    state = db.connect()
    db.set_setting(state, "agent.enabled", True)
    db.set_setting(state, "schedule.sources", True)
    sources.add_source(state, "cal", "Almanac", "almanac")
    jobs.outcomes["sources"] = ZeroDivisionError("boom")
    jobs.outcomes["market"] = RuntimeError("api down")
    results = scheduler.tick(ny(*MONDAY, 8, 0))
    assert [(r["job"], r["ok"]) for r in results] == [
        ("sources", False),
        ("market", False),
        ("agent", True),
    ]


def test_sources_run_only_when_one_is_due(jobs):
    state = db.connect()
    db.set_setting(state, "schedule.sources", True)
    weekend = ny(2026, 11, 28, 12, 0)
    assert scheduler.tick(weekend) == []  # no sources registered
    sources.add_source(state, "cal", "Almanac", "almanac", status="paused")
    assert scheduler.tick(weekend) == []
    sources.set_status(state, "cal", "active")
    assert [r["job"] for r in scheduler.tick(weekend)] == ["sources"]


def test_real_sources_job_fetches_and_reports(var, monkeypatch):
    monkeypatch.setitem(scheduler.JOBS, "market", lambda: {})
    state = db.connect()
    sources.add_source(state, "cal", "Almanac", "almanac", interval_minutes=60)
    first = [r for r in scheduler.tick() if r["job"] == "sources"]
    assert [r["detail"] for r in first] == [{"ran": 1, "new_events": 1, "failed": []}]
    assert [r for r in scheduler.tick() if r["job"] == "sources"] == []


# ----------------------------------------------------------------------- update


def test_update_fetches_builds_and_is_cheap_to_repeat(var):
    days = ["2024-01-02", "2024-01-03", "2024-01-04"]
    quotes = {}
    for day in days:
        quotes[("AMEX", day)] = [quote("SPY", day, 500, volume=80e6)]
        quotes[("NYSE", day)] = [quote("AAA", day, 50, volume=2e6)]
    client = fake_client(quotes)
    first = ingest.update(days=3, client=client, today=date(2024, 1, 4))
    assert (first["failed"], first["trading_days"], first["universe"]) == (0, 3, 2)
    calls = client.calls
    second = ingest.update(days=3, client=client, today=date(2024, 1, 4))
    assert second["fetched"] == 0
    # Only the reference lists are fetched again; the days and split histories are cached.
    assert client.calls - calls == len(ingest.ALL_EXCHANGES) + len(ingest.US_EXCHANGES)


def test_two_updates_cannot_run_at_once(var):
    with ingest.build_lock(), pytest.raises(RuntimeError, match="another market data update"):
        ingest.update(days=1, client=fake_client())
    # Released afterwards.
    with ingest.build_lock():
        pass


# ---------------------------------------------------------------------- settings


@pytest.mark.parametrize(
    ("key", "text", "value"),
    [
        ("agent.enabled", "TRUE", True),
        ("agent.cycle_minutes", "90", 90),
        ("agent.timeout_minutes", "0.5", 0.5),
        ("agent.model", "opus", "opus"),
        ("schedule.market_times", "09:00, 16:30", "09:00, 16:30"),
    ],
)
def test_settings_parse(key, text, value):
    assert settings.parse(key, text) == value


@pytest.mark.parametrize(
    ("key", "text"),
    [
        ("agent.enabled", "yes"),
        ("agent.cycle_minutes", "soon"),
        ("schedule.market_times", "25:00"),
        ("schedule.market_times", "noon"),
        ("nope", "1"),
    ],
)
def test_settings_reject_bad_values(key, text):
    with pytest.raises(ValueError):
        settings.parse(key, text)


def test_cli_run_once_and_config(jobs, capsys):
    assert cli.main(["config", "agent.enabled", "true"]) == 0
    assert cli.main(["config", "schedule.market_times", "nonsense"]) == 2
    capsys.readouterr()
    assert cli.main(["run", "--once"]) == 0
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert "agent" in [line["job"] for line in lines]
