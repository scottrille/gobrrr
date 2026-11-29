"""`brrr`: the command line for the deterministic scaffolding."""

from __future__ import annotations

import argparse
import json
import sys
from datetime import UTC, date, datetime, timedelta
from typing import Any

import duckdb

from gobrrr import (
    agent,
    api,
    book,
    catalog,
    config,
    db,
    hypotheses,
    ingest,
    market,
    scheduler,
    settings,
    sources,
    study,
)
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
    try:
        with ingest.build_lock():
            failed = _fetch(start, date.today(), args.exchanges, reference=True)
            _build()
    except RuntimeError as exc:
        return _fail(exc)
    return 1 if failed else 0


def cmd_update(args: argparse.Namespace) -> int:
    try:
        summary = ingest.update(args.days)
    except RuntimeError as exc:
        return _fail(exc)
    print(json.dumps(summary))
    return 1 if summary["failed"] else 0


def cmd_build(args: argparse.Namespace) -> int:
    try:
        with ingest.build_lock():
            _build(fetch_splits=False)
    except RuntimeError as exc:
        return _fail(exc)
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
    try:
        columns, rows = market.query(args.query)
    except (duckdb.Error, RuntimeError, market.QueryError) as exc:
        return _fail(exc)
    _print_table(columns, rows[: args.limit])
    if len(rows) > args.limit:
        print(f"... {len(rows) - args.limit} more rows (raise --limit)")
    return 0


def _emit(args: argparse.Namespace, records: list[dict[str, Any]], columns: list[str]) -> None:
    """Print records as a table, or as JSON for programs (the agent reads JSON)."""
    if args.json:
        print(json.dumps(records, indent=1, default=str))
    else:
        _print_table(columns, [tuple(r.get(c) for c in columns) for r in records])


def cmd_source_seed(args: argparse.Namespace) -> int:
    con = db.connect()
    before = con.execute("SELECT count(*) FROM sources").fetchone()[0]
    for entry in catalog.CATALOG:
        entry = dict(entry)
        needs = entry.pop("needs", None)
        ready = needs is None or config.has_secret(needs)
        sources.add_source(con, origin="seed", status="active" if ready else "needs_human", **entry)
        if needs and ready:
            # A source seeded before its key arrived is switched on now.
            con.execute(
                "UPDATE sources SET status = 'active', consecutive_failures = 0 "
                "WHERE slug = ? AND status = 'needs_human' AND origin = 'seed'",
                (entry["slug"],),
            )
    after = con.execute("SELECT count(*) FROM sources").fetchone()[0]
    requests = 0
    for request in catalog.NEEDS_HUMAN:
        if request.get("secret") and config.has_secret(request["secret"]):
            continue
        exists = con.execute(
            "SELECT 1 FROM human_requests WHERE title = ?", (request["title"],)
        ).fetchone()
        if not exists:
            con.execute(
                "INSERT INTO human_requests (title, detail, created_at) VALUES (?, ?, ?)",
                (request["title"], request["detail"], db.now()),
            )
            requests += 1
    print(f"added {after - before} sources ({after} total) and {requests} requests for the owner")
    return 0


def cmd_source_list(args: argparse.Namespace) -> int:
    con = db.connect()
    records = db.rows(
        con,
        "SELECT s.*, (SELECT count(*) FROM events e WHERE e.source_id = s.id) AS events "
        "FROM sources s ORDER BY s.id",
    )
    columns = ["slug", "kind", "status", "interval_minutes", "events", "last_ok_at", "last_error"]
    _emit(args, records, columns)
    return 0


