import json
from datetime import date, datetime, time

import pytest

from gobrrr import book, cli, db, hypotheses, market, study
from tests.conftest import trading_days, write_prices


def ny(day: date, hour: int, minute: int = 0) -> datetime:
    return datetime.combine(day, time(hour, minute), market.NEW_YORK)


def active_hypothesis(state, **overrides) -> int:
    fields = dict(title="H", statement="If X then Y", horizon=2)
    hid = hypotheses.create(state, **{**fields, **overrides})
    hypotheses.set_status(state, hid, "active", "human", "test")
    return hid


@pytest.fixture
def desk(market_data):
    """(state, duck, days, hypothesis id) over the twenty-session fixture."""
    state = db.connect()
    return state, market.connect(), market_data, active_hypothesis(state)


def bet(state, bet_id: int) -> dict:
    return db.rows(state, "SELECT * FROM bets WHERE id = ?", bet_id)[0]


def set_final(var, day: date) -> None:
    var.build_info.write_text(json.dumps({"final_through": day.isoformat()}))


# ------------------------------------------------------------------------ placing


def test_place_validates(desk):
    state, duck, days, hid = desk
    idea = hypotheses.create(state, title="Idea", statement="untested", horizon=1)
    ok = dict(hypothesis_id=hid, symbol="AAA", side="long", reason="because")
    bad = [
        {**ok, "hypothesis_id": idea},  # not active
        {**ok, "hypothesis_id": 99},
        {**ok, "symbol": "NOPE"},
        {**ok, "symbol": "DJI"},  # an index, not tradeable
        {**ok, "side": "sideways"},
        {**ok, "reason": "  "},
        {**ok, "notional": 0},
        {**ok, "notional": 2_000_000},
        {**ok, "horizon": 0},
        {**ok, "entry": "noon"},
        {**ok, "origin": "robot"},
    ]
    for kwargs in bad:
        with pytest.raises(book.BookError):
            book.place(state, duck, **kwargs)
    assert state.execute("SELECT count(*) FROM bets").fetchone()[0] == 0


def test_one_live_bet_per_hypothesis_symbol_and_side(desk):
    state, duck, days, hid = desk
    book.place(state, duck, hid, "aaa", "long", "first", now=ny(days[2], 12))
    with pytest.raises(book.BookError, match="already has a live"):
        book.place(state, duck, hid, "AAA", "long", "again", now=ny(days[2], 13))
    book.place(state, duck, hid, "AAA", "short", "other side", now=ny(days[2], 13))
    book.place(state, duck, hid, "AAA", "long", "on purpose", allow_duplicate=True)


# ------------------------------------------------------------------ fills and exits


def test_next_open_bet_fills_after_placement_and_matches_the_backtest(desk):
    state, duck, days, hid = desk
    bet_id = book.place(state, duck, hid, "AAA", "long", "signal", now=ny(days[2], 12))
    assert book.settle(state, duck) == {"filled": 1, "closed": 1, "cancelled": 0}
    row = bet(state, bet_id)
    # Placed during session 3: in at the open of session 4, out at the close of session 5.
    assert (row["entry_date"], row["entry_price"]) == (days[3].isoformat(), 14.0)
    assert (row["exit_date"], row["exit_price"]) == (days[4].isoformat(), 15.5)
    assert row["ret"] == pytest.approx(15.5 / 14.0 - 1)
    assert row["pnl"] == pytest.approx(10_000 * (15.5 / 14.0 - 1))
    # The same signal run through the backtest gives the same trade.
    sql = f"SELECT DATE '{days[2]}' AS date, 'AAA' AS symbol"
    ((trade,), _) = study.trades_for(duck, sql, horizon=2)
    assert (trade.entry_date, trade.exit_date) == (days[3], days[4])
    assert trade.ret == pytest.approx(row["ret"])


@pytest.mark.parametrize(
    ("hour", "minute", "session"),
    [(8, 0, 3), (9, 29, 3), (9, 30, 4), (12, 0, 4), (17, 0, 4)],
)
def test_next_open_fill_is_the_first_open_strictly_after_placement(desk, hour, minute, session):
    state, duck, days, hid = desk
    bet_id = book.place(state, duck, hid, "AAA", "long", "x", now=ny(days[3], hour, minute))
    book.settle(state, duck)
    assert bet(state, bet_id)["entry_date"] == days[session].isoformat()


