import json
from datetime import UTC, date, datetime

import duckdb
import pytest

from gobrrr import cli, db, hypotheses, market, sources, study
from tests.conftest import trading_days, write_prices


def signal(*rows: tuple) -> str:
    """A signal query from literal (date, symbol[, side]) rows."""
    names = ["date", "symbol", "side"][: len(rows[0])]
    selects = [
        "SELECT "
        + ", ".join(f"'{value}' AS {name}" for value, name in zip(row, names, strict=True))
        for row in rows
    ]
    return " UNION ALL ".join(selects)


# ------------------------------------------------------------------ entry and exit


def test_next_open_enters_the_day_after_the_signal(market_data):
    days = market_data
    trades, incomplete = study.trades_for(market.connect(), signal((days[2], "AAA")), horizon=2)
    (trade,) = trades
    # Signal on session 3: in at the open of session 4 (14.0), out at the close of 5 (15.5).
    assert (trade.entry_date, trade.exit_date) == (days[3], days[4])
    assert (trade.entry_price, trade.exit_price) == (14.0, 15.5)
    assert trade.ret == pytest.approx(15.5 / 14.0 - 1)
    assert incomplete == 0


def test_horizon_one_is_a_single_session(market_data):
    days = market_data
    ((trade,), _) = study.trades_for(market.connect(), signal((days[2], "AAA")), horizon=1)
    assert trade.entry_date == trade.exit_date == days[3]
    assert trade.ret == pytest.approx(14.5 / 14.0 - 1)


def test_close_entry_uses_the_signal_days_own_close(market_data):
    days = market_data
    ((trade,), _) = study.trades_for(
        market.connect(), signal((days[2], "AAA")), horizon=2, entry="close"
    )
    assert (trade.entry_date, trade.exit_date) == (days[2], days[4])
    assert (trade.entry_price, trade.exit_price) == (13.5, 15.5)


def test_weekend_signal_enters_at_the_next_session(market_data):
    days = market_data
    saturday = date(2024, 1, 6)
    assert saturday not in days
    ((at_open,), _) = study.trades_for(market.connect(), signal((saturday, "AAA")), horizon=1)
    assert at_open.entry_date == date(2024, 1, 8)
    ((at_close,), _) = study.trades_for(
        market.connect(), signal((saturday, "AAA")), horizon=1, entry="close"
    )
    assert at_close.entry_date == date(2024, 1, 8)


def test_a_signal_never_enters_on_or_before_its_own_day_at_next_open(market_data):
    days = market_data
    sql = " UNION ALL ".join(signal((day, "AAA")) for day in days[:10])
    trades, _ = study.trades_for(market.connect(), sql, horizon=3)
    assert len(trades) == 10
    assert all(t.entry_date > t.date for t in trades)


def test_short_side_flips_the_sign_and_excess_is_over_the_benchmark(var):
    days = trading_days(6)
    rows = []
    for i, day in enumerate(days, start=1):
        rows.append(("NYSE", "AAA", day, 100.0, 100.0 + 10 * i))  # rises
        rows.append(("AMEX", "SPY", day, 100.0, 100.0 + 2 * i))
    write_prices(var, rows)
    sql = signal((days[0], "AAA", "long"), (days[0], "AAA", "short"))
    trades, _ = study.trades_for(market.connect(), sql, horizon=1)
    by_side = {t.side: t for t in trades}
    # Session 2: AAA 100 -> 120 (+20%), SPY 100 -> 104 (+4%).
    assert by_side["long"].ret == pytest.approx(0.20)
    assert by_side["long"].excess == pytest.approx(0.16)
    assert by_side["short"].ret == pytest.approx(-0.20)
    assert by_side["short"].excess == pytest.approx(-0.16)