def cmd_source_add(args: argparse.Namespace) -> int:
    try:
        config = json.loads(args.config)
        if not isinstance(config, dict):
            raise ValueError("config must be a JSON object")
        con = db.connect()
        source_id = sources.add_source(
            con,
            slug=args.slug,
            name=args.name,
            kind=args.kind,
            config=config,
            interval_minutes=args.interval,
            origin=args.origin,
            rationale=args.rationale,
        )
    except (ValueError, sources.SourceError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(f"source {args.slug} is id {source_id}")
    return 0


def cmd_source_run(args: argparse.Namespace) -> int:
    con = db.connect()
    slugs = args.slugs
    if args.all:
        slugs = [
            r["slug"] for r in db.rows(con, "SELECT slug FROM sources WHERE status = 'active'")
        ]
        if not slugs:
            print("no active sources")
            return 0
    try:
        results = sources.run_due(con, slugs=slugs or None)
    except sources.SourceError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    records = [vars(r) for r in results]
    _emit(args, records, ["slug", "ok", "seen", "new", "error"])
    if not args.json:
        failed = sum(not r.ok for r in results)
        print(f"{len(results)} run, {failed} failed, {sum(r.new for r in results)} new events")
    return 0


def cmd_source_status(args: argparse.Namespace) -> int:
    try:
        sources.set_status(db.connect(), args.slug, args.status)
    except sources.SourceError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(f"{args.slug} is now {args.status}")
    return 0


def _since(value: str) -> str:
    """Accept an ISO time, or a span such as 90m, 6h or 3d meaning that long ago."""
    units = {"m": "minutes", "h": "hours", "d": "days"}
    if value[-1:] in units and value[:-1].isdigit():
        return db.to_iso(datetime.now(UTC) - timedelta(**{units[value[-1]]: int(value[:-1])}))
    moment = sources.parse_time(value, "iso")
    if moment is None:
        raise argparse.ArgumentTypeError(f"not a time or span: {value!r}")
    return db.to_iso(moment)


def cmd_events(args: argparse.Namespace) -> int:
    where, params = ["1 = 1"], []
    if args.source:
        where.append("s.slug = ?")
        params.append(args.source)
    if args.since:
        where.append("e.occurred_at >= ?")
        params.append(args.since)
    if args.symbol:
        where.append("EXISTS (SELECT 1 FROM json_each(e.symbols) WHERE value = ?)")
        params.append(args.symbol.upper())
    if args.search:
        where.append("(e.title LIKE ? OR e.body LIKE ?)")
        params += [f"%{args.search}%"] * 2
    records = db.rows(
        db.connect(),
        "SELECT e.id, s.slug AS source, e.occurred_at, e.fetched_at, e.title, e.body, e.url, "
        f"e.symbols, e.data FROM events e JOIN sources s ON s.id = e.source_id "
        f"WHERE {' AND '.join(where)} ORDER BY e.occurred_at DESC, e.id DESC LIMIT ?",
        *params,
        args.limit,
    )
    if not args.json:
        for record in records:
            record["symbols"] = " ".join(record["symbols"])
            record["title"] = record["title"][:90]
    _emit(args, records, ["id", "occurred_at", "source", "symbols", "title"])
    return 0


def cmd_request_list(args: argparse.Namespace) -> int:
    where = "" if args.all else "WHERE status = 'open'"
    records = db.rows(db.connect(), f"SELECT * FROM human_requests {where} ORDER BY id")
    if args.json:
        print(json.dumps(records, indent=1))
        return 0
    for record in records:
        print(f"#{record['id']} [{record['status']}] {record['title']}\n    {record['detail']}")
    if not records:
        print("no open requests")
    return 0


def cmd_request_add(args: argparse.Namespace) -> int:
    cursor = db.connect().execute(
        "INSERT INTO human_requests (title, detail, created_at) VALUES (?, ?, ?)",
        (args.title, args.detail, db.now()),
    )
    print(f"request #{cursor.lastrowid} filed")
    return 0


def cmd_request_resolve(args: argparse.Namespace) -> int:
    changed = (
        db.connect()
        .execute(
            "UPDATE human_requests SET status = ?, resolution = ?, resolved_at = ? WHERE id = ?",
            (args.status, args.note, db.now(), args.id),
        )
        .rowcount
    )
    if not changed:
        print(f"error: no request #{args.id}", file=sys.stderr)
        return 2
    print(f"request #{args.id} marked {args.status}")
    return 0


def _fail(exc: Exception) -> int:
    print(f"error: {exc}", file=sys.stderr)
    return 2


def cmd_hypothesis_add(args: argparse.Namespace) -> int:
    try:
        hypothesis_id = hypotheses.create(
            db.connect(),
            title=args.title,
            statement=args.statement,
            horizon=args.horizon,
            entry=args.entry,
            trigger_sql=args.sql,
            origin=args.origin,
        )
    except hypotheses.HypothesisError as exc:
        return _fail(exc)
    print(f"hypothesis #{hypothesis_id} recorded as an idea")
    return 0


def cmd_hypothesis_list(args: argparse.Namespace) -> int:
    records = hypotheses.listing(db.connect(), args.status)
    if not args.json:
        for record in records:
            record["mechanical"] = "yes" if record["trigger_sql"] else "no"
            record["title"] = record["title"][:60]
    columns = [
        "id",
        "status",
        "origin",
        "horizon",
        "mechanical",
        "studies",
        "latest_grade",
        "title",
    ]
    _emit(args, records, columns)
    return 0


def cmd_hypothesis_show(args: argparse.Namespace) -> int:
    try:
        record = hypotheses.detail(db.connect(), args.id)
    except hypotheses.HypothesisError as exc:
        return _fail(exc)
    if args.json:
        print(json.dumps(record, indent=1))
        return 0
    print(f"#{record['id']} [{record['status']}] {record['title']}")
    print(f"  {record['statement']}")
    print(f"  hold {record['horizon']} sessions, enter at {record['entry']}, by {record['origin']}")
    if record["trigger_sql"]:
        print(f"  trigger: {record['trigger_sql']}")
    for entry in record["log"]:
        print(f"  {entry['at']} {entry['author']:6} {entry['kind']:8} {entry['text']}")
    return 0


def cmd_hypothesis_status(args: argparse.Namespace) -> int:
    try:
        hypotheses.set_status(db.connect(), args.id, args.status, args.author, args.reason)
    except hypotheses.HypothesisError as exc:
        return _fail(exc)
    print(f"hypothesis #{args.id} is now {args.status}")
    return 0


def cmd_hypothesis_note(args: argparse.Namespace) -> int:
    try:
        hypotheses.note(db.connect(), args.id, args.author, args.text)
    except hypotheses.HypothesisError as exc:
        return _fail(exc)
    print(f"noted on hypothesis #{args.id}")
    return 0


def cmd_hypothesis_revise(args: argparse.Namespace) -> int:
    try:
        changed = hypotheses.revise(
            db.connect(),
            args.id,
            args.author,
            args.reason,
            title=args.title,
            statement=args.statement,
            horizon=args.horizon,
            entry=args.entry,
            trigger_sql=args.sql,
        )
    except hypotheses.HypothesisError as exc:
        return _fail(exc)
    print(f"hypothesis #{args.id}: changed {', '.join(changed) or 'nothing'}")
    return 0


def _percent(value: float | None) -> str:
    return "" if value is None else f"{value:+.2%}"


def cmd_study(args: argparse.Namespace) -> int:
    if args.hypothesis is None and not (args.sql and args.horizon):
        return _fail(ValueError("give --hypothesis, or both --sql and --horizon"))
    con = db.connect()
    try:
        duck = market.connect()
        try:
            result = hypotheses.run_study(
                con, duck, args.hypothesis, args.sql, args.horizon, args.entry
            )
        finally:
            duck.close()
    except (hypotheses.HypothesisError, study.StudyError, RuntimeError) as exc:
        return _fail(exc)
    if args.json:
        print(json.dumps(result, indent=1))
        return 0
    print(
        f"study #{result['study_id']}: {result['grade'].upper()}  "
        f"(hold {result['horizon']} sessions, enter at {result['entry']}, "
        f"out of sample from {result['holdout_start']}, attempt {result['attempt']})"
    )
    segments = [("in sample", result["in_sample"]), ("out of sample", result["out_of_sample"])]
    segments += [(year, stats) for year, stats in result["by_year"].items()]
    table = []
    for name, stats in segments:
        t_stat = stats.get("t_stat")
        table.append(
            (
                name,
                stats["trades"],
                stats["dates"],
                _percent(stats.get("mean_return")),
                _percent(stats.get("mean_excess")),
                _percent(stats.get("median_excess")),
                "" if stats.get("excess_hit_rate") is None else f"{stats['excess_hit_rate']:.0%}",
                "" if t_stat is None else f"{t_stat:.2f}",
            )
        )
    _print_table(
        ["period", "trades", "days", "mean", "mean excess", "median excess", "beat SPY", "t"], table
    )
    if result["signals_not_completed"]:
        print(f"{result['signals_not_completed']} signals had no entry or exit price")
    for flag in result["flags"]:
        print(f"flag: {flag}")
    for caveat in result["caveats"]:
        print(f"note: {caveat}")
    return 0


def _with_market(action):
    """Run action(state, duck) with both databases open; report errors without a traceback."""
    try:
        duck = market.connect()
    except RuntimeError as exc:
        return _fail(exc)
    try:
        return action(db.connect(), duck)
    except (book.BookError, hypotheses.HypothesisError) as exc:
        return _fail(exc)
    finally:
        duck.close()


def cmd_bet_place(args: argparse.Namespace) -> int:
    def action(state, duck) -> int:
        bet_id = book.place(
            state,
            duck,
            args.hypothesis,
            args.symbol,
            args.side,
            args.reason,
            origin=args.origin,
            horizon=args.horizon,
            entry=args.entry,
            notional=args.notional,
            event_ids=args.events,
        )
        print(f"bet #{bet_id} placed; it fills at the next {args.entry or 'entry'} price")
        return 0

    return _with_market(action)


def cmd_bet_close(args: argparse.Namespace) -> int:
    try:
        outcome = book.request_close(db.connect(), args.id, args.reason)
    except book.BookError as exc:
        return _fail(exc)
    print(f"bet #{args.id}: {outcome}")
    return 0


def cmd_bet_list(args: argparse.Namespace) -> int:
    def action(state, duck) -> int:
        records = book.positions(state, duck, args.status)[: args.limit]
        if not args.json:
            for record in records:
                result = (
                    record["ret"] if record["status"] == "closed" else record.get("unrealized_ret")
                )
                record["return"] = _percent(result)
                record["excess"] = _percent(record["excess"])
        columns = ["id", "hypothesis_id", "status", "symbol", "side", "entry_date", "exit_date"]
        _emit(args, records, [*columns, "return", "excess", "reason"])
        return 0

    return _with_market(action)


def cmd_book_settle(args: argparse.Namespace) -> int:
    def action(state, duck) -> int:
        fired = book.run_triggers(state, duck) if args.triggers else {}
        settled = book.settle(state, duck)
        print(json.dumps({"triggers": fired, "settled": settled}))
        return 0

    return _with_market(action)


def cmd_book_summary(args: argparse.Namespace) -> int:
    def action(state, duck) -> int:
        total = book.summary(state, duck)
        cards = book.scorecard(state, duck)
        if args.json:
            print(json.dumps({"summary": total, "hypotheses": cards}, indent=1))
            return 0
        print(
            f"{total['open']} open, {total['pending']} pending, {total['closed']} closed, "
            f"{total['cancelled']} cancelled"
        )
        print(
            f"realized {total['realized_pnl']:+,.0f}  unrealized {total['unrealized_pnl']:+,.0f}  "
            f"hit rate {'' if total['hit_rate'] is None else format(total['hit_rate'], '.0%')}  "
            f"mean excess {_percent(total['mean_excess'])}"
        )
        table = []
        for card in cards:
            forward = card["forward"]
            t_stat = forward.get("t_stat")
            table.append(
                (
                    card["id"],
                    card["status"],
                    card["latest_grade"],
                    card["open"],
                    card["closed"],
                    _percent(forward.get("mean_excess")),
                    "" if forward.get("hit_rate") is None else f"{forward['hit_rate']:.0%}",
                    "" if t_stat is None else f"{t_stat:.2f}",
                    f"{card['realized_pnl']:+,.0f}",
                    card["title"][:50],
                )
            )
        _print_table(
            [
                "id",
                "status",
                "backtest",
                "open",
                "closed",
                "fwd excess",
                "hit",
                "t",
                "pnl",
                "title",
            ],
            table,
        )
        return 0

    return _with_market(action)


def _report_run(run: dict[str, Any]) -> int:
    cost = "" if run["cost_usd"] is None else f", ${run['cost_usd']:.2f}"
    print(
        f"run #{run['id']} {run['status']}: {run['tool_calls']} tool calls, "
        f"{run['turns'] or 0} turns{cost}"
    )
    if run["output"]:
        print(run["output"])
    if run["error"]:
        print(f"error: {run['error']}", file=sys.stderr)
    return 0 if run["status"] == "ok" else 1


def cmd_agent_cycle(args: argparse.Namespace) -> int:
    try:
        return _report_run(agent.cycle())
    except agent.AgentError as exc:
        return _fail(exc)


def cmd_agent_chat(args: argparse.Namespace) -> int:
    try:
        return _report_run(agent.chat(args.text))
    except agent.AgentError as exc:
        return _fail(exc)


def cmd_agent_runs(args: argparse.Namespace) -> int:
    records = db.rows(db.connect(), "SELECT * FROM agent_runs ORDER BY id DESC LIMIT ?", args.limit)
    if not args.json:
        for record in records:
            record["output"] = record["output"].replace("\n", " ")[:70]
    columns = ["id", "kind", "status", "started_at", "turns", "tool_calls", "cost_usd", "output"]
    _emit(args, records, columns)
    return 0


def cmd_agent_journal(args: argparse.Namespace) -> int:
    records = db.rows(db.connect(), "SELECT * FROM journal ORDER BY id DESC LIMIT ?", args.limit)
    if args.json:
        print(json.dumps(records, indent=1))
        return 0
    for record in records:
        print(f"{record['at']} (run {record['run_id']})\n{record['text']}\n")
    return 0


def cmd_config(args: argparse.Namespace) -> int:
    state = db.connect()
    if args.key is None:
        for key in agent.SETTINGS:
            print(f"{key} = {json.dumps(agent.setting(state, key))}")
        return 0
    if args.key not in agent.SETTINGS:
        return _fail(ValueError(f"unknown setting; known: {', '.join(agent.SETTINGS)}"))
    if args.value is None:
        print(json.dumps(agent.setting(state, args.key)))
        return 0
    try:
        value = settings.parse(args.key, args.value)
    except ValueError as exc:
        return _fail(exc)
    db.set_setting(state, args.key, value)
    print(f"{args.key} = {json.dumps(value)}")
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    if args.once:
        for result in scheduler.tick():
            print(json.dumps(result))
        return 0
    scheduler.run_forever()
    return 0


def cmd_serve(args: argparse.Namespace) -> int:
    print(f"gobrrr on http://localhost:{args.port}  (ctrl-c to stop)", flush=True)
    api.serve(port=args.port, with_scheduler=not args.no_scheduler)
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

    source = commands.add_parser("source", help="signal sources").add_subparsers(
        dest="source_command", required=True
    )
    source.add_parser("seed", help="register the starting catalog").set_defaults(
        func=cmd_source_seed
    )
    listing = source.add_parser("list", help="every source and its health")
    listing.add_argument("--json", action="store_true")
    listing.set_defaults(func=cmd_source_list)
    add = source.add_parser("add", help="register a new source")
    add.add_argument("--slug", required=True)
    add.add_argument("--name", required=True)
    add.add_argument("--kind", required=True, choices=sorted(sources.FETCHERS))
    add.add_argument("--config", default="{}", help="JSON object; see gobrrr/sources.py")
    add.add_argument("--interval", type=int, default=60, help="minutes between fetches")
    add.add_argument("--rationale", default="", help="why this might predict anything")
    add.add_argument("--origin", default="agent", choices=["agent", "human"])
    add.set_defaults(func=cmd_source_add)
    run = source.add_parser("run", help="fetch due sources, or the named ones now")
    run.add_argument("slugs", nargs="*")
    run.add_argument("--all", action="store_true", help="every active source, due or not")
    run.add_argument("--json", action="store_true")
    run.set_defaults(func=cmd_source_run)
    status = source.add_parser("status", help="pause, resume or flag a source")
    status.add_argument("slug")
    status.add_argument("status", choices=sources.STATUSES)
    status.set_defaults(func=cmd_source_status)

    events = commands.add_parser("events", help="recorded signal events, newest first")
    events.add_argument("--source", help="source slug")
    events.add_argument("--symbol")
    events.add_argument("--since", type=_since, help="ISO time, or a span like 6h or 3d")
    events.add_argument("--search", help="text in the title or body")
    events.add_argument("--limit", type=int, default=30)
    events.add_argument("--json", action="store_true")
    events.set_defaults(func=cmd_events)

    request = commands.add_parser("request", help="things the owner is asked to do")
    request = request.add_subparsers(dest="request_command", required=True)
    request_list = request.add_parser("list")
    request_list.add_argument("--all", action="store_true", help="include resolved")
    request_list.add_argument("--json", action="store_true")
    request_list.set_defaults(func=cmd_request_list)
    request_add = request.add_parser("add")
    request_add.add_argument("--title", required=True)
    request_add.add_argument("--detail", default="")
    request_add.set_defaults(func=cmd_request_add)
    request_resolve = request.add_parser("resolve")
    request_resolve.add_argument("id", type=int)
    request_resolve.add_argument("--status", default="done", choices=["done", "declined"])
    request_resolve.add_argument("--note", default="")
    request_resolve.set_defaults(func=cmd_request_resolve)

    hyp = commands.add_parser("hypothesis", help="hypotheses and their history")
    hyp = hyp.add_subparsers(dest="hypothesis_command", required=True)
    hyp_add = hyp.add_parser("add", help="write a hypothesis down before testing it")
    hyp_add.add_argument("--title", required=True)
    hyp_add.add_argument("--statement", required=True, help="if these signals, then this outcome")
    hyp_add.add_argument("--horizon", type=int, required=True, help="trading sessions held")
    hyp_add.add_argument("--entry", default="next_open", choices=study.ENTRIES)
    hyp_add.add_argument("--sql", help="query returning date, symbol[, side] for the signal")
    hyp_add.add_argument("--origin", default="agent", choices=hypotheses.ORIGINS)
    hyp_add.set_defaults(func=cmd_hypothesis_add)
    hyp_list = hyp.add_parser("list")
    hyp_list.add_argument("--status", choices=hypotheses.STATUSES)
    hyp_list.add_argument("--json", action="store_true")
    hyp_list.set_defaults(func=cmd_hypothesis_list)
    hyp_show = hyp.add_parser("show", help="one hypothesis with its log and studies")
    hyp_show.add_argument("id", type=int)
    hyp_show.add_argument("--json", action="store_true")
    hyp_show.set_defaults(func=cmd_hypothesis_show)
    hyp_status = hyp.add_parser("status", help="activate, pause or reject")
    hyp_status.add_argument("id", type=int)
    hyp_status.add_argument("status", choices=hypotheses.STATUSES)
    hyp_status.add_argument("--reason", required=True)
    hyp_status.add_argument("--author", default="agent", choices=hypotheses.ORIGINS)
    hyp_status.set_defaults(func=cmd_hypothesis_status)
    hyp_note = hyp.add_parser("note", help="add to the log")
    hyp_note.add_argument("id", type=int)
    hyp_note.add_argument("text")
    hyp_note.add_argument("--author", default="agent", choices=hypotheses.ORIGINS)
    hyp_note.set_defaults(func=cmd_hypothesis_note)
    hyp_revise = hyp.add_parser("revise", help="change the definition; the old one is logged")
    hyp_revise.add_argument("id", type=int)
    hyp_revise.add_argument("--reason", required=True)
    hyp_revise.add_argument("--title")
    hyp_revise.add_argument("--statement")
    hyp_revise.add_argument("--horizon", type=int)
    hyp_revise.add_argument("--entry", choices=study.ENTRIES)
    hyp_revise.add_argument("--sql")
    hyp_revise.add_argument("--author", default="agent", choices=hypotheses.ORIGINS)
    hyp_revise.set_defaults(func=cmd_hypothesis_revise)

    study_cmd = commands.add_parser(
        "study", help="backtest a signal query: returns after each signal, against SPY"
    )
    study_cmd.add_argument("--hypothesis", type=int, help="record the study against this id")
    study_cmd.add_argument("--sql", help="query returning date, symbol[, side]")
    study_cmd.add_argument("--horizon", type=int, help="trading sessions held")
    study_cmd.add_argument("--entry", choices=study.ENTRIES)
    study_cmd.add_argument("--json", action="store_true")
    study_cmd.set_defaults(func=cmd_study)

    bet = commands.add_parser("bet", help="simulated bets (no real money)")
    bet = bet.add_subparsers(dest="bet_command", required=True)
    bet_place = bet.add_parser("place", help="bet on an active hypothesis")
    bet_place.add_argument("--hypothesis", type=int, required=True)
    bet_place.add_argument("--symbol", required=True)
    bet_place.add_argument("--side", required=True, choices=study.SIDES)
    bet_place.add_argument("--reason", required=True, help="what signal prompted this")
    bet_place.add_argument("--horizon", type=int, help="sessions held; default the hypothesis's")
    bet_place.add_argument("--entry", choices=study.ENTRIES, help="default the hypothesis's")
    bet_place.add_argument("--notional", type=float, default=book.DEFAULT_NOTIONAL)
    bet_place.add_argument("--events", type=int, nargs="*", help="ids of the triggering events")
    bet_place.add_argument("--origin", default="agent", choices=["agent", "human"])
    bet_place.set_defaults(func=cmd_bet_place)
    bet_close = bet.add_parser("close", help="end a bet early, at the next close")
    bet_close.add_argument("id", type=int)
    bet_close.add_argument("--reason", required=True)
    bet_close.set_defaults(func=cmd_bet_close)
    bet_list = bet.add_parser("list")
    bet_list.add_argument("--status", choices=["pending", "open", "closed", "cancelled"])
    bet_list.add_argument("--limit", type=int, default=50)
    bet_list.add_argument("--json", action="store_true")
    bet_list.set_defaults(func=cmd_bet_list)

    book_cmd = commands.add_parser("book", help="the simulated book as a whole")
    book_cmd = book_cmd.add_subparsers(dest="book_command", required=True)
    book_settle = book_cmd.add_parser("settle", help="fill and close bets from prices on disk")
    book_settle.add_argument(
        "--triggers", action="store_true", help="first place bets for trigger queries that fired"
    )
    book_settle.set_defaults(func=cmd_book_settle)
    book_summary = book_cmd.add_parser("summary", help="totals and each hypothesis's record")
    book_summary.add_argument("--json", action="store_true")
    book_summary.set_defaults(func=cmd_book_summary)

    agent_cmd = commands.add_parser("agent", help="the LLM agent")
    agent_cmd = agent_cmd.add_subparsers(dest="agent_command", required=True)
    agent_cmd.add_parser("cycle", help="run one research cycle now").set_defaults(
        func=cmd_agent_cycle
    )
    agent_chat = agent_cmd.add_parser("chat", help="send the agent a message")
    agent_chat.add_argument("text")
    agent_chat.set_defaults(func=cmd_agent_chat)
    agent_runs = agent_cmd.add_parser("runs", help="recent agent runs")
    agent_runs.add_argument("--limit", type=int, default=20)
    agent_runs.add_argument("--json", action="store_true")
    agent_runs.set_defaults(func=cmd_agent_runs)
    agent_journal = agent_cmd.add_parser("journal", help="what the agent wrote about its runs")
    agent_journal.add_argument("--limit", type=int, default=5)
    agent_journal.add_argument("--json", action="store_true")
    agent_journal.set_defaults(func=cmd_agent_journal)

    config_cmd = commands.add_parser("config", help="show or change settings")
    config_cmd.add_argument("key", nargs="?")
    config_cmd.add_argument("value", nargs="?")
    config_cmd.set_defaults(func=cmd_config)

    run_cmd = commands.add_parser(
        "run", help="run the scheduler: sources, price updates, settlement, agent cycles"
    )
    run_cmd.add_argument("--once", action="store_true", help="one pass, then exit")
    run_cmd.set_defaults(func=cmd_run)

    serve_cmd = commands.add_parser("serve", help="the web UI and API, with the scheduler")
    serve_cmd.add_argument("--port", type=int, default=8377)
    serve_cmd.add_argument("--no-scheduler", action="store_true")
    serve_cmd.set_defaults(func=cmd_serve)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
