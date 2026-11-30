"""Event studies: what happened to a stock after a signal, across history.

A study takes a query that returns one row per signal occurrence:

    date    the day the signal was known (for recorded events, `known_date`)
    symbol  a US listing
    side    'long' or 'short' (optional, default 'long')

and measures the return from entering after that day and holding for a number of trading
sessions, against SPY over the same sessions.

Entry rules:
    next_open  buy at the open of the first trading day after `date`. Always honest.
    close      buy at the close of `date` itself (or the next trading day if `date` is not
               one). Honest only if the signal is known before that close, as calendar
               facts are. The result carries a flag saying so.

All arithmetic here is deterministic. The agent proposes the query; it does not get to
compute or restate the result.
"""

from __future__ import annotations

import json
import math
import statistics
from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from typing import Any

import duckdb

from gobrrr import market, uploads
from gobrrr.config import BENCHMARK

ENTRIES = ("next_open", "close")
SIDES = ("long", "short")
MAX_HORIZON = 252
# The share of trading days, counted from the start, that a hypothesis may be shaped on.
IN_SAMPLE_SHARE = 0.7
# Thresholds for the flags below.
MIN_OUT_OF_SAMPLE_DATES = 30
MIN_T_STAT = 2.0
EXTREME_RETURN = 0.8
# Signal dates re-run with later data hidden, to catch queries that read the future.
LOOKAHEAD_SAMPLES = 12
# Tables whose rows carry a date, and the column that says when each row became known.
_DATED_TABLES = {
    "prices": "date",
    "tradeable": "date",
    "indices": "date",
    "events": "known_date",
    "event_symbols": "known_date",
}


def dated_tables(con: duckdb.DuckDBPyConnection) -> dict[str, str]:
    """Every table to hide the future of, with the SQL for each row's known date.

    The built-in tables, plus each uploaded table that has a date column and is present in
    this connection.
    """
    present = {r[0] for r in con.execute("SELECT view_name FROM duckdb_views()").fetchall()}
    dated = dict(_DATED_TABLES)
    for table in uploads.tables():
        if table["date_column"] and table["name"] in present:
            dated[table["name"]] = f"CAST({table['date_column']} AS DATE)"
    return dated


# Table functions a signal query may call. Every other one reads something by name or by
# path (read_parquet, query, duckdb_views...), which is a way around the hidden data.
_TABLE_FUNCTIONS = frozenset({"unnest", "range", "generate_series"})

CAVEATS = [
    "Returns are measured over SPY for the same sessions. A trade in SPY itself is measured "
    "over SPY's average return for a holding period of that length.",
    "History holds only symbols listed today, which flatters long-side results.",
    "Dividends are not included in returns.",
    "No trading costs are modelled.",
]


class StudyError(ValueError):
    pass


@dataclass
class Trade:
    date: date
    symbol: str
    side: str
    entry_date: date
    exit_date: date
    entry_price: float
    exit_price: float
    ret: float  # signed by side: positive means the bet made money
    excess: float  # signed return over the benchmark's signed return


def default_holdout_start(con: duckdb.DuckDBPyConnection) -> date:
    """The first out-of-sample day: IN_SAMPLE_SHARE of the way through the calendar."""
    row = con.execute(
        f"SELECT date FROM calendar WHERE i = (SELECT CAST(max(i) * {IN_SAMPLE_SHARE} AS INT) + 1 "
        "FROM calendar)"
    ).fetchone()
    if not row:
        raise StudyError("the trading calendar is empty")
    return row[0]


def benchmark_drift(con: duckdb.DuckDBPyConnection, horizon: int, entry: str) -> float:
    """What the benchmark itself returns, on average, over one holding period.

    A bet on SPY cannot be measured against SPY: the difference is always zero. So a trade
    in the benchmark is measured against this instead, the average return of holding SPY for
    the same number of sessions starting on any day. A market-timing idea then has to beat
    simply being in the market.
    """
    bench_ex, bench_sym = BENCHMARK
    price, offset = ("open", horizon - 1) if entry == "next_open" else ("close", horizon)
    row = con.execute(
        f"""
        WITH bench AS (
            SELECT c.i, p.open, p.close FROM prices p JOIN calendar c USING (date)
            WHERE p.exchange = ? AND p.symbol = ?
        )
        SELECT avg(x.close / e.{price} - 1) FROM bench e JOIN bench x ON x.i = e.i + ?
        WHERE e.{price} > 0
        """,
        [bench_ex, bench_sym, offset],
    ).fetchone()
    return float(row[0]) if row and row[0] is not None else 0.0


