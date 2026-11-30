"""Read-only access to the built market data, and to recorded signals, through DuckDB.

Each caller gets its own in-memory DuckDB, so any number of processes can read at once
while a rebuild swaps the parquet files atomically.

Queries come from the agent, which reads untrusted text, so a query is treated as untrusted
too. Two layers keep one from doing harm:

1. `single_select` accepts exactly one parsed SELECT statement. Untrusted SQL must go through
   it (as `query` and `study.trades_for` do), never straight to `con.execute`.
2. The connection is sandboxed: it can open the built parquet files and nothing else on
   disk, cannot load extensions and cannot change its own settings. DuckDB's allow-list
   grants writing as well as reading, so the build also makes those files read-only.

Views and tables:
    prices         exchange, symbol, date, open, high, low, close, volume (split adjusted),
                   raw_close, split_factor
    tradeable      prices for US listings only (what the book can trade)
    indices        prices for the INDEX exchange (breadth and index series; signals only)
    calendar       date, i          trading days, numbered from 1
    universe       exchange, symbol, name, type, close, dollar_volume, rank
    splits         exchange, symbol, effective, ratio, multiplier
    gaps           exchange, symbol, date, ratio, volume_ratio, split_ratio
                   overnight jumps that look like splits the source never listed; a trade
                   held across one is left out of studies and voided in the book
    almanac        one row of calendar facts per trading day (see gobrrr/almanac.py)
    events         id, source, occurred_at (UTC), known_date, title, body, url, symbols, data
    event_symbols  event_id, source, known_date, symbol        (events unnested by symbol)
    file<N>...     tables made from files the owner uploaded (see gobrrr/uploads.py)

`known_date` is the date to hand to a study: entering at the next open after it never
trades on something that was not yet public. An event before the 09:30 New York open is
"known" the previous day, so the next open after it is that same morning.
"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import duckdb
import pyarrow as pa

from gobrrr import almanac, db, uploads
from gobrrr.config import INDEX_EXCHANGE, US_EXCHANGES, paths

NEW_YORK = ZoneInfo("America/New_York")
MARKET_OPEN = time(9, 30)


class QueryError(ValueError):
    pass


def single_select(sql: str) -> str:
    """Return the text of the one SELECT statement in `sql`, or raise QueryError.

    This is what stops a query from carrying a second statement (a COPY, a CREATE OR REPLACE
    VIEW over the price tables) behind the SELECT it claims to be.
    """
    try:
        statements = duckdb.extract_statements(sql)
    except duckdb.Error as exc:
        raise QueryError(f"could not parse query: {exc}") from None
    if len(statements) != 1 or statements[0].type != duckdb.StatementType.SELECT:
        raise QueryError("exactly one SELECT statement is allowed")
    return statements[0].query.strip().rstrip(";").strip()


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


def final_through() -> date | None:
    """The latest trading day whose bars are complete, or None if the build did not say.

    A day fetched while the session was open has a real open but a provisional close.
    """
    info = paths().build_info
    if not info.exists():
        return None
    value = json.loads(info.read_text()).get("final_through")
    return date.fromisoformat(value) if value else None


def connect(state: bool = True) -> duckdb.DuckDBPyConnection:
    """Open a sandboxed connection. `state=False` skips events and the almanac."""
    p = paths()
    files = {
        "prices": p.prices,
        "_calendar": p.calendar,
        "universe": p.universe,
        "splits": p.applied_splits,
        "gaps": p.gaps,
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
        # Tables made from the owner's uploads. Names and paths come from our own code.
        for table in uploads.tables():
            path = uploads.table_path(table["name"])
            quoted = str(path).replace("'", "''")
            con.execute(f"CREATE VIEW {table['name']} AS SELECT * FROM read_parquet('{quoted}')")
            files[table["name"]] = path

    # Sandbox. Order matters: the allow-list must be set before external access is cut off.
    allowed = ", ".join("'" + str(path).replace("'", "''") + "'" for path in files.values())
    con.execute(f"SET allowed_paths = [{allowed}]")
    # DuckDB always allows its temp directory. Keep that inside var/, not the working directory.
    con.execute(
        f"SET temp_directory = '{str(p.var / 'tmp' / 'duckdb').replace(chr(39), chr(39) * 2)}'"
    )
    con.execute("SET enable_external_access = false")
    con.execute("SET lock_configuration = true")
    return con


def query(
    sql: str, params: list[Any] | None = None, state: bool = True
) -> tuple[list[str], list[tuple[Any, ...]]]:
    """Run one SELECT and return (column names, rows). Raises QueryError for anything else."""
    statement = single_select(sql)
    con = connect(state=state)
    try:
        cursor = con.execute(statement, params or [])
        columns = [d[0] for d in cursor.description or []]
        return columns, cursor.fetchall()
    finally:
        con.close()