@pytest.mark.parametrize(("hour", "session"), [(12, 3), (15, 3), (16, 4), (20, 4)])
def test_close_fill_is_the_first_close_strictly_after_placement(desk, hour, session):
    state, duck, days, hid = desk
    bet_id = book.place(
        state, duck, hid, "AAA", "long", "x", entry="close", horizon=2, now=ny(days[3], hour)
    )
    book.settle(state, duck)
    row = bet(state, bet_id)
    assert row["entry_date"] == days[session].isoformat()
    assert row["entry_price"] == 10.5 + session + 1
    # A close entry holds `horizon` further sessions.
    assert row["exit_date"] == days[session + 2].isoformat()


def test_a_bet_placed_after_the_last_session_waits(desk):
    state, duck, days, hid = desk
    bet_id = book.place(state, duck, hid, "AAA", "long", "x", now=ny(days[-1], 17))
    for _ in range(2):
        assert book.settle(state, duck) == {"filled": 0, "closed": 0, "cancelled": 0}
    assert bet(state, bet_id)["status"] == "pending"


def test_settle_is_idempotent(desk):
    state, duck, days, hid = desk
    bet_id = book.place(state, duck, hid, "AAA", "long", "x", now=ny(days[2], 12))
    book.settle(state, duck)
    before = bet(state, bet_id)
    assert book.settle(state, duck) == {"filled": 0, "closed": 0, "cancelled": 0}
    assert bet(state, bet_id) == before


def test_an_unfinished_day_fills_opens_but_not_closes(desk, var):
    state, duck, days, hid = desk
    # The newest session on disk is still trading: its open is real, its close is not.
    partial, last_final = days[-1], days[-2]
    set_final(var, last_final)
    at_open = book.place(state, duck, hid, "AAA", "long", "x", now=ny(last_final, 17))
    at_close = book.place(state, duck, hid, "BBB", "long", "x", entry="close", now=ny(partial, 10))
    due_today = book.place(state, duck, hid, "AAA", "short", "x", horizon=1, now=ny(last_final, 17))
    assert book.settle(state, duck) == {"filled": 2, "closed": 0, "cancelled": 0}
    assert bet(state, at_open)["entry_date"] == partial.isoformat()
    assert bet(state, at_close)["status"] == "pending"
    assert bet(state, due_today)["status"] == "open"  # due at today's close, which is not final
    # Once the day is final, everything completes.
    set_final(var, partial)
    assert book.settle(state, duck) == {"filled": 1, "closed": 1, "cancelled": 0}
    assert bet(state, at_close)["entry_price"] == 50.0
    assert bet(state, due_today)["exit_date"] == partial.isoformat()


def test_short_bets_and_excess_over_the_benchmark(var):
    days = trading_days(6)
    rows = []
    for i, day in enumerate(days, start=1):
        rows.append(("NYSE", "AAA", day, 100.0, 100.0 + 10 * i))
        rows.append(("AMEX", "SPY", day, 100.0, 100.0 + 2 * i))
    write_prices(var, rows)
    state, duck = db.connect(), market.connect()
    hid = active_hypothesis(state, horizon=1)
    long_id = book.place(state, duck, hid, "AAA", "long", "x", now=ny(days[0], 12))
    short_id = book.place(state, duck, hid, "AAA", "short", "x", now=ny(days[0], 12))
    book.settle(state, duck)
    # Session 2: AAA 100 -> 120, SPY 100 -> 104.
    assert bet(state, long_id)["ret"] == pytest.approx(0.20)
    assert bet(state, long_id)["excess"] == pytest.approx(0.16)
    assert bet(state, long_id)["pnl"] == pytest.approx(2_000)
    assert bet(state, short_id)["ret"] == pytest.approx(-0.20)
    assert bet(state, short_id)["excess"] == pytest.approx(-0.16)
    assert bet(state, short_id)["pnl"] == pytest.approx(-2_000)