def tables_read(con: duckdb.DuckDBPyConnection, sql: str) -> set[str]:
    """The tables a signal query reads, refusing any reference the look-ahead check cannot hide.

    The check hides the future by redefining each dated table under its own bare name. So a
    query may name a table only that way: no schema or catalog, no file path, and no table
    function that fetches by name or path. This is decided on the parsed statement, not its
    text, so quoting, comments and string concatenation make no difference.
    """
    try:
        parsed = json.loads(con.execute("SELECT json_serialize_sql(?)", [sql]).fetchall()[0][0])
    except duckdb.Error as exc:
        raise StudyError(f"signal query failed: {exc}") from None
    if parsed.get("error"):
        raise StudyError(f"signal query failed: {parsed.get('error_message', 'not valid SQL')}")
    named: set[str] = set()
    defined: set[str] = set()

    def walk(node: Any) -> None:
        if isinstance(node, list):
            for item in node:
                walk(item)
            return
        if not isinstance(node, dict):
            return
        kind = node.get("type")
        if kind == "BASE_TABLE":
            if node.get("schema_name") or node.get("catalog_name"):
                raise StudyError(_BARE_NAMES)
            named.add(str(node.get("table_name", "")).lower())
        elif kind == "TABLE_FUNCTION":
            function = node.get("function") or {}
            if str(function.get("function_name", "")).lower() not in _TABLE_FUNCTIONS:
                raise StudyError(_BARE_NAMES)
        elif kind == "SHOW_REF":
            raise StudyError(_BARE_NAMES)
        for entry in (node.get("cte_map") or {}).get("map") or []:
            defined.add(str(entry.get("key", "")).lower())
        for value in node.values():
            walk(value)

    walk(parsed)
    known = {
        str(row[0]).lower()
        for row in con.execute(
            "SELECT table_name FROM duckdb_tables() WHERE NOT internal UNION ALL "
            "SELECT view_name FROM duckdb_views() WHERE NOT internal"
        ).fetchall()
    }
    # Names starting with an underscore are this module's own working tables.
    known = {name for name in known if not name.startswith("_")}
    unknown = sorted(named - known - defined)
    if unknown:
        raise StudyError(f"signal query failed: no table named {unknown[0]!r}. {_BARE_NAMES_HINT}")
    return named & known


_BARE_NAMES_HINT = (
    "Refer to tables by their bare names: no schema prefix, no file path, and no table "
    "function other than unnest, range and generate_series"
)
_BARE_NAMES = f"signal query failed: {_BARE_NAMES_HINT[0].lower()}{_BARE_NAMES_HINT[1:]}"