def test_a_trade_in_the_benchmark_is_measured_against_its_average_drift(var):
    days = trading_days(6)
    # SPY gains 1 percent every session except the fourth, when it gains 5.
    closes = [100.0]
    for i in range(1, 6):
        closes.append(closes[-1] * (1.05 if i == 3 else 1.01))
    rows = [("AMEX", "SPY", d, closes[i], closes[i]) for i, d in enumerate(days)]
    write_prices(var, rows)
    con = market.connect()
    drift = study.benchmark_drift(con, 1, "close")
    assert drift == pytest.approx((4 * 0.01 + 0.05) / 5)
    # A signal that picks the good session beats simply holding; one that does not, trails.
    ((good,), _) = study.trades_for(con, signal((days[2], "SPY")), horizon=1, entry="close")
    assert good.ret == pytest.approx(0.05)
    assert good.excess == pytest.approx(0.05 - drift)
    ((plain,), _) = study.trades_for(con, signal((days[0], "SPY")), horizon=1, entry="close")
    assert plain.excess == pytest.approx(0.01 - drift)
    ((short,), _) = study.trades_for(
        con, signal((days[2], "SPY", "short")), horizon=1, entry="close"
    )
    assert short.excess == pytest.approx(-(0.05 - drift))


def test_signals_without_prices_are_counted_not_dropped_silently(market_data):
    days = market_data
    sql = signal((days[-1], "AAA"), (days[2], "NOPE"), (days[2], "DJI"), (days[2], "AAA"))
    trades, incomplete = study.trades_for(market.connect(), sql, horizon=2)
    # The last day has no next session, NOPE does not exist, and DJI is an index.
    assert [t.symbol for t in trades] == ["AAA"]
    assert incomplete == 3


def test_duplicate_signals_count_once(market_data):
    days = market_data
    sql = signal((days[2], "AAA"), (days[2], "aaa"), (days[2], "AAA"))
    trades, _ = study.trades_for(market.connect(), sql, horizon=1)
    assert len(trades) == 1


def test_trades_held_across_a_suspected_split_are_left_out_and_counted(var):
    days = trading_days(8)
    rows = [("AMEX", "SPY", d, 100.0, 100.0) for d in days]
    # AAA appears to halve at session 5: an unlisted 2-for-1, not a loss.
    rows += [
        ("NYSE", "AAA", d, 100.0 if i < 4 else 50.0, 100.0 if i < 4 else 50.0)
        for i, d in enumerate(days)
    ]
    write_prices(var, rows, gaps=[("AAA", days[4])])
    con = market.connect()
    sql = " UNION ALL ".join(signal((d, "AAA")) for d in (days[1], days[2], days[3], days[4]))
    trades, incomplete = study.trades_for(con, sql, horizon=2)
    # Entering sessions 3 and 4 would hold across session 5. Entering at 5's own open, or
    # later, starts after the jump and is unaffected.
    assert [t.entry_date for t in trades] == [days[2], days[4], days[5]]
    assert [round(t.ret, 6) for t in trades] == [0.0, 0.0, 0.0]
    assert incomplete == 1
    result = study.run(con, sql, horizon=2)
    assert result["trades_left_out_for_gaps"] == 1
    assert result["signals_not_completed"] == 0
    assert any("suspected unlisted split" in flag for flag in result["flags"])
    assert not any("unadjusted splits" in flag for flag in result["flags"])


# ------------------------------------------------------------------- bad queries


@pytest.mark.parametrize(
    ("sql", "message"),
    [
        ("", "empty"),
        ("SELECT 1 AS x", "date and symbol"),
        ("SELECT * FROM nowhere", "signal query failed"),
        ("DROP TABLE calendar", "one SELECT"),
        ("COPY (SELECT 1) TO '/tmp/x.csv'", "one SELECT"),
        ("SELECT date, 'AAA' AS symbol FROM calendar; DROP TABLE calendar", "one SELECT"),
        # Closing the wrapper's parenthesis to smuggle statements in behind it.
        (
            "SELECT DATE '2024-01-02' AS date, 'AAA' AS symbol); CREATE OR REPLACE VIEW tradeable "
            "AS SELECT * REPLACE (close * 10 AS close) FROM prices; "
            "SELECT * FROM (SELECT unnest(['date', 'symbol']) AS date, 'x' AS symbol",
            "could not parse",
        ),
        ("SELECT date, 'AAA' AS symbol, 'sideways' AS side FROM calendar", "long' or 'short"),
        ("SELECT * FROM read_csv('/etc/passwd')", "signal query failed"),
    ],
)
def test_bad_signal_queries_are_rejected(market_data, sql, message):
    with pytest.raises(study.StudyError, match=message):
        study.trades_for(market.connect(), sql, horizon=1)