def test_a_half_day_close_is_set_at_one_oclock(var):
    # Friday 2026-11-27 is the day after Thanksgiving: the close is fixed at 13:00.
    days = [date(2026, 11, 24), date(2026, 11, 25), date(2026, 11, 27), date(2026, 11, 30)]
    rows = [("AMEX", "SPY", d, 100.0, 100.0) for d in days]
    rows += [("NYSE", "AAA", d, 10.0 + i, 10.5 + i) for i, d in enumerate(days)]
    write_prices(var, rows)
    state, duck = db.connect(), market.connect()
    hid = active_hypothesis(state)
    half_day = days[2]
    before = book.place(state, duck, hid, "AAA", "long", "x", entry="close", now=ny(half_day, 12))
    after = book.place(
        state, duck, hid, "AAA", "short", "x", entry="close", now=ny(half_day, 15, 30)
    )
    book.settle(state, duck)
    assert bet(state, before)["entry_date"] == half_day.isoformat()
    # Placed at 15:30, after the half-day close was already printed: it must wait.
    assert bet(state, after)["entry_date"] == days[3].isoformat()
    assert book.close_time(days[1]).astimezone(market.NEW_YORK).hour == 16


def test_a_bet_on_the_benchmark_matches_the_backtest_measure(var):
    days = trading_days(6)
    closes = [100.0]
    for i in range(1, 6):
        closes.append(closes[-1] * (1.05 if i == 3 else 1.01))
    write_prices(var, [("AMEX", "SPY", d, closes[i], closes[i]) for i, d in enumerate(days)])
    state, duck = db.connect(), market.connect()
    hid = active_hypothesis(state, horizon=1, entry="close")
    bet_id = book.place(state, duck, hid, "SPY", "long", "x", now=ny(days[2], 12))
    book.settle(state, duck)
    sql = f"SELECT DATE '{days[2]}' AS date, 'SPY' AS symbol"
    ((trade,), _) = study.trades_for(duck, sql, horizon=1, entry="close")
    row = bet(state, bet_id)
    assert row["ret"] == pytest.approx(trade.ret) == pytest.approx(0.05)
    assert row["excess"] == pytest.approx(trade.excess)
    assert row["excess"] != 0


# -------------------------------------------------------------------- early close


def test_closing_a_pending_bet_cancels_it(desk):
    state, duck, days, hid = desk
    bet_id = book.place(state, duck, hid, "AAA", "long", "x", now=ny(days[-1], 17))
    assert book.request_close(state, bet_id, "changed my mind") == "cancelled"
    assert book.settle(state, duck)["filled"] == 0
    assert bet(state, bet_id)["status"] == "cancelled"
    with pytest.raises(book.BookError, match="already cancelled"):
        book.request_close(state, bet_id, "again")


def test_closing_an_open_bet_exits_at_the_next_close(desk, var):
    state, duck, days, hid = desk
    set_final(var, days[4])
    bet_id = book.place(state, duck, hid, "AAA", "long", "x", horizon=10, now=ny(days[2], 12))
    book.settle(state, duck)
    assert bet(state, bet_id)["status"] == "open"
    with pytest.raises(book.BookError, match="reason"):
        book.request_close(state, bet_id, " ")
    assert book.request_close(state, bet_id, "thesis broke", now=ny(days[6], 11)) == "closing"
    # The close being asked for has not happened in the data yet.
    assert book.settle(state, duck)["closed"] == 0
    set_final(var, days[-1])
    assert book.settle(state, duck)["closed"] == 1
    row = bet(state, bet_id)
    # Asked during session 7: out at that session's close, not held the full ten.
    assert row["exit_date"] == days[6].isoformat()
    assert "thesis broke (by human)" in row["note"]
    with pytest.raises(book.BookError):
        book.request_close(state, 999, "x")


# ------------------------------------------------------------------ missing prices


