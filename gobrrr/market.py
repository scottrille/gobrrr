"""Read-only access to the built market data.

Each caller gets its own in-memory DuckDB with views over the parquet files, so any number
of processes (the server, the agent's CLI calls, a rebuild) can read at once. A rebuild
swaps files atomically.

Views:
    prices    exchange, symbol, date, open, high, low, close, volume  (split adjusted),
              raw_close, split_factor
    calendar  date                                      (days the benchmark traded)
    universe  exchange, symbol, name, type, close, dollar_volume, rank   (tradeable set)
    splits    exchange, symbol, effective, ratio, multiplier   (splits the build applied)
"""

from __future__ import annotations

from typing import Any

import duckdb

from gobrrr.config import paths


def connect() -> duckdb.DuckDBPyConnection:
    p = paths()
    views = {
        "prices": p.prices,
        "calendar": p.calendar,
        "universe": p.universe,
        "splits": p.applied_splits,
    }
    missing = [name for name, path in views.items() if not path.exists()]
    if missing:
        raise RuntimeError(
            f"market data not built (missing {', '.join(missing)}); run `make build`"
        )
    con = duckdb.connect()
    for name, path in views.items():
        con.execute(f"CREATE VIEW {name} AS SELECT * FROM read_parquet('{path}')")
    return con


def query(sql: str, params: list[Any] | None = None) -> tuple[list[str], list[tuple[Any, ...]]]:
    """Run one query and return (column names, rows)."""
    con = connect()
    try:
        cursor = con.execute(sql, params or [])
        columns = [d[0] for d in cursor.description or []]
        return columns, cursor.fetchall()
    finally:
        con.close()
