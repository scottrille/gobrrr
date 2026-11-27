"""Read-only access to the built market data, and to recorded signals, through DuckDB.

Each caller gets its own in-memory DuckDB, so any number of processes can read at once
while a rebuild swaps the parquet files atomically.

The connection is sandboxed: it can read the built parquet files and nothing else on disk,
cannot write files, load extensions or change its own settings. Queries come from the
agent, which reads untrusted text, so a query is treated as untrusted too.

Views and tables:
    prices         exchange, symbol, date, open, high, low, close, volume (split adjusted),
                   raw_close, split_factor
    tradeable      prices for US listings only (what the book can trade)
    indices        prices for the INDEX exchange (breadth and index series; signals only)
    calendar       date, i          trading days, numbered from 1
    universe       exchange, symbol, name, type, close, dollar_volume, rank
    splits         exchange, symbol, effective, ratio, multiplier
    almanac        one row of calendar facts per trading day (see gobrrr/almanac.py)
    events         id, source, occurred_at (UTC), known_date, title, body, url, symbols, data
    event_symbols  event_id, source, known_date, symbol        (events unnested by symbol)

`known_date` is the date to hand to a study: entering at the next open after it never
trades on something that was not yet public. An event before the 09:30 New York open is
"known" the previous day, so the next open after it is that same morning.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import duckdb
import pyarrow as pa

from gobrrr import almanac, db
from gobrrr.config import INDEX_EXCHANGE, US_EXCHANGES, paths

NEW_YORK = ZoneInfo("America/New_York")
MARKET_OPEN = time(9, 30)


def known_date(occurred_at: datetime) -> str:
    """The date an event counts as known for trading purposes (see module docstring)."""
    local = occurred_at.astimezone(NEW_YORK)
    day = local.date()
    if local.time() < MARKET_OPEN:
        day -= timedelta(days=1)
    return day.isoformat()


def _load_events(con: duckdb.DuckDBPyConnection) -> None:
    events: list[dict[str, Any]] = []
    if paths().state.exists():
        state = db.connect()
        rows = state.execute(
            "SELECT e.id, s.slug, e.occurred_at, e.title, e.body, e.url, e.symbols, e.data "
            "FROM events e JOIN sources s ON s.id = e.source_id ORDER BY e.id"
        ).fetchall()
        state.close()
        for row in rows:
            moment = datetime.strptime(row["occurred_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
            events.append(
                {
                    "id": row["id"],
                    "source": row["slug"],
                    "occurred_at": moment.replace(tzinfo=None),
                    "known_date": datetime.strptime(known_date(moment), "%Y-%m-%d").date(),
                    "title": row["title"],
                    "body": row["body"],
                    "url": row["url"],
                    "symbols": json.loads(row["symbols"]),
                    "data": row["data"],
                }
            )
    schema = pa.schema(
        [
            ("id", pa.int64()),
            ("source", pa.string()),
            ("occurred_at", pa.timestamp("s")),
            ("known_date", pa.date32()),
            ("title", pa.string()),
            ("body", pa.string()),
            ("url", pa.string()),
            ("symbols", pa.list_(pa.string())),
            ("data", pa.string()),
        ]
    )
    loaded = pa.Table.from_pylist(events, schema=schema)  # noqa: F841 - read by DuckDB below
    con.execute("CREATE TABLE events AS SELECT * FROM loaded")
    con.execute(
        "CREATE VIEW event_symbols AS SELECT id AS event_id, source, known_date, "
        "unnest(symbols) AS symbol FROM events"
    )


def _load_almanac(con: duckdb.DuckDBPyConnection) -> None:
    days = [row[0] for row in con.execute("SELECT date FROM calendar ORDER BY date").fetchall()]
    facts = [{**almanac.facts(day), "date": day} for day in days]
    loaded = pa.Table.from_pylist(facts)  # noqa: F841 - read by DuckDB below
    con.execute("CREATE TABLE almanac AS SELECT * FROM loaded")


def connect(state: bool = True) -> duckdb.DuckDBPyConnection:
    """Open a sandboxed connection. `state=False` skips events and the almanac."""
    p = paths()
    files = {
        "prices": p.prices,
        "_calendar": p.calendar,
        "universe": p.universe,
        "splits": p.applied_splits,
    }
    missing = [str(path.name) for path in files.values() if not path.exists()]
    if missing:
        raise RuntimeError(
            f"market data not built (missing {', '.join(missing)}); run `make build`"
        )
    con = duckdb.connect()
    for name, path in files.items():
        con.execute(f"CREATE VIEW {name} AS SELECT * FROM read_parquet('{path}')")
    con.execute(
        "CREATE TABLE calendar AS SELECT date, row_number() OVER (ORDER BY date) AS i "
        "FROM _calendar ORDER BY date"
    )
    us = ", ".join(f"'{e}'" for e in US_EXCHANGES)
    con.execute(f"CREATE VIEW tradeable AS SELECT * FROM prices WHERE exchange IN ({us})")
    con.execute(f"CREATE VIEW indices AS SELECT * FROM prices WHERE exchange = '{INDEX_EXCHANGE}'")
    if state:
        _load_events(con)
        _load_almanac(con)

    # Sandbox. Order matters: the allow-list must be set before external access is cut off.
    allowed = ", ".join("'" + str(path).replace("'", "''") + "'" for path in files.values())
    con.execute(f"SET allowed_paths = [{allowed}]")
    con.execute("SET enable_external_access = false")
    con.execute("SET lock_configuration = true")
    return con


def query(
    sql: str, params: list[Any] | None = None, state: bool = True
) -> tuple[list[str], list[tuple[Any, ...]]]:
    """Run one query and return (column names, rows)."""
    con = connect(state=state)
    try:
        cursor = con.execute(sql, params or [])
        columns = [d[0] for d in cursor.description or []]
        return columns, cursor.fetchall()
    finally:
        con.close()