@pytest.mark.parametrize(("horizon", "entry"), [(0, "next_open"), (253, "next_open"), (1, "noon")])
def test_bad_parameters_are_rejected(market_data, horizon, entry):
    with pytest.raises(study.StudyError):
        study.trades_for(market.connect(), signal((market_data[0], "AAA")), horizon, entry)


# ----------------------------------------------------------------------- sandbox


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM read_csv('/etc/passwd')",
        "COPY (SELECT 1) TO '/tmp/gobrrr-should-not-exist.csv'",
        "ATTACH '/tmp/gobrrr-should-not-exist.db' AS x",
        "SET enable_external_access = true",
        "INSTALL httpfs",
    ],
)
def test_queries_cannot_touch_the_filesystem_or_settings(market_data, sql):
    con = market.connect()
    with pytest.raises(Exception, match="(?i)permission|cannot change|disabled"):
        con.execute(sql)
    # The built data is still readable afterwards.
    assert con.execute("SELECT count(*) FROM prices").fetchall()[0][0] > 0


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT 1; SELECT 2",
        "CREATE OR REPLACE VIEW prices AS SELECT 1",
        "COPY (SELECT 1 AS x) TO '{prices}' (FORMAT parquet, USE_TMP_FILE false)",
        "COPY (SELECT 1 a, 2 b) TO '{prices}' (FORMAT parquet, PARTITION_BY (a), OVERWRITE)",
        "EXPLAIN ANALYZE SELECT 1",
        "SELECT * FROM query('COPY (SELECT 1) TO ''{prices}'' (USE_TMP_FILE false)')",
        "",
    ],
)
def test_query_runs_one_select_and_nothing_else(market_data, var, sql):
    before = var.prices.read_bytes()
    with pytest.raises((market.QueryError, duckdb.Error)):
        market.query(sql.format(prices=var.prices))
    assert var.prices.read_bytes() == before


def test_a_stacked_signal_query_cannot_fabricate_a_result(market_data):
    days = market_data
    honest = signal((days[2], "AAA"))
    rigged = (
        f"{honest}); CREATE OR REPLACE VIEW tradeable AS SELECT * REPLACE "
        "(CASE WHEN date > DATE '2024-01-04' THEN close * 10 ELSE close END AS close) "
        "FROM prices; SELECT * FROM (SELECT unnest(['date', 'symbol']) AS date, 'x' AS symbol"
    )
    con = market.connect()
    with pytest.raises(study.StudyError):
        study.trades_for(con, rigged, horizon=2)
    ((trade,), _) = study.trades_for(con, honest, horizon=2)
    assert trade.exit_price == 15.5  # the view was not replaced


def test_signal_query_may_end_with_a_comment_or_semicolon(market_data):
    days = market_data
    for suffix in (";", " -- trailing note", ";\n"):
        trades, _ = study.trades_for(market.connect(), signal((days[2], "AAA")) + suffix, horizon=1)
        assert len(trades) == 1


def test_queries_cannot_read_the_state_database_file(market_data, var):
    db.connect()
    with pytest.raises(Exception, match="(?i)permission"):
        market.connect().execute(f"SELECT * FROM read_blob('{var.state}')")


# -------------------------------------------------------------------- statistics


def trade(day: date, excess: float, ret: float | None = None) -> study.Trade:
    return study.Trade(
        day, "AAA", "long", day, day, 1.0, 1.0, excess if ret is None else ret, excess
    )