def test_missing_prices_cancel_a_fill_or_exit_at_the_last_close(var):
    days = trading_days(20)
    rows = [("AMEX", "SPY", d, 100.0, 100.0) for d in days]
    rows += [("NYSE", "GONE", d, 20.0, 21.0) for d in days[:5]]  # stops trading after session 5
    rows += [("NYSE", "AAA", d, 10.0, 10.0) for d in days]
    write_prices(var, rows)
    state, duck = db.connect(), market.connect()
    hid = active_hypothesis(state, horizon=6)
    held = book.place(state, duck, hid, "GONE", "long", "x", now=ny(days[0], 12))
    never = book.place(state, duck, hid, "GONE", "short", "x", now=ny(days[7], 12))
    assert book.settle(state, duck) == {"filled": 1, "closed": 1, "cancelled": 1}
    row = bet(state, held)
    # Entered session 2 at 20; due at session 7's close, which never came: out at 21.
    assert (row["exit_date"], row["exit_price"]) == (days[4].isoformat(), 21.0)
    assert "last close" in row["note"]
    assert bet(state, never)["status"] == "cancelled"
    assert "no price" in bet(state, never)["note"]


def test_a_missing_price_is_waited_for_before_giving_up(var):
    days = trading_days(8)
    rows = [("AMEX", "SPY", d, 100.0, 100.0) for d in days]
    rows += [("NYSE", "GONE", d, 20.0, 21.0) for d in days[:5]]
    write_prices(var, rows)
    state, duck = db.connect(), market.connect()
    hid = active_hypothesis(state)
    # Would fill on session 6; only two sessions have passed since, fewer than the limit.
    bet_id = book.place(state, duck, hid, "GONE", "long", "x", now=ny(days[4], 17))
    assert book.settle(state, duck) == {"filled": 0, "closed": 0, "cancelled": 0}
    assert bet(state, bet_id)["status"] == "pending"


def test_a_bet_held_across_a_suspected_split_is_voided_not_scored(var):
    days = trading_days(8)
    rows = [("AMEX", "SPY", d, 100.0, 100.0) for d in days]
    rows += [
        ("NYSE", "AAA", d, 100.0 if i < 4 else 50.0, 100.0 if i < 4 else 50.0)
        for i, d in enumerate(days)
    ]
    write_prices(var, rows, gaps=[("AAA", days[4])])
    state, duck = db.connect(), market.connect()
    hid = active_hypothesis(state, horizon=3)
    across = book.place(state, duck, hid, "AAA", "long", "x", now=ny(days[1], 12))
    after = book.place(state, duck, hid, "AAA", "short", "x", now=ny(days[3], 17))
    assert book.settle(state, duck) == {"filled": 2, "closed": 1, "cancelled": 1}
    voided = bet(state, across)
    assert voided["status"] == "cancelled" and voided["pnl"] is None
    assert f"suspected unlisted split on {days[4]}" in voided["note"]
    # Entered at the open of the gap day itself: the jump was before it, so it is scored.
    assert bet(state, after)["status"] == "closed"
    assert bet(state, after)["ret"] == pytest.approx(0.0)
    assert book.summary(state, duck)["realized_pnl"] == pytest.approx(0.0)


def test_a_split_listed_after_entry_does_not_distort_the_return(var):
    days = trading_days(8)
    spy = [("AMEX", "SPY", d, 100.0, 100.0) for d in days]
    before = [("NYSE", "AAA", d, 300.0, 300.0) for d in days[:4]]
    write_prices(var, spy + before)
    state = db.connect()
    hid = active_hypothesis(state, horizon=5)
    bet_id = book.place(state, market.connect(), hid, "AAA", "long", "x", now=ny(days[0], 12))
    book.settle(state, market.connect())
    assert bet(state, bet_id)["entry_price"] == 300.0

    # A 3-for-1 split happens and is listed: the rebuild divides all earlier prices by 3.
    # The stock itself rose 10 percent, from 100 to 110 in new shares.
    after = [("NYSE", "AAA", d, 100.0, 100.0) for d in days[:4]]
    after += [("NYSE", "AAA", d, 110.0, 110.0) for d in days[4:]]
    write_prices(var, spy + after)
    duck = market.connect()
    (open_bet,) = book.positions(state, duck, "open")
    assert open_bet["unrealized_ret"] == pytest.approx(0.10)
    book.settle(state, duck)
    row = bet(state, bet_id)
    assert row["ret"] == pytest.approx(0.10)  # not 110 / 300 - 1
    assert (row["entry_price"], row["exit_price"]) == (100.0, 110.0)


