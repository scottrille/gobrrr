"""Download daily quotes from EODData and build the adjusted price history.

Three stages, each resumable and each reading only what the previous one wrote:

1. fetch    API -> var/raw/{exchange}/{date}.json.gz   (one call per exchange per day)
2. compile  raw (+ seed CSVs for INDEX) -> var/quotes/{exchange}/{year}.parquet
3. build    quotes + splits -> var/prices.parquet, calendar.parquet, universe.parquet

Two things about the source data shape the build, both observed against the live API:

- Split adjustment is inconsistent. TSLA's 2020 split is already applied to history but
  its 2022 split is not. So a split is applied only when the price series actually shows
  the jump (see split_is_unadjusted).
- Weekday holidays come back with stale rows. The trading calendar is therefore the set
  of days on which the benchmark traded, and rows outside it are dropped.
"""

from __future__ import annotations

import fcntl
import gzip
import json
import math
import os
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import duckdb

from gobrrr.config import ALL_EXCHANGES, BENCHMARK, INDEX_EXCHANGE, US_EXCHANGES, Paths, paths
from gobrrr.eod import EodClient, EodError

# The subscription serves 10 years of daily history; a little less avoids edge rejections.
HISTORY_DAYS = 3640
# Universe filter, on a 20 trading day average. About 2,500 symbols, ETFs included.
MIN_DOLLAR_VOLUME = 25_000_000.0
MIN_PRICE = 5.0
ADV_WINDOW = 20
# Split histories are fetched for a wider set than the universe, so a symbol that drifts
# into the universe later already has adjusted history.
SPLIT_COVERAGE_DOLLAR_VOLUME = 5_000_000.0
SPLIT_REFRESH_DAYS = 30
# Excludes odd listings such as "!otc/GWHT".
_TRADEABLE_SYMBOL = "[A-Z][A-Z0-9.\\-]*"


def weekdays(start: date, end: date) -> list[date]:
    days = []
    day = start
    while day <= end:
        if day.weekday() < 5:
            days.append(day)
        day += timedelta(days=1)
    return days


def default_start(today: date | None = None) -> date:
    return (today or date.today()) - timedelta(days=HISTORY_DAYS)


# --------------------------------------------------------------------------- fetch


def _raw_file(p: Paths, exchange: str, day: date) -> Path:
    return p.raw / exchange / f"{day.isoformat()}.json.gz"


def _empty_marker(p: Paths, exchange: str, day: date) -> Path:
    return p.raw / exchange / f"{day.isoformat()}.empty"


def _is_final(path: Path, day: date) -> bool:
    """True if the file was written after the trading day was over everywhere in the US.

    A response fetched during the session holds partial bars, so it is fetched again later.
    """
    cutoff = datetime(day.year, day.month, day.day, tzinfo=UTC) + timedelta(days=1, hours=2)
    return path.stat().st_mtime >= cutoff.timestamp()


def needs_fetch(p: Paths, exchange: str, day: date) -> bool:
    for path in (_raw_file(p, exchange, day), _empty_marker(p, exchange, day)):
        if path.exists():
            return not _is_final(path, day)
    return True


def _write_atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


def fetch_day(client: EodClient, p: Paths, exchange: str, day: date) -> int:
    """Fetch one exchange-day and store it. Returns the number of quotes."""
    rows = client.quotes_for_day(exchange, day.isoformat())
    raw, empty = _raw_file(p, exchange, day), _empty_marker(p, exchange, day)
    if rows:
        _write_atomic(raw, gzip.compress(json.dumps(rows).encode()))
        empty.unlink(missing_ok=True)
    else:
        _write_atomic(empty, b"")
        raw.unlink(missing_ok=True)
    return len(rows)


@dataclass
class FetchReport:
    fetched: int = 0
    skipped: int = 0
    failed: int = 0
    first_error: str = ""