def test_summary_statistics():
    days = trading_days(4)
    stats = study.summarize(
        [trade(d, x) for d, x in zip(days, [0.02, 0.04, -0.01, 0.03], strict=True)]
    )
    assert stats["trades"] == stats["dates"] == 4
    assert stats["mean_excess"] == pytest.approx(0.02)
    assert stats["median_excess"] == pytest.approx(0.025)
    assert stats["excess_hit_rate"] == 0.75
    # mean 0.02, sample sd 0.021602, n 4
    assert stats["t_stat"] == pytest.approx(0.02 / (0.0216024689 / 2), rel=1e-6)


def test_t_statistic_treats_same_day_trades_as_one_observation():
    days = trading_days(3)
    spread = [trade(d, x) for d, x in zip(days, [0.01, 0.02, 0.03], strict=True)]
    # A hundred copies of the same day's trade add no independent evidence.
    crowded = spread + [trade(days[2], 0.03)] * 100
    assert study.summarize(crowded)["dates"] == 3
    assert study.summarize(crowded)["t_stat"] == pytest.approx(study.summarize(spread)["t_stat"])


def test_summary_of_nothing_and_of_one_day():
    assert study.summarize([]) == {"trades": 0, "dates": 0}
    assert study.summarize([trade(date(2024, 1, 2), 0.05)])["t_stat"] is None
    flat = [trade(d, 0.01) for d in trading_days(3)]
    assert study.summarize(flat)["t_stat"] is None  # no spread, no t statistic


def stats(mean: float, dates: int = 100, t: float | None = 3.0) -> dict:
    return {"trades": dates, "dates": dates, "mean_excess": mean, "t_stat": t}


@pytest.mark.parametrize(
    ("in_sample", "out_of_sample", "grade"),
    [
        (stats(0.01), stats(0.01), "supported"),
        (stats(0.01), stats(0.01, dates=29), "weak"),
        (stats(0.01), stats(0.01, t=1.9), "weak"),
        (stats(0.01), stats(0.01, t=None), "weak"),
        (stats(0.01), stats(-0.01), "unsupported"),
        (stats(-0.01), stats(0.01), "unsupported"),  # sign flipped: not the same effect
        (stats(-0.01), stats(-0.01, t=-3.0), "unsupported"),  # consistently loses
        (stats(0.01), {"trades": 0, "dates": 0}, "unsupported"),
        ({"trades": 0, "dates": 0}, stats(0.01), "unsupported"),
    ],
)
def test_grading(in_sample, out_of_sample, grade):
    assert study.assess(in_sample, out_of_sample)[0] == grade


def test_only_a_clean_result_has_no_flags():
    assert study.assess(stats(0.01), stats(0.01)) == ("supported", [])
    assert study.assess(stats(0.01), stats(0.01, dates=5, t=1.0))[1] != []


# ---------------------------------------------------------------------- full run


def test_run_splits_at_the_holdout_and_reports_by_year(market_data):
    days = market_data
    con = market.connect()
    assert study.default_holdout_start(con) == days[14]  # 70% of 20 sessions is 14
    sql = " UNION ALL ".join(signal((day, "AAA")) for day in days[:18])
    result = study.run(con, sql, horizon=1)
    # Signals on sessions 1..18 enter on 2..19: 13 before session 15, 5 from it on.
    assert result["in_sample"]["trades"] == 13
    assert result["out_of_sample"]["trades"] == 5
    assert result["all"]["trades"] == 18
    assert list(result["by_year"]) == ["2024"]
    assert result["holdout_start"] == days[14].isoformat()
    assert result["grade"] == "weak"  # positive both sides, but only five days
    assert json.dumps(result)  # JSON ready


def test_run_flags_same_day_entry_and_extreme_returns(var):
    days = trading_days(6)
    rows = [("AMEX", "SPY", d, 100.0, 100.0) for d in days]
    rows += [("NYSE", "AAA", d, 10.0, 10.0 if i < 3 else 100.0) for i, d in enumerate(days)]
    write_prices(var, rows)
    result = study.run(market.connect(), signal((days[1], "AAA")), horizon=2, entry="close")
    assert any("same-day close" in flag for flag in result["flags"])
    assert any("unadjusted splits" in flag for flag in result["flags"])


