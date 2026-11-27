"""`brrr`: the command line for the deterministic scaffolding."""

from __future__ import annotations

import argparse
import sys
from datetime import date, timedelta

from gobrrr import ingest, market
from gobrrr.config import ALL_EXCHANGES, paths
from gobrrr.eod import EodClient


def _progress(report: ingest.FetchReport, total: int) -> None:
    done = report.fetched + report.failed
    if done % 250 == 0 or done == total:
        print(f"  {done}/{total} fetched ({report.failed} failed)", flush=True)


def _fetch(start: date, end: date, exchanges: list[str], reference: bool) -> int:
    client = EodClient()
    try:
        if reference:
            print("fetching symbol lists and splits")
            ingest.fetch_reference(client)
        print(f"fetching {', '.join(exchanges)} from {start} to {end}")
        report = ingest.fetch_range(client, exchanges, start, end, progress=_progress)
    finally:
        client.close()
    print(
        f"fetched {report.fetched}, already had {report.skipped}, failed {report.failed} "
        f"({client.calls} API calls)"
    )
    if report.failed:
        print(f"first failure: {report.first_error}")
    return report.failed


def _build(fetch_splits: bool = True) -> None:
    written = ingest.compile_all()
    print(f"compiled {written} exchange-year files")
    if fetch_splits:
        client = EodClient()
        try:
            symbols = ingest.split_coverage_symbols()
            print(f"fetching split history for up to {len(symbols)} liquid symbols")
            report = ingest.fetch_symbol_splits(client, symbols)
        finally:
            client.close()
        print(f"fetched {report.fetched}, already fresh {report.skipped}, failed {report.failed}")
        if report.failed:
            print(f"first failure: {report.first_error}")
    for name, value in ingest.build_prices().items():
        print(f"  {name}: {value:,}")


def cmd_backfill(args: argparse.Namespace) -> int:
    start = date.fromisoformat(args.start) if args.start else ingest.default_start()
    failed = _fetch(start, date.today(), args.exchanges, reference=True)
    _build()
    return 1 if failed else 0


def cmd_update(args: argparse.Namespace) -> int:
    start = date.today() - timedelta(days=args.days)
    failed = _fetch(start, date.today(), list(ALL_EXCHANGES), reference=True)
    _build()
    return 1 if failed else 0


def cmd_build(args: argparse.Namespace) -> int:
    _build(fetch_splits=False)
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    p = paths()
    for exchange in ALL_EXCHANGES:
        days = sorted(f.name[:10] for f in (p.raw / exchange).glob("*.json.gz"))
        span = f"{days[0]} to {days[-1]}" if days else "nothing"
        print(f"raw {exchange:7} {len(days):5} days  {span}")
    if not p.prices.exists():
        print("prices: not built")
        return 0
    _print_table(
        *market.query(
            "SELECT exchange, count(DISTINCT symbol) AS symbols, count(*) AS row_count, "
            "min(date) AS first, max(date) AS last FROM prices GROUP BY exchange ORDER BY exchange"
        )
    )
    _print_table(
        *market.query(
            "SELECT (SELECT count(*) FROM calendar) AS trading_days, "
            "(SELECT count(*) FROM splits) AS splits_applied, "
            "(SELECT count(*) FROM universe) AS universe"
        )
    )
    return 0


def cmd_sql(args: argparse.Namespace) -> int:
    columns, rows = market.query(args.query)
    _print_table(columns, rows[: args.limit])
    if len(rows) > args.limit:
        print(f"... {len(rows) - args.limit} more rows (raise --limit)")
    return 0


def _print_table(columns: list[str], rows: list[tuple]) -> None:
    def fmt(value: object) -> str:
        if isinstance(value, float):
            return f"{value:,.4f}"
        return "" if value is None else str(value)

    cells = [[fmt(v) for v in row] for row in rows]
    widths = [max(len(c), *(len(r[i]) for r in cells)) for i, c in enumerate(columns)]
    print("  ".join(c.ljust(w) for c, w in zip(columns, widths, strict=True)))
    for row in cells:
        print("  ".join(v.ljust(w) for v, w in zip(row, widths, strict=True)))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="brrr", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)

    data = commands.add_parser("data", help="market data").add_subparsers(
        dest="data_command", required=True
    )
    backfill = data.add_parser("backfill", help="download full daily history (resumable)")
    backfill.add_argument("--start", help="YYYY-MM-DD, default about 10 years ago")
    backfill.add_argument("--exchanges", nargs="+", default=list(ALL_EXCHANGES))
    backfill.set_defaults(func=cmd_backfill)
    update = data.add_parser("update", help="fetch recent days and rebuild")
    update.add_argument("--days", type=int, default=7)
    update.set_defaults(func=cmd_update)
    data.add_parser("build", help="rebuild prices from downloaded quotes").set_defaults(
        func=cmd_build
    )
    data.add_parser("status", help="what is on disk").set_defaults(func=cmd_status)

    sql = commands.add_parser("sql", help="read-only DuckDB query over market data")
    sql.add_argument("query")
    sql.add_argument("--limit", type=int, default=50)
    sql.set_defaults(func=cmd_sql)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