def fetch_range(
    client: EodClient,
    exchanges: Iterable[str],
    start: date,
    end: date,
    workers: int = 6,
    progress: Callable[[FetchReport, int], None] | None = None,
) -> FetchReport:
    """Fetch every missing exchange-day in a range. A failed day is counted, not fatal."""
    p = paths()
    report = FetchReport()
    todo = []
    for exchange in exchanges:
        for day in weekdays(start, end):
            if needs_fetch(p, exchange, day):
                todo.append((exchange, day))
            else:
                report.skipped += 1
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(fetch_day, client, p, ex, day) for ex, day in todo]
        for future in as_completed(futures):
            try:
                future.result()
                report.fetched += 1
            except EodError as exc:
                report.failed += 1
                report.first_error = report.first_error or str(exc)
            if progress:
                progress(report, len(todo))
    return report


def fetch_reference(client: EodClient) -> None:
    """Symbol lists for every exchange, and the last few months of splits for US ones."""
    p = paths()
    for exchange in ALL_EXCHANGES:
        symbols = client.symbols(exchange)
        _write_atomic(p.ref / f"symbols_{exchange}.json", json.dumps(symbols).encode())
    for exchange in US_EXCHANGES:
        splits = client.recent_splits(exchange)
        _write_atomic(p.ref / f"splits_{exchange}.json", json.dumps(splits).encode())


def split_coverage_symbols() -> list[tuple[str, str]]:
    """Liquid US symbols, from compiled (unadjusted) quotes: the set that gets split history."""
    p = paths()
    if not list(p.quotes.glob("*/*.parquet")):
        return []
    us = ", ".join(f"'{e}'" for e in US_EXCHANGES)
    con = duckdb.connect()
    rows = con.execute(
        f"""
        WITH q AS (SELECT * FROM read_parquet('{_quotes_glob(p)}') WHERE exchange IN ({us})),
        recent AS (SELECT DISTINCT date FROM q ORDER BY date DESC LIMIT {ADV_WINDOW})
        SELECT exchange, symbol FROM q JOIN recent USING (date)
        WHERE regexp_full_match(symbol, '{_TRADEABLE_SYMBOL}')
        GROUP BY exchange, symbol
        HAVING avg(close * volume) >= {SPLIT_COVERAGE_DOLLAR_VOLUME}
        ORDER BY exchange, symbol
        """
    ).fetchall()
    con.close()
    return [(r[0], r[1]) for r in rows]


def _symbol_splits_file(p: Paths, exchange: str, symbol: str) -> Path:
    return p.ref / "splits" / exchange / f"{symbol}.json"


def fetch_symbol_splits(
    client: EodClient,
    symbols: Iterable[tuple[str, str]],
    workers: int = 6,
    now: float | None = None,
) -> FetchReport:
    """Fetch full split history per symbol, skipping any fetched within SPLIT_REFRESH_DAYS."""
    p = paths()
    report = FetchReport()
    fresh_after = (now or datetime.now(UTC).timestamp()) - SPLIT_REFRESH_DAYS * 86400
    todo = []
    for exchange, symbol in symbols:
        path = _symbol_splits_file(p, exchange, symbol)
        if path.exists() and path.stat().st_mtime >= fresh_after:
            report.skipped += 1
        else:
            todo.append((exchange, symbol, path))

    def fetch(exchange: str, symbol: str, path: Path) -> None:
        _write_atomic(path, json.dumps(client.symbol_splits(exchange, symbol)).encode())

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(fetch, *item) for item in todo]
        for future in as_completed(futures):
            try:
                future.result()
                report.fetched += 1
            except EodError as exc:
                report.failed += 1
                report.first_error = report.first_error or str(exc)
    return report


def split_multiplier(ratio: str | None, fallback: float | None) -> float | None:
    """Price multiplier for history before a split, from a ratio like '4-1' (gives 0.25).

    The ratio is exact where the API's own multiplier is rounded (7-1 comes as 0.1429).
    """
    try:
        new, old = (float(part) for part in (ratio or "").split("-"))
        if new > 0 and old > 0:
            return old / new
    except ValueError:
        pass
    return fallback if fallback and fallback > 0 else None


def load_splits(p: Paths) -> list[tuple[str, str, str, str, float]]:
    """Every known split as (exchange, symbol, date, ratio, multiplier), deduplicated."""
    seen: dict[tuple[str, str, str], tuple[str, str, str, str, float]] = {}
    files = [*sorted(p.ref.glob("splits_*.json")), *sorted(p.ref.glob("splits/*/*.json"))]
    for path in files:
        for row in json.loads(path.read_text() or "[]"):
            multiplier = split_multiplier(row.get("ratio"), row.get("multiplier"))
            day = str(row.get("dateStamp") or "")[:10]
            exchange, symbol = row.get("exchangeCode"), row.get("symbolCode")
            if multiplier and day and exchange and symbol:
                seen[(exchange, symbol, day)] = (
                    exchange,
                    symbol,
                    day,
                    str(row.get("ratio") or ""),
                    multiplier,
                )
    return list(seen.values())