# ----------------------------------------------------------------------- triggers


def trigger_hypothesis(state, days, entry="next_open", symbol="AAA") -> int:
    rows = " UNION ALL ".join(f"SELECT DATE '{d}' AS date, '{symbol}' AS symbol" for d in days)
    return active_hypothesis(state, trigger_sql=rows, entry=entry)


def test_trigger_places_only_signals_whose_entry_is_still_ahead(desk):
    state, duck, days, _ = desk
    hid = trigger_hypothesis(state, days)  # fires every session
    evening = ny(days[-1], 18)
    assert book.run_triggers(state, duck, evening) == {
        "placed": 1,
        "missed": book.STALE_SESSIONS,
        "skipped": 0,
        "errors": 0,
    }
    (placed,) = db.rows(state, "SELECT * FROM bets WHERE hypothesis_id = ?", hid)
    assert (placed["signal_date"], placed["origin"]) == (days[-1].isoformat(), "trigger")
    # Running again places nothing new.
    assert book.run_triggers(state, duck, evening)["placed"] == 0
    assert state.execute("SELECT count(*) FROM bets").fetchone()[0] == 1


def test_a_trigger_bet_enters_where_the_backtest_would(desk):
    state, duck, days, _ = desk
    hid = trigger_hypothesis(state, [days[-3]])
    # Seen the evening of the signal day, before the next open.
    book.run_triggers(state, duck, ny(days[-3], 18))
    book.settle(state, duck)
    (row,) = db.rows(state, "SELECT * FROM bets WHERE hypothesis_id = ?", hid)
    trigger_sql = hypotheses.get(state, hid)["trigger_sql"]
    ((trade,), _) = study.trades_for(duck, trigger_sql, horizon=2)
    assert (row["entry_date"], row["exit_date"]) == (
        trade.entry_date.isoformat(),
        trade.exit_date.isoformat(),
    )
    assert row["ret"] == pytest.approx(trade.ret)


def test_close_entry_trigger_must_be_seen_before_that_close(desk):
    state, duck, days, _ = desk
    hid = trigger_hypothesis(state, [days[-1]], entry="close")
    assert book.run_triggers(state, duck, ny(days[-1], 16, 30))["missed"] == 1
    assert book.run_triggers(state, duck, ny(days[-1], 15, 30))["placed"] == 1
    book.settle(state, duck)
    (row,) = db.rows(state, "SELECT * FROM bets WHERE hypothesis_id = ?", hid)
    assert row["entry_date"] == days[-1].isoformat()


def test_triggers_ignore_inactive_hypotheses_and_survive_bad_queries(desk):
    state, duck, days, _ = desk
    paused = trigger_hypothesis(state, [days[-1]])
    hypotheses.set_status(state, paused, "paused", "human", "test")
    broken = active_hypothesis(state, trigger_sql="SELECT * FROM nowhere")
    stacked = active_hypothesis(
        state, trigger_sql="SELECT 1 AS date, 'AAA' AS symbol; DROP VIEW tradeable"
    )
    unknown = trigger_hypothesis(state, [days[-1]], symbol="NOPE")
    good = trigger_hypothesis(state, [days[-1]], symbol="BBB")
    counts = book.run_triggers(state, duck, ny(days[-1], 18))
    assert counts == {"placed": 1, "missed": 0, "skipped": 1, "errors": 2}
    assert [b["hypothesis_id"] for b in db.rows(state, "SELECT * FROM bets")] == [good]
    for hid in (broken, stacked):
        assert "trigger failed" in hypotheses.detail(state, hid)["log"][-1]["text"]
    assert unknown and duck.execute("SELECT count(*) FROM tradeable").fetchone()