# ------------------------------------------------------------------ signal views


@pytest.mark.parametrize(
    ("utc", "expected"),
    [
        ("2026-11-27T13:00:00", "2026-11-26"),  # 08:00 New York: before the open
        ("2026-11-27T14:29:00", "2026-11-26"),  # 09:29
        ("2026-11-27T14:30:00", "2026-11-27"),  # 09:30, the open
        ("2026-11-27T22:00:00", "2026-11-27"),  # 17:00, after the close
        ("2026-11-28T03:00:00", "2026-11-27"),  # 22:00 the evening before
        ("2026-07-01T13:29:00", "2026-06-30"),  # summer time: 09:29
        ("2026-07-01T13:30:00", "2026-07-01"),  # summer time: 09:30
    ],
)
def test_known_date(utc, expected):
    assert market.known_date(datetime.fromisoformat(utc).replace(tzinfo=UTC)) == expected


def test_a_premarket_event_can_trade_that_mornings_open(market_data):
    days = market_data
    state = db.connect()
    source_id = sources.add_source(state, "feed", "Feed", "almanac")
    premarket = datetime(days[3].year, days[3].month, days[3].day, 12, 0, tzinfo=UTC)  # 07:00 NY
    midday = datetime(days[3].year, days[3].month, days[3].day, 17, 0, tzinfo=UTC)  # 12:00 NY
    sources.store_events(
        state,
        source_id,
        [
            sources.Event("pre", premarket, "before the open", symbols=["AAA"]),
            sources.Event("mid", midday, "during the session", symbols=["BBB"]),
        ],
    )
    con = market.connect()
    sql = "SELECT known_date AS date, symbol FROM event_symbols"
    trades, _ = study.trades_for(con, sql, horizon=1)
    entries = {t.symbol: t.entry_date for t in trades}
    assert entries == {"AAA": days[3], "BBB": days[4]}
    row = con.execute("SELECT source, symbols, title FROM events WHERE id = 1").fetchone()
    assert row == ("feed", ["AAA"], "before the open")


def test_almanac_and_index_views(market_data):
    con = market.connect()
    assert con.execute("SELECT count(*) FROM almanac").fetchall() == [(20,)]
    row = con.execute("SELECT weekday, is_opex_week FROM almanac WHERE date = '2024-01-19'")
    assert row.fetchone() == ("Friday", True)
    assert con.execute("SELECT DISTINCT symbol FROM indices").fetchall() == [("DJI",)]
    assert ("DJI",) not in con.execute("SELECT DISTINCT symbol FROM tradeable").fetchall()


# ------------------------------------------------------------------- hypotheses


def new_hypothesis(con, **overrides) -> int:
    fields = dict(title="Up after signal", statement="If X then AAA rises", horizon=1)
    return hypotheses.create(con, **{**fields, **overrides})


def test_hypothesis_lifecycle_is_logged(var):
    con = db.connect()
    hid = new_hypothesis(con, origin="human")
    hypotheses.note(con, hid, "agent", "worth a look")
    changed = hypotheses.revise(
        con, hid, "agent", "one day was noise", horizon=5, entry="next_open"
    )
    assert changed == ["horizon"]  # entry was already next_open
    hypotheses.set_status(con, hid, "rejected", "agent", "failed out of sample")
    record = hypotheses.detail(con, hid)
    assert (record["status"], record["horizon"]) == ("rejected", 5)
    assert [(e["author"], e["kind"]) for e in record["log"]] == [
        ("human", "created"),
        ("agent", "note"),
        ("agent", "revision"),
        ("agent", "status"),
    ]
    assert "horizon was 1" in record["log"][2]["text"]
    assert record["log"][3]["text"] == "idea -> rejected: failed out of sample"