# ------------------------------------------------------------------------- compile

_QUOTE_COLUMNS = (
    "{symbolCode: 'VARCHAR', dateStamp: 'VARCHAR', open: 'DOUBLE', high: 'DOUBLE', "
    "low: 'DOUBLE', close: 'DOUBLE', volume: 'DOUBLE'}"
)


def _sql_list(items: Iterable[Path]) -> str:
    return "[" + ", ".join("'" + str(i).replace("'", "''") + "'" for i in items) + "]"


def _year_sources(p: Paths, exchange: str, year: int) -> tuple[list[Path], list[Path]]:
    raw = sorted((p.raw / exchange).glob(f"{year}-*.json.gz"))
    seed: list[Path] = []
    if exchange == INDEX_EXCHANGE:
        seed = sorted((p.seed / str(year)).glob(f"{INDEX_EXCHANGE}_{year}*.txt"))
    return raw, seed


def compile_year(exchange: str, year: int, force: bool = False) -> bool:
    """Compile one exchange-year of unadjusted quotes to parquet. Returns True if written.

    Where the seed CSVs and the API both cover a day, the API row wins.
    """
    p = paths()
    raw, seed = _year_sources(p, exchange, year)
    if not raw and not seed:
        return False
    out = p.quotes / exchange / f"{year}.parquet"
    if not force and out.exists():
        newest = max(f.stat().st_mtime for f in (*raw, *seed))
        if newest <= out.stat().st_mtime:
            return False

    selects = []
    if raw:
        selects.append(
            "SELECT symbolCode AS symbol, CAST(CAST(dateStamp AS TIMESTAMP) AS DATE) AS date, "
            "open, high, low, close, volume, 0 AS source_rank "
            f"FROM read_json({_sql_list(raw)}, format='array', columns={_QUOTE_COLUMNS})"
        )
    if seed:
        selects.append(
            "SELECT ticker AS symbol, CAST(strptime(d, '%Y%m%d') AS DATE) AS date, "
            "open, high, low, close, volume, 1 AS source_rank "
            f"FROM read_csv({_sql_list(seed)}, header=true, "
            "names=['ticker', 'per', 'd', 'open', 'high', 'low', 'close', 'volume'], "
            "types={'ticker': 'VARCHAR', 'per': 'VARCHAR', 'd': 'VARCHAR', 'open': 'DOUBLE', "
            "'high': 'DOUBLE', 'low': 'DOUBLE', 'close': 'DOUBLE', 'volume': 'DOUBLE'})"
        )
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_name(out.name + ".tmp")
    con = duckdb.connect()
    con.execute(
        f"""
        COPY (
            SELECT '{exchange}' AS exchange, symbol, date, open, high, low, close, volume
            FROM ({" UNION ALL ".join(selects)})
            WHERE symbol IS NOT NULL AND date IS NOT NULL AND close IS NOT NULL
              AND year(date) = {year}
            QUALIFY row_number() OVER (PARTITION BY symbol, date ORDER BY source_rank) = 1
            ORDER BY symbol, date
        ) TO '{tmp}' (FORMAT parquet)
        """
    )
    con.close()
    os.replace(tmp, out)
    return True


def compile_all(force: bool = False) -> int:
    p = paths()
    written = 0
    for exchange in ALL_EXCHANGES:
        years = {int(f.name[:4]) for f in (p.raw / exchange).glob("*.json.gz")}
        if exchange == INDEX_EXCHANGE and p.seed.exists():
            years |= {int(d.name) for d in p.seed.iterdir() if d.is_dir() and d.name.isdigit()}
        for year in sorted(years):
            written += compile_year(exchange, year, force)
    return written


# -------------------------------------------------------------------------- update