def trades_for(
    con: duckdb.DuckDBPyConnection, sql: str, horizon: int, entry: str = "next_open"
) -> tuple[list[Trade], int]:
    """Resolve signal rows into completed trades. Returns (trades, signals not completed).

    A signal is not completed when its symbol has no price on the entry or exit day: too
    recent to have run its horizon, not a US listing, or missing from the data.
    """
    if entry not in ENTRIES:
        raise StudyError(f"entry must be one of {', '.join(ENTRIES)}")
    if not 1 <= horizon <= MAX_HORIZON:
        raise StudyError(f"horizon must be between 1 and {MAX_HORIZON} trading days")
    if not sql.strip():
        raise StudyError("the signal query is empty")
    try:
        # One parsed SELECT only. Without this a query could close the wrapping parenthesis
        # itself and run further statements, such as replacing the price views.
        sql = market.single_select(sql)
    except market.QueryError as exc:
        raise StudyError(f"signal query failed: {exc}") from None
    tables_read(con, sql)
    try:
        columns = [r[0] for r in con.execute(f"DESCRIBE SELECT * FROM (\n{sql}\n)").fetchall()]
    except (duckdb.Error, market.QueryError) as exc:
        raise StudyError(f"signal query failed: {exc}") from None
    lower = {c.lower() for c in columns}
    if not {"date", "symbol"} <= lower:
        raise StudyError("the signal query must return columns named date and symbol")
    side = "lower(CAST(side AS VARCHAR))" if "side" in lower else "'long'"
    try:
        con.execute(
            f"""
            CREATE OR REPLACE TEMP TABLE _signals AS
            SELECT DISTINCT CAST(date AS DATE) AS date, upper(CAST(symbol AS VARCHAR)) AS symbol,
                   {side} AS side
            FROM (\n{sql}\n) WHERE date IS NOT NULL AND symbol IS NOT NULL
            """
        )
    except duckdb.Error as exc:
        raise StudyError(f"signal query failed: {exc}") from None
    bad = con.execute(
        "SELECT DISTINCT side FROM _signals WHERE side IS NULL OR side NOT IN ('long', 'short')"
    ).fetchall()
    if bad:
        raise StudyError(f"side must be 'long' or 'short', got {bad[0][0]!r}")
    total = con.execute("SELECT count(*) FROM _signals").fetchone()
    signals = total[0] if total else 0

    if entry == "next_open":
        # First trading day strictly after the signal date; hold `horizon` sessions.
        entry_i = "(SELECT count(*) FROM calendar c WHERE c.date <= s.date) + 1"
        exit_i = f"entry_i + {horizon - 1}"
        price = "open"
    else:
        # The signal date's own close, or the next trading day's if it is not one.
        entry_i = "(SELECT min(c.i) FROM calendar c WHERE c.date >= s.date)"
        exit_i = f"entry_i + {horizon}"
        price = "close"
    bench_ex, bench_sym = BENCHMARK
    rows = con.execute(
        f"""
        WITH px AS (
            SELECT t.symbol, c.i, t.date, t.open, t.close
            FROM tradeable t JOIN calendar c USING (date)
        ), bench AS (
            SELECT c.i, p.open, p.close FROM prices p JOIN calendar c USING (date)
            WHERE p.exchange = '{bench_ex}' AND p.symbol = '{bench_sym}'
        ), placed AS (
            SELECT s.*, {entry_i} AS entry_i FROM _signals s
        ), spans AS (
            SELECT *, {exit_i} AS exit_i FROM placed
        )
        SELECT s.date, s.symbol, s.side, pe.date, px.date, pe.{price}, px.close,
               px.close / pe.{price} - 1, bx.close / be.{price} - 1
        FROM spans s
        JOIN px pe ON pe.symbol = s.symbol AND pe.i = s.entry_i
        JOIN px ON px.symbol = s.symbol AND px.i = s.exit_i
        JOIN bench be ON be.i = s.entry_i
        JOIN bench bx ON bx.i = s.exit_i
        WHERE pe.{price} > 0 AND px.close > 0 AND be.{price} > 0
          -- Leave out a trade held across a suspected unlisted split: its return is an
          -- artefact of the share count changing, not something the stock did.
          AND NOT EXISTS (
              SELECT 1 FROM gaps g
              WHERE g.symbol = s.symbol AND g.date > pe.date AND g.date <= px.date
          )
        ORDER BY pe.date, s.symbol, s.side
        """
    ).fetchall()
    across_gap = con.execute(
        f"""
        WITH px AS (
            SELECT t.symbol, c.i, t.date FROM tradeable t JOIN calendar c USING (date)
        ), placed AS (
            SELECT s.*, {entry_i} AS entry_i FROM _signals s
        ), spans AS (
            SELECT *, {exit_i} AS exit_i FROM placed
        )
        SELECT count(*) FROM spans s
        JOIN px pe ON pe.symbol = s.symbol AND pe.i = s.entry_i
        JOIN px ON px.symbol = s.symbol AND px.i = s.exit_i
        WHERE EXISTS (
            SELECT 1 FROM gaps g
            WHERE g.symbol = s.symbol AND g.date > pe.date AND g.date <= px.date
        )
        """
    ).fetchall()[0][0]
    con.execute("CREATE OR REPLACE TEMP TABLE _across_gap AS SELECT ? AS n", [across_gap])
    trades = []
    drift = None
    for when, symbol, which, entry_date, exit_date, entry_px, exit_px, ret, bench in rows:
        if symbol == bench_sym:
            if drift is None:
                drift = benchmark_drift(con, horizon, entry)
            bench = drift
        sign = 1.0 if which == "long" else -1.0
        trades.append(
            Trade(
                date=when,
                symbol=symbol,
                side=which,
                entry_date=entry_date,
                exit_date=exit_date,
                entry_price=entry_px,
                exit_price=exit_px,
                ret=sign * ret,
                excess=sign * (ret - bench),
            )
        )
    return trades, signals - len(trades)