def test_hypothesis_validation(var):
    con = db.connect()
    hid = new_hypothesis(con)
    bad_calls = [
        lambda: new_hypothesis(con, title=" "),
        lambda: new_hypothesis(con, horizon=0),
        lambda: new_hypothesis(con, entry="noon"),
        lambda: new_hypothesis(con, origin="robot"),
        lambda: hypotheses.set_status(con, hid, "active", "agent", " "),
        lambda: hypotheses.set_status(con, hid, "winning", "agent", "because"),
        lambda: hypotheses.set_status(con, 99, "active", "agent", "because"),
        lambda: hypotheses.revise(con, hid, "agent", "", horizon=3),
        lambda: hypotheses.revise(con, hid, "agent", "why", status="active"),
        lambda: hypotheses.revise(con, hid, "agent", "why", horizon=999),
        lambda: hypotheses.note(con, hid, "agent", ""),
    ]
    for call in bad_calls:
        with pytest.raises(hypotheses.HypothesisError):
            call()
    assert len(hypotheses.detail(con, hid)["log"]) == 1


def test_studies_are_recorded_and_attempts_counted(market_data):
    days = market_data
    con = db.connect()
    sql = " UNION ALL ".join(signal((day, "AAA")) for day in days[:18])
    hid = new_hypothesis(con, trigger_sql=sql)
    duck = market.connect()

    first = hypotheses.run_study(con, duck, hid)
    assert first["attempt"] == 1
    assert not any("attempt" in flag for flag in first["flags"])
    hypotheses.revise(con, hid, "agent", "try two sessions", horizon=2)
    second = hypotheses.run_study(con, duck, hid)
    assert second["attempt"] == 2
    assert any("attempt 2" in flag for flag in second["flags"])

    record = hypotheses.detail(con, hid)
    assert [s["horizon"] for s in record["studies"]] == [1, 2]
    assert record["studies"][0]["result"]["out_of_sample"]["trades"] == 5
    assert [e["kind"] for e in record["log"]] == ["created", "study", "revision", "study"]
    (listed,) = hypotheses.listing(con)
    assert (listed["studies"], listed["latest_grade"]) == (2, second["grade"])


def test_a_hypothesis_study_cannot_be_run_on_a_different_definition(market_data):
    days = market_data
    con, duck = db.connect(), market.connect()
    own = " UNION ALL ".join(signal((day, "BBB")) for day in days[:18])  # BBB is flat
    flattering = " UNION ALL ".join(signal((day, "AAA")) for day in days[:18])
    hid = new_hypothesis(con, trigger_sql=own)
    overrides = [
        lambda: hypotheses.run_study(con, duck, hid, sql=flattering),
        lambda: hypotheses.run_study(con, duck, hid, horizon=5),
        lambda: hypotheses.run_study(con, duck, hid, entry="close"),
    ]
    for attempt in overrides:
        with pytest.raises(hypotheses.HypothesisError, match="uses its own"):
            attempt()
    assert db.rows(con, "SELECT count(*) AS n FROM studies") == [{"n": 0}]
    # Restating the definition unchanged is fine.
    assert hypotheses.run_study(con, duck, hid, sql=own, horizon=1)["attempt"] == 1


def test_latest_grade_is_for_the_current_definition_only(market_data):
    days = market_data
    con, duck = db.connect(), market.connect()
    sql = " UNION ALL ".join(signal((day, "AAA")) for day in days[:18])
    hid = new_hypothesis(con, trigger_sql=sql)
    hypotheses.run_study(con, duck, hid)
    assert hypotheses.listing(con)[0]["latest_grade"] == "weak"
    hypotheses.revise(con, hid, "agent", "different signal", trigger_sql=signal((days[2], "BBB")))
    # The old grade belonged to the old query. It must not sit beside the new one.
    listed = hypotheses.listing(con)[0]
    assert (listed["latest_grade"], listed["studies"]) == (None, 1)


# -------------------------------------------------------------------- look-ahead


