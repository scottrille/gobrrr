import json
import stat
import sys
from datetime import date, timedelta

import duckdb
import pytest

from gobrrr import db, sources
from gobrrr.config import paths


@pytest.fixture(autouse=True)
def no_real_secrets(tmp_path, monkeypatch):
    """No test may read the real secrets file, or a key left in the environment."""
    monkeypatch.setenv("GOBRRR_SECRETS_FILE", str(tmp_path / "no-such-secrets-file"))
    for name in ("EODDATA_API_KEY", "FRED_API_KEY", "SEC_EDGAR_CONTACT"):
        monkeypatch.delenv(name, raising=False)


class CountingLimiter:
    """Stands in for a rate limiter: counts the waits and never sleeps."""

    def __init__(self) -> None:
        self.waits = 0

    def wait(self) -> None:
        self.waits += 1


@pytest.fixture(autouse=True)
def fred_limiter(monkeypatch):
    """No test sleeps for FRED's rate limit."""
    limiter = CountingLimiter()
    monkeypatch.setattr(sources, "FRED_LIMITER", limiter)
    return limiter


@pytest.fixture
def var(tmp_path, monkeypatch):
    """Point every path at a temporary directory."""
    monkeypatch.setenv("GOBRRR_VAR", str(tmp_path / "var"))
    monkeypatch.setenv("GOBRRR_SEED", str(tmp_path / "seed"))
    return paths()


def trading_days(count: int, start: date = date(2024, 1, 1)) -> list[date]:
    days, day = [], start
    while len(days) < count:
        if day.weekday() < 5:
            days.append(day)
        day += timedelta(days=1)
    return days


@pytest.fixture
def market_data(var):
    """Twenty trading days of hand-checkable prices, written straight to the built files.

    Session i (1-based): AAA opens at 10 + i and closes at 10.5 + i. BBB is flat at 50.
    SPY is flat at 100 unless a test rewrites it with `write_prices`.
    """
    days = trading_days(20)
    rows = []
    for i, day in enumerate(days, start=1):
        rows.append(("NYSE", "AAA", day, 10.0 + i, 10.5 + i))
        rows.append(("NASDAQ", "BBB", day, 50.0, 50.0))
        rows.append(("AMEX", "SPY", day, 100.0, 100.0))
        rows.append(("INDEX", "DJI", day, 40000.0 + i, 40000.0 + i))
    write_prices(var, rows)
    return days


def write_prices(var, rows, gaps=()) -> None:
    """rows: (exchange, symbol, date, open, close). gaps: (symbol, date) suspected splits."""
    var.var.mkdir(parents=True, exist_ok=True)
    con = duckdb.connect()
    con.execute(
        "CREATE TABLE p (exchange VARCHAR, symbol VARCHAR, date DATE, open DOUBLE, close DOUBLE)"
    )
    con.executemany("INSERT INTO p VALUES (?, ?, ?, ?, ?)", rows)
    con.execute(
        f"COPY (SELECT exchange, symbol, date, open, greatest(open, close) AS high, "
        f"least(open, close) AS low, close, 1e6 AS volume, close AS raw_close, "
        f"1.0 AS split_factor FROM p ORDER BY exchange, symbol, date) "
        f"TO '{var.prices}' (FORMAT parquet)"
    )
    con.execute(
        f"COPY (SELECT DISTINCT date FROM p WHERE symbol = 'SPY' ORDER BY date) "
        f"TO '{var.calendar}' (FORMAT parquet)"
    )
    con.execute(
        f"COPY (SELECT exchange, symbol, symbol AS name, 'Equity' AS type, 1.0 AS close, "
        f"1e8 AS dollar_volume, row_number() OVER () AS rank FROM "
        f"(SELECT DISTINCT exchange, symbol FROM p WHERE exchange <> 'INDEX')) "
        f"TO '{var.universe}' (FORMAT parquet)"
    )
    con.execute(
        f"COPY (SELECT ''::VARCHAR AS exchange, ''::VARCHAR AS symbol, NULL::DATE AS effective, "
        f"''::VARCHAR AS ratio, 1.0 AS multiplier WHERE false) "
        f"TO '{var.applied_splits}' (FORMAT parquet)"
    )
    con.execute(
        "CREATE TABLE g (exchange VARCHAR, symbol VARCHAR, date DATE, ratio DOUBLE, "
        "volume_ratio DOUBLE, split_ratio DOUBLE)"
    )
    if gaps:
        con.executemany("INSERT INTO g VALUES ('NYSE', ?, ?, 0.5, 2.0, 0.5)", list(gaps))
    con.execute(f"COPY g TO '{var.gaps}' (FORMAT parquet)")
    con.close()


FAKE_CLAUDE = r'''#!{python}
"""Stands in for the claude CLI: records how it was called and replays a canned stream."""
import json, os, sys, time
record = os.environ["FAKE_RECORD"]
json.dump({{"argv": sys.argv[1:], "stdin": sys.stdin.read(),
           "env": {{k: v for k, v in os.environ.items() if "KEY" in k}}}}, open(record, "w"))
mode = os.environ.get("FAKE_MODE", "ok")
def emit(obj): print(json.dumps(obj), flush=True)
emit({{"type": "system", "subtype": "init", "session_id": "sess-1"}})
if mode == "hang":
    time.sleep(60)
if mode == "crash":
    sys.stderr.write("boom: not logged in\n"); sys.exit(3)
print("this line is not json", flush=True)
emit({{"type": "assistant", "message": {{"content": [
    {{"type": "tool_use", "name": "mcp__gobrrr__status", "input": {{}}}},
    {{"type": "text", "text": "thinking"}},
    {{"type": "tool_use", "name": "WebSearch", "input": {{}}}}]}}}})
if mode == "refused":
    emit({{"type": "result", "is_error": True, "result": "usage limit reached", "num_turns": 1}})
    sys.exit(1)
emit({{"type": "result", "is_error": False, "result": "All done.", "num_turns": 3,
      "total_cost_usd": 0.42}})
'''


@pytest.fixture
def fake_claude(var, tmp_path, monkeypatch):
    """Point the runner at a stand-in for the claude CLI. Returns a reader for its record."""
    script = tmp_path / "fake-claude"
    script.write_text(FAKE_CLAUDE.format(python=sys.executable))
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    record = tmp_path / "record.json"
    monkeypatch.setenv("FAKE_RECORD", str(record))
    monkeypatch.delenv("FAKE_MODE", raising=False)
    db.set_setting(db.connect(), "agent.claude_bin", str(script))
    return lambda: json.loads(record.read_text())