def test_a_trigger_query_cannot_smuggle_in_a_second_statement(desk):
    state, duck, days, _ = desk
    row = f"SELECT DATE '{days[-1]}' AS date, 'BBB' AS symbol"
    # Closes the wrapper's parenthesis, runs a statement of its own, then reopens it.
    rigged = f"{row}) WHERE true; CREATE TABLE smuggled AS SELECT 1 AS x; SELECT * FROM ({row}"
    hid = active_hypothesis(state, trigger_sql=rigged)
    counts = book.run_triggers(state, duck, ny(days[-1], 18))
    assert counts == {"placed": 0, "missed": 0, "skipped": 0, "errors": 1}
    tables = [r[0] for r in duck.execute("SELECT table_name FROM duckdb_tables()").fetchall()]
    assert "smuggled" not in tables
    assert "trigger failed" in hypotheses.detail(state, hid)["log"][-1]["text"]


# ------------------------------------------------------------------------ scoring


def test_scorecard_and_summary(desk, var):
    state, duck, days, hid = desk
    other = active_hypothesis(state, title="Other")
    book.place(state, duck, hid, "AAA", "long", "x", now=ny(days[2], 12))  # +10.71%
    book.place(state, duck, hid, "BBB", "long", "x", now=ny(days[2], 12))  # flat
    book.place(state, duck, hid, "AAA", "short", "x", horizon=30, now=ny(days[9], 12))  # open
    book.place(state, duck, hid, "BBB", "short", "x", now=ny(days[-1], 18))  # pending
    book.settle(state, duck)

    total = book.summary(state, duck)
    assert (total["open"], total["pending"], total["closed"]) == (1, 1, 2)
    gain = 10_000 * (15.5 / 14.0 - 1)
    assert total["realized_pnl"] == pytest.approx(gain)
    assert total["hit_rate"] == 0.5
    assert total["curve"] == [{"date": days[4].isoformat(), "realized_pnl": pytest.approx(gain)}]
    # The open short entered at session 11's open (21.0); AAA last closed at 30.5.
    assert total["unrealized_pnl"] == pytest.approx(-10_000 * (30.5 / 21.0 - 1))

    card, empty = book.scorecard(state, duck)
    assert (card["id"], card["closed"], card["open"], card["pending"]) == (hid, 2, 1, 1)
    assert card["forward"]["trades"] == 2
    assert card["forward"]["dates"] == 1  # both entered the same day: one observation
    assert card["forward"]["mean_return"] == pytest.approx((15.5 / 14.0 - 1) / 2)
    assert (empty["id"], empty["forward"]) == (other, {"trades": 0, "dates": 0})


# ---------------------------------------------------------------------------- cli


def test_cli_bet_flow(market_data, capsys):
    add = ["hypothesis", "add", "--title", "T", "--statement", "S", "--horizon", "2"]
    assert cli.main(add) == 0
    place = ["bet", "place", "--hypothesis", "1", "--symbol", "AAA", "--side", "long"]
    assert cli.main([*place, "--reason", "r"]) == 2  # still an idea
    assert cli.main(["hypothesis", "status", "1", "active", "--reason", "go"]) == 0
    assert cli.main([*place, "--reason", "r"]) == 0
    assert cli.main([*place, "--reason", "r"]) == 2  # duplicate
    assert (
        cli.main(
            [
                "bet",
                "place",
                "--hypothesis",
                "1",
                "--symbol",
                "ZZZ",
                "--side",
                "long",
                "--reason",
                "r",
            ]
        )
        == 2
    )
    capsys.readouterr()
    assert cli.main(["book", "settle", "--triggers"]) == 0
    settled = json.loads(capsys.readouterr().out)
    assert set(settled) == {"triggers", "settled"}
    assert cli.main(["bet", "list", "--json"]) == 0
    (listed,) = json.loads(capsys.readouterr().out)
    assert listed["status"] == "pending"  # placed now, after every session in the fixture
    assert cli.main(["bet", "close", "1", "--reason", "no"]) == 0
    assert cli.main(["bet", "close", "7", "--reason", "no"]) == 2
    assert cli.main(["book", "summary"]) == 0
    assert "1 cancelled" in capsys.readouterr().out
    assert cli.main(["book", "summary", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["summary"]["cancelled"] == 1