def lookahead_dates(con: duckdb.DuckDBPyConnection, sql: str) -> tuple[list[date], int]:
    """Find signals that depend on data from after their own date.

    Takes a sample of the signal dates. For each, runs the query again with every dated
    table cut off at that date, and compares the signals for that date with the full run.
    A query that only looks backwards gives the same answer both times. Returns (the
    sampled dates whose signals changed, how many dates were sampled).

    Call after trades_for, which leaves the full run's signals in `_signals`. This is a
    spot check on a sample, not a proof: it catches a query that reads the future
    systematically, and can miss one that does so on a few dates only.
    """
    sql = market.single_select(sql)
    dates = [
        r[0] for r in con.execute("SELECT DISTINCT date FROM _signals ORDER BY date").fetchall()
    ]
    if not dates:
        return [], 0
    step = max(1, len(dates) // LOOKAHEAD_SAMPLES)
    sample = dates[step // 2 :: step][:LOOKAHEAD_SAMPLES]
    columns = {r[0].lower() for r in con.execute(f"DESCRIBE SELECT * FROM (\n{sql}\n)").fetchall()}
    side = "lower(CAST(side AS VARCHAR))" if "side" in columns else "'long'"
    changed = []
    dated = dated_tables(con)
    for day in sample:
        hidden = ", ".join(
            f"{table} AS (SELECT * FROM main.{table} WHERE {column} <= DATE '{day}')"
            for table, column in dated.items()
        )
        try:
            seen = con.execute(
                f"WITH {hidden} SELECT DISTINCT upper(CAST(symbol AS VARCHAR)), {side} "
                f"FROM (\n{sql}\n) WHERE CAST(date AS DATE) = DATE '{day}' AND symbol IS NOT NULL"
            ).fetchall()
        except duckdb.Error:
            changed.append(day)
            continue
        full = con.execute("SELECT symbol, side FROM _signals WHERE date = ?", [day]).fetchall()
        if set(seen) != set(full):
            changed.append(day)
    return changed, len(sample)


def summarize(trades: list[Trade]) -> dict[str, Any]:
    """Statistics for a set of trades.

    Signals that fire on the same day are not independent, so the t statistic is computed
    on per-day average excess returns, not on individual trades.
    """
    if not trades:
        return {"trades": 0, "dates": 0}
    by_day: dict[date, list[float]] = defaultdict(list)
    for trade in trades:
        by_day[trade.entry_date].append(trade.excess)
    daily = [statistics.fmean(values) for values in by_day.values()]
    t_stat = None
    if len(daily) >= 2:
        spread = statistics.stdev(daily)
        if spread > 0:
            t_stat = statistics.fmean(daily) / (spread / math.sqrt(len(daily)))
    returns = [t.ret for t in trades]
    excess = [t.excess for t in trades]
    return {
        "trades": len(trades),
        "dates": len(daily),
        "mean_return": statistics.fmean(returns),
        "median_return": statistics.median(returns),
        "hit_rate": sum(r > 0 for r in returns) / len(returns),
        "mean_excess": statistics.fmean(excess),
        "median_excess": statistics.median(excess),
        "excess_hit_rate": sum(x > 0 for x in excess) / len(excess),
        "t_stat": t_stat,
    }


def assess(in_sample: dict[str, Any], out_of_sample: dict[str, Any]) -> tuple[str, list[str]]:
    """Grade the evidence and list what is wrong with it. Returns (grade, flags).

    supported    the effect holds out of sample with enough independent days behind it
    weak         the out-of-sample direction agrees but the evidence is thin
    unsupported  nothing out of sample, or it points the other way

    run() adds a fourth grade, invalid, when the signal query is found reading the future.
    """
    flags = []
    if not out_of_sample["trades"] or not in_sample["trades"]:
        missing = "out-of-sample" if not out_of_sample["trades"] else "in-sample"
        return "unsupported", [f"no {missing} trades"]
    agrees = (in_sample["mean_excess"] > 0) == (out_of_sample["mean_excess"] > 0)
    if not agrees:
        flags.append("out-of-sample excess return has the opposite sign to in-sample")
    if out_of_sample["mean_excess"] <= 0:
        flags.append("out-of-sample excess return is not positive")
    thin = out_of_sample["dates"] < MIN_OUT_OF_SAMPLE_DATES
    if thin:
        flags.append(
            f"only {out_of_sample['dates']} out-of-sample days "
            f"(want {MIN_OUT_OF_SAMPLE_DATES} or more)"
        )
    weak_t = (out_of_sample["t_stat"] or 0.0) < MIN_T_STAT
    if weak_t:
        flags.append(f"out-of-sample t statistic is below {MIN_T_STAT:g}")
    if not agrees or out_of_sample["mean_excess"] <= 0:
        return "unsupported", flags
    return ("weak" if thin or weak_t else "supported"), flags


def run(
    con: duckdb.DuckDBPyConnection,
    sql: str,
    horizon: int,
    entry: str = "next_open",
    holdout_start: date | None = None,
) -> dict[str, Any]:
    """Run an event study and return a JSON-ready result."""
    holdout_start = holdout_start or default_holdout_start(con)
    trades, incomplete = trades_for(con, sql, horizon, entry)
    in_sample = [t for t in trades if t.entry_date < holdout_start]
    out_of_sample = [t for t in trades if t.entry_date >= holdout_start]
    summary_in, summary_out = summarize(in_sample), summarize(out_of_sample)
    grade, flags = assess(summary_in, summary_out)
    peeked, sampled = lookahead_dates(con, sql)
    if peeked:
        # Whatever the numbers say, they were earned with tomorrow's newspaper.
        grade = "invalid"
        flags.insert(
            0,
            f"look-ahead: on {len(peeked)} of {sampled} sampled dates the signal changes when "
            f"later data is hidden (first: {peeked[0]}). The query reads data from after its "
            "own signal date, so this result means nothing",
        )
    if entry == "close":
        flags.append("same-day close entry: honest only if the signal is known before the close")
    left_out = con.execute("SELECT n FROM _across_gap").fetchall()[0][0]
    if left_out:
        flags.append(
            f"{left_out} trades left out: a suspected unlisted split falls inside the holding "
            "period, so the price change there cannot be trusted"
        )
    extreme = sum(abs(t.ret) > EXTREME_RETURN for t in trades)
    if extreme:
        flags.append(
            f"{extreme} trades moved more than {EXTREME_RETURN:.0%}: check for unadjusted splits"
        )
    caveats = list(CAVEATS)
    read = tables_read(con, market.single_select(sql))
    used = [table for table in uploads.tables() if table["name"] in read]
    for table in used:
        if table["date_column"]:
            caveats.append(
                f"Uses the uploaded table {table['name']}, taking {table['date_column']} as "
                "the day each row became known. That is taken on trust: nothing here can "
                "check when the file's rows were really public."
            )
        else:
            # Nothing hides this table's future, so the result cannot count as support.
            if grade == "supported":
                grade = "weak"
            flags.append(
                f"uses the uploaded table {table['name']}, which has no date column set, so "
                "nothing stops this query reading rows that were not yet known. The grade "
                "cannot be better than weak"
            )
    by_year: dict[int, list[Trade]] = defaultdict(list)
    for trade in trades:
        by_year[trade.entry_date.year].append(trade)
    return {
        "horizon": horizon,
        "entry": entry,
        "holdout_start": holdout_start.isoformat(),
        "signals_not_completed": incomplete - left_out,
        "trades_left_out_for_gaps": left_out,
        "grade": grade,
        "flags": flags,
        "caveats": caveats,
        # The date column each uploaded table had when this study ran.
        "uploaded_tables": [
            {"name": table["name"], "date_column": table["date_column"]} for table in used
        ],
        "all": summarize(trades),
        "in_sample": summary_in,
        "out_of_sample": summary_out,
        "by_year": {str(year): summarize(by_year[year]) for year in sorted(by_year)},
        "sample_trades": [
            {
                "date": t.date.isoformat(),
                "symbol": t.symbol,
                "side": t.side,
                "entry_date": t.entry_date.isoformat(),
                "exit_date": t.exit_date.isoformat(),
                "return": round(t.ret, 5),
                "excess": round(t.excess, 5),
            }
            for t in trades[-10:]
        ],
    }