@contextmanager
def build_lock() -> Iterator[None]:
    """Hold while writing quotes or built files, so two updates cannot interleave."""
    p = paths()
    p.var.mkdir(parents=True, exist_ok=True)
    with (p.var / "ingest.lock").open("w") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("another market data update is running") from None
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def update(days: int = 7, client: EodClient | None = None, today: date | None = None) -> dict:
    """Refresh recent days from the API and rebuild. Returns a summary.

    A day already fetched after its session ended is not fetched again, so running this
    several times a day costs a few calls each time.
    """
    today = today or date.today()
    own = client is None
    client = client or EodClient()
    try:
        with build_lock():
            fetch_reference(client)
            report = fetch_range(client, ALL_EXCHANGES, today - timedelta(days=days), today)
            compiled = compile_all()
            splits = fetch_symbol_splits(client, split_coverage_symbols())
            counts = build_prices()
    finally:
        if own:
            client.close()
    return {
        "fetched": report.fetched,
        "failed": report.failed + splits.failed,
        "first_error": report.first_error or splits.first_error,
        "compiled": compiled,
        "api_calls": client.calls,
        **counts,
    }


# --------------------------------------------------------------------------- build


def split_is_unadjusted(prev_close: float, price: float, multiplier: float) -> bool:
    """Decide whether a split still shows as a jump in the price series.

    `price` is the first price on or after the split date and `prev_close` the close before
    it. If history were already adjusted, price / prev_close would sit near 1. If not, it
    sits near the multiplier (0.25 for a 4-for-1). Whichever is closer in log terms wins.
    """
    if prev_close <= 0 or price <= 0 or multiplier <= 0 or multiplier == 1:
        return False
    jump = math.log(price / prev_close)
    return abs(jump - math.log(multiplier)) < abs(jump)


# Overnight moves beyond these are examined as possible splits the source did not list.
GAP_DOWN, GAP_UP = 0.55, 1.9
_SPLIT_SIZES = (2, 3, 4, 5, 6, 7, 8, 10, 12, 15, 20, 25, 30, 35, 40, 50, 100)
GAP_RATIO_TOLERANCE = 0.06


def looks_like_split(ratio: float, volume_ratio: float | None) -> float | None:
    """If an overnight jump looks like an unlisted split, return the split's price ratio.

    `ratio` is the open over the previous close. `volume_ratio` is the day's share volume
    over the previous day's.

    A split of N-for-1 divides the price by N and multiplies the share count, so volume
    rises about N times. A reverse split does the opposite. A real crash or spike also
    moves the price, but on many times the usual volume. So a jump counts as split-like
    only when its size is close to a whole ratio and the volume changed by about as much
    as that ratio predicts.

    This is a judgment from daily bars, and it is sometimes wrong in both directions. That
    is why the result is used to leave trades out, never to rewrite prices.
    """
    if ratio <= 0:
        return None
    candidates = [1 / n for n in _SPLIT_SIZES] + [float(n) for n in _SPLIT_SIZES]
    nearest = min(candidates, key=lambda c: abs(math.log(ratio / c)))
    if abs(math.log(ratio / nearest)) > GAP_RATIO_TOLERANCE:
        return None
    if volume_ratio is None or volume_ratio <= 0:
        return nearest
    expected = 1 / nearest  # N for a split, 1/N for a reverse split
    return nearest if expected / 3 <= volume_ratio <= expected * 3 else None


def _quotes_glob(p: Paths) -> str:
    return str(p.quotes / "*" / "*.parquet")