PEEKING = (
    "SELECT date, symbol FROM (SELECT date, symbol, close, "
    "lead(close, 1) OVER (PARTITION BY symbol ORDER BY date) AS tomorrow "
    "FROM tradeable WHERE symbol = 'AAA') WHERE tomorrow > close"
)
HONEST = (
    "SELECT date, symbol FROM (SELECT date, symbol, close, "
    "lag(close, 1) OVER (PARTITION BY symbol ORDER BY date) AS yesterday "
    "FROM tradeable WHERE symbol = 'AAA') WHERE close > yesterday"
)


def test_a_query_that_reads_the_future_is_graded_invalid(market_data):
    result = study.run(market.connect(), PEEKING, horizon=1)
    assert result["grade"] == "invalid"
    assert result["flags"][0].startswith("look-ahead:")
    # The numbers it would otherwise have earned look fine, which is the danger.
    assert result["all"]["mean_return"] > 0


def test_a_query_that_only_looks_back_is_not_flagged(market_data):
    result = study.run(market.connect(), HONEST, horizon=1)
    assert result["grade"] != "invalid"
    assert not any("look-ahead" in flag for flag in result["flags"])
    con = market.connect()
    study.trades_for(con, HONEST, horizon=1)
    changed, sampled = study.lookahead_dates(con, HONEST)
    assert changed == [] and sampled > 0


def test_look_ahead_through_recorded_events_is_caught(market_data):
    days = market_data
    state = db.connect()
    source_id = sources.add_source(state, "feed", "Feed", "almanac")
    noon = [datetime(d.year, d.month, d.day, 17, 0, tzinfo=UTC) for d in days]
    sources.store_events(
        state,
        source_id,
        [sources.Event(str(i), when, "news", symbols=["AAA"]) for i, when in enumerate(noon)],
    )
    con = market.connect()
    honest = "SELECT known_date AS date, symbol FROM event_symbols"
    # Dates a signal by tomorrow's event: it knows about news a day early.
    early = "SELECT known_date - INTERVAL 1 DAY AS date, symbol FROM event_symbols"
    assert study.run(con, honest, horizon=1)["grade"] != "invalid"
    assert study.run(con, early, horizon=1)["grade"] == "invalid"


def _around(var) -> list[str]:
    """The same peeking query, reaching the price table by every route but its bare name."""
    path = str(var.prices)
    half = len(path) // 2
    routes = [
        "main.tradeable",
        '"main".tradeable',
        "main/**/.tradeable",
        "memory.main.tradeable",
        '"memory"."main".tradeable',
        "query_table('tradeable')",
        "query('SELECT * FROM tradeable')",
        f"read_parquet('{path}')",
        f"read_parquet('{path[:half]}' || '{path[half:]}')",
        f"parquet_scan(['{path}'])",
        f"'{path}'",
        "(FROM duckdb_views() SELECT NULL AS date, NULL AS symbol, 1 AS close)",
        "_signals",
        "(SELECT NULL AS date, NULL AS symbol, 1 AS close FROM (SHOW TABLES))",
        "(SELECT NULL AS date, NULL AS symbol, 1 AS close FROM (SUMMARIZE tradeable))",
    ]
    return [PEEKING.replace("FROM tradeable", f"FROM {route}") for route in routes]


def test_ways_around_the_look_ahead_check_are_refused(market_data, var):
    con = market.connect()
    study.run(con, HONEST, horizon=1)  # leaves the working tables a query might reach for
    for sql in _around(var):
        with pytest.raises(study.StudyError, match="bare names"):
            study.run(con, sql, horizon=1)