def build_prices() -> dict[str, int]:
    """Build adjusted prices, the trading calendar and the tradeable universe."""
    p = paths()
    if not list(p.quotes.glob("*/*.parquet")):
        raise RuntimeError("no compiled quotes; run the fetch and compile stages first")
    con = duckdb.connect()
    con.execute(f"CREATE VIEW raw_quotes AS SELECT * FROM read_parquet('{_quotes_glob(p)}')")

    bench_ex, bench_sym = BENCHMARK
    con.execute(
        f"""
        CREATE TABLE calendar AS
        SELECT date FROM raw_quotes
        WHERE exchange = '{bench_ex}' AND symbol = '{bench_sym}' AND volume > 0
        ORDER BY date
        """
    )
    days = con.execute("SELECT count(*) FROM calendar").fetchone()
    if not days or not days[0]:
        raise RuntimeError(f"no {bench_ex}:{bench_sym} quotes; cannot derive a trading calendar")
    # A few symbols are filed under two US exchanges at once. Keep the listing that traded
    # more, so a symbol has one price a day and a signal on it is one trade, not two.
    us_list = ", ".join(f"'{e}'" for e in US_EXCHANGES)
    con.execute(
        f"""
        CREATE TABLE quotes AS
        SELECT q.* FROM raw_quotes q JOIN calendar USING (date)
        QUALIFY q.exchange NOT IN ({us_list}) OR row_number() OVER (
            PARTITION BY q.symbol, q.date, q.exchange IN ({us_list})
            ORDER BY q.volume DESC NULLS LAST, q.exchange
        ) = 1
        """
    )

    # Which listed splits still show up as a jump in the series?
    con.execute(
        "CREATE TABLE applied (exchange VARCHAR, symbol VARCHAR, effective DATE, "
        "ratio VARCHAR, multiplier DOUBLE)"
    )
    splits = load_splits(p)
    if splits:
        con.execute(
            "CREATE TABLE splits (exchange VARCHAR, symbol VARCHAR, date DATE, "
            "ratio VARCHAR, multiplier DOUBLE)"
        )
        con.executemany("INSERT INTO splits VALUES (?, ?, ?, ?, ?)", splits)
        candidates = con.execute(
            """
            WITH q AS (
                SELECT exchange, symbol, date, open, close,
                       lag(close) OVER (PARTITION BY exchange, symbol ORDER BY date) AS prev
                FROM quotes
            )
            SELECT s.exchange, s.symbol, min(q.date), s.ratio, s.multiplier,
                   arg_min(q.prev, q.date), arg_min(coalesce(nullif(q.open, 0), q.close), q.date)
            FROM splits s JOIN q ON q.exchange = s.exchange AND q.symbol = s.symbol
                 AND q.date >= s.date AND q.date < s.date + INTERVAL 7 DAY
            GROUP BY s.exchange, s.symbol, s.date, s.ratio, s.multiplier
            """
        ).fetchall()
        applied = [
            row[:5]
            for row in candidates
            if row[5] is not None and split_is_unadjusted(row[5], row[6], row[4])
        ]
        if applied:
            con.executemany("INSERT INTO applied VALUES (?, ?, ?, ?, ?)", applied)

    _copy(
        con,
        """
        WITH factors AS (
            SELECT q.exchange, q.symbol, q.date, exp(sum(ln(a.multiplier))) AS factor
            FROM quotes q JOIN applied a ON a.exchange = q.exchange AND a.symbol = q.symbol
                 AND q.date < a.effective
            GROUP BY q.exchange, q.symbol, q.date
        )
        SELECT q.exchange, q.symbol, q.date,
               q.open * coalesce(f.factor, 1) AS open, q.high * coalesce(f.factor, 1) AS high,
               q.low * coalesce(f.factor, 1) AS low, q.close * coalesce(f.factor, 1) AS close,
               q.volume / coalesce(f.factor, 1) AS volume,
               q.close AS raw_close, coalesce(f.factor, 1) AS split_factor
        FROM quotes q LEFT JOIN factors f USING (exchange, symbol, date)
        ORDER BY q.exchange, q.symbol, q.date
        """,
        p.prices,
    )
    # Jumps that survive the repair above: splits the source never listed, mostly recent.
    jumps = con.execute(
        f"""
        WITH bars AS (
            SELECT exchange, symbol, date, open, volume,
                   lag(close) OVER w AS prev, lag(volume) OVER w AS prev_volume
            FROM read_parquet('{p.prices}') WHERE exchange IN ({us_list})
            WINDOW w AS (PARTITION BY exchange, symbol ORDER BY date)
        )
        SELECT exchange, symbol, date, open / prev, volume / nullif(prev_volume, 0)
        FROM bars
        WHERE prev > 0 AND open > 0 AND (open / prev > {GAP_UP} OR open / prev < {GAP_DOWN})
        """
    ).fetchall()
    con.execute(
        "CREATE TABLE gaps (exchange VARCHAR, symbol VARCHAR, date DATE, ratio DOUBLE, "
        "volume_ratio DOUBLE, split_ratio DOUBLE)"
    )
    suspect = [
        (*row, likely) for row in jumps if (likely := looks_like_split(row[3], row[4])) is not None
    ]
    if suspect:
        con.executemany("INSERT INTO gaps VALUES (?, ?, ?, ?, ?, ?)", suspect)
    _copy(con, "SELECT * FROM gaps ORDER BY exchange, symbol, date", p.gaps)
    _copy(con, "SELECT * FROM calendar ORDER BY date", p.calendar)
    _copy(con, "SELECT * FROM applied ORDER BY exchange, symbol, effective", p.applied_splits)

    # Tradeable universe: liquid US listings as of the latest ADV_WINDOW trading days.
    # It is today's universe. Applying it to history is a look-ahead; see CLAUDE.md.
    symbol_files = [f for f in sorted(p.ref.glob("symbols_*.json")) if f.stat().st_size > 2]
    if symbol_files:
        names_sql = f"""
            SELECT regexp_extract(filename, 'symbols_(\\w+)\\.json', 1) AS exchange,
                   code AS symbol, any_value(name) AS name, any_value(type) AS type
            FROM read_json({_sql_list(symbol_files)}, format='array', filename=true,
                columns={{code: 'VARCHAR', name: 'VARCHAR', type: 'VARCHAR'}})
            GROUP BY ALL
        """
    else:
        names_sql = (
            "SELECT NULL::VARCHAR AS exchange, NULL::VARCHAR AS symbol, "
            "NULL::VARCHAR AS name, NULL::VARCHAR AS type WHERE false"
        )
    us = ", ".join(f"'{e}'" for e in US_EXCHANGES)
    _copy(
        con,
        f"""
        WITH recent AS (
            SELECT date FROM calendar ORDER BY date DESC LIMIT {ADV_WINDOW}
        ), liquid AS (
            SELECT exchange, symbol, avg(close * volume) AS dollar_volume,
                   arg_max(close, date) AS close, max(date) AS last_date
            FROM read_parquet('{p.prices}') JOIN recent USING (date)
            WHERE exchange IN ({us}) AND regexp_full_match(symbol, '{_TRADEABLE_SYMBOL}')
            GROUP BY exchange, symbol
        )
        SELECT l.exchange, l.symbol, n.name, n.type, l.close, l.dollar_volume,
               row_number() OVER (ORDER BY l.dollar_volume DESC) AS rank
        FROM liquid l LEFT JOIN ({names_sql}) n USING (exchange, symbol)
        WHERE l.dollar_volume >= {MIN_DOLLAR_VOLUME} AND l.close >= {MIN_PRICE}
          AND l.last_date = (SELECT max(date) FROM calendar)
        ORDER BY rank
        """,
        p.universe,
    )

    # The latest trading day whose bars are complete. A day fetched mid-session has a real
    # open but a provisional close, so the book may fill opens on it but not closes.
    final_through = None
    for (day,) in con.execute("SELECT date FROM calendar ORDER BY date DESC").fetchall():
        raw = _raw_file(p, bench_ex, day)
        if raw.exists() and _is_final(raw, day):
            final_through = day.isoformat()
            break
    _write_atomic(
        p.build_info,
        json.dumps(
            {"built_at": datetime.now(UTC).isoformat(), "final_through": final_through}
        ).encode(),
    )

    counts = {
        "trading_days": days[0],
        "price_rows": _count(con, p.prices),
        "splits_applied": _count(con, p.applied_splits),
        "suspected_unlisted_splits": _count(con, p.gaps),
        "universe": _count(con, p.universe),
    }
    con.close()
    return counts


def _copy(con: duckdb.DuckDBPyConnection, query: str, out: Path) -> None:
    tmp = out.with_name(out.name + ".tmp")
    con.execute(f"COPY ({query}) TO '{tmp}' (FORMAT parquet)")
    # Read-only: the query sandbox allow-lists these files, and DuckDB's allow-list would
    # otherwise let a query overwrite them in place. A rebuild replaces the file whole.
    tmp.chmod(0o444)
    os.replace(tmp, out)


def _count(con: duckdb.DuckDBPyConnection, parquet: Path) -> int:
    row = con.execute(f"SELECT count(*) FROM read_parquet('{parquet}')").fetchone()
    return row[0] if row else 0