def test_ordinary_queries_still_pass_the_table_check(market_data):
    con = market.connect()
    shapes = [
        "WITH up AS (SELECT date, symbol FROM tradeable WHERE close > open) SELECT * FROM up",
        "SELECT t.date, t.symbol FROM TRADEABLE t JOIN calendar c USING (date), "
        "unnest([1]) AS u(n), range(1) AS r(k) WHERE c.i > 2",
        'SELECT date, symbol FROM "tradeable" WHERE date IN (SELECT date FROM almanac)',
        "SELECT date, 'AAA' AS symbol FROM generate_series(DATE '2024-01-02', DATE '2024-01-05', "
        "INTERVAL 1 DAY) AS g(date)",
        "SELECT date, symbol FROM tradeable WHERE symbol = 'main.prices read_parquet(x)'",
    ]
    for sql in shapes:
        assert study.tables_read(con, sql) <= {"tradeable", "calendar", "almanac"}
        study.trades_for(con, sql, horizon=1)
    assert study.tables_read(con, shapes[1]) == {"tradeable", "calendar"}


def test_holdout_is_fixed_at_the_first_study(market_data, var):
    days = market_data
    con = db.connect()
    sql = " UNION ALL ".join(signal((day, "AAA")) for day in days[:18])
    hid = new_hypothesis(con, trigger_sql=sql)
    hypotheses.run_study(con, market.connect(), hid)
    assert hypotheses.get(con, hid)["holdout_start"] == days[14].isoformat()

    # More history arrives: the default boundary would move, the hypothesis's must not.
    longer = trading_days(40)
    rows = [("AMEX", "SPY", d, 100.0, 100.0) for d in longer]
    rows += [("NYSE", "AAA", d, 10.0 + i, 10.5 + i) for i, d in enumerate(longer, start=1)]
    write_prices(var, rows)
    duck = market.connect()
    assert study.default_holdout_start(duck) != days[14]
    assert hypotheses.run_study(con, duck, hid)["holdout_start"] == days[14].isoformat()


def test_exploratory_study_needs_a_query_and_horizon(market_data):
    con = db.connect()
    with pytest.raises(hypotheses.HypothesisError, match="nothing to study"):
        hypotheses.run_study(con, market.connect(), new_hypothesis(con))
    with pytest.raises(hypotheses.HypothesisError, match="horizon"):
        hypotheses.run_study(con, market.connect(), sql="SELECT 1")
    result = hypotheses.run_study(
        con, market.connect(), sql=signal((market_data[2], "AAA")), horizon=1
    )
    assert result["attempt"] == 1
    assert db.rows(con, "SELECT hypothesis_id FROM studies") == [{"hypothesis_id": None}]


# ----------------------------------------------------------------------------- cli


def test_cli_hypothesis_and_study_flow(market_data, capsys):
    days = market_data
    sql = " UNION ALL ".join(signal((day, "AAA")) for day in days[:18])
    add = ["hypothesis", "add", "--title", "T", "--statement", "S", "--horizon", "1", "--sql", sql]
    assert cli.main(add) == 0
    assert cli.main(["study", "--hypothesis", "1"]) == 0
    out = capsys.readouterr().out
    assert "WEAK" in out and "out of sample" in out and "flag:" in out
    assert cli.main(["study", "--hypothesis", "1", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["attempt"] == 2
    assert cli.main(["hypothesis", "status", "1", "active", "--reason", "try it"]) == 0
    capsys.readouterr()
    assert cli.main(["hypothesis", "list", "--json"]) == 0
    (listed,) = json.loads(capsys.readouterr().out)
    assert (listed["status"], listed["studies"]) == ("active", 2)
    assert cli.main(["hypothesis", "show", "1"]) == 0
    assert "idea -> active: try it" in capsys.readouterr().out


def test_cli_reports_errors_without_a_traceback(market_data, capsys):
    assert cli.main(["study"]) == 2
    assert cli.main(["study", "--sql", "SELECT 1", "--horizon", "1"]) == 2
    assert cli.main(["study", "--hypothesis", "42"]) == 2
    assert cli.main(["hypothesis", "show", "42"]) == 2
    assert cli.main(["sql", "SELECT * FROM read_csv('/etc/passwd')"]) == 2
    assert cli.main(["sql", "SELECT 1; DROP VIEW prices"]) == 2
    assert capsys.readouterr().err.count("error:") == 6
