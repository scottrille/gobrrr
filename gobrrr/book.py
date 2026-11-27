"""The simulated book: bets placed on hypotheses, filled and settled from daily prices.

No real order is ever placed. A bet is a row. It exists to answer one question about a
hypothesis: when it said something would happen, did it?

Rules:
- A bet belongs to an active hypothesis and is a fixed number of virtual dollars. There is
  no cash limit, no leverage, no cost model: this is a scorecard, not an exchange.
- A bet fills at the first open, or the first close, that happens after it was placed.
  Never at a price from before the decision was made.
- It is held for a fixed number of trading sessions and exits at a close.
- It is scored on its own return and on its return in excess of SPY over the same span.

Entry and exit arithmetic matches gobrrr.study, so a forward record can be compared with
the backtest that preceded it.
"""

from __future__ import annotations

import json
import sqlite3
import statistics
from dataclasses import dataclass
from datetime import UTC, date, datetime, time
from typing import Any

import duckdb

from gobrrr import almanac, db, hypotheses, market, study
from gobrrr.config import BENCHMARK

DEFAULT_NOTIONAL = 10_000.0
MAX_NOTIONAL = 1_000_000.0
ORIGINS = ("agent", "human", "trigger")
MARKET_CLOSE = time(16, 0)
EARLY_CLOSE = time(13, 0)
# Sessions to wait for a missing price before giving up on it.
STALE_SESSIONS = 5


class BookError(ValueError):
    pass


def open_time(day: date) -> datetime:
    return datetime.combine(day, market.MARKET_OPEN, market.NEW_YORK).astimezone(UTC)


def close_time(day: date) -> datetime:
    """When the day's closing price is set: 16:00 New York, or 13:00 on a half day."""
    at = EARLY_CLOSE if almanac.is_early_close(day) else MARKET_CLOSE
    return datetime.combine(day, at, market.NEW_YORK).astimezone(UTC)


def _moment(text: str) -> datetime:
    return datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)


# ------------------------------------------------------------------------- placing


def place(
    state: sqlite3.Connection,
    duck: duckdb.DuckDBPyConnection,
    hypothesis_id: int,
    symbol: str,
    side: str,
    reason: str,
    origin: str = "agent",
    horizon: int | None = None,
    entry: str | None = None,
    notional: float = DEFAULT_NOTIONAL,
    event_ids: list[int] | None = None,
    signal_date: date | None = None,
    allow_duplicate: bool = False,
    now: datetime | None = None,
) -> int:
    """Record a bet. It is filled later by settle(), at a price that does not exist yet."""
    try:
        hypothesis = hypotheses.get(state, hypothesis_id)
    except hypotheses.HypothesisError as exc:
        raise BookError(str(exc)) from None
    if hypothesis["status"] != "active":
        raise BookError(
            f"hypothesis #{hypothesis_id} is {hypothesis['status']}; bets need an active one"
        )
    symbol = symbol.strip().upper()
    side = side.strip().lower()
    horizon = int(hypothesis["horizon"] if horizon is None else horizon)
    entry = str(entry or hypothesis["entry"])
    if side not in study.SIDES:
        raise BookError("side must be long or short")
    if origin not in ORIGINS:
        raise BookError(f"origin must be one of {', '.join(ORIGINS)}")
    if entry not in study.ENTRIES:
        raise BookError(f"entry must be one of {', '.join(study.ENTRIES)}")
    if not 1 <= horizon <= study.MAX_HORIZON:
        raise BookError(f"horizon must be between 1 and {study.MAX_HORIZON} sessions")
    if not 0 < notional <= MAX_NOTIONAL:
        raise BookError(f"notional must be above 0 and at most {MAX_NOTIONAL:,.0f}")
    if not reason.strip():
        raise BookError("a bet needs a reason")
    event_ids = sorted(set(event_ids or []))
    if event_ids:
        marks = ", ".join("?" for _ in event_ids)
        found = state.execute(
            f"SELECT count(*) FROM events WHERE id IN ({marks})", event_ids
        ).fetchone()[0]
        if found != len(event_ids):
            raise BookError("event_ids must be ids of recorded events")
    if not duck.execute("SELECT 1 FROM universe WHERE symbol = ?", [symbol]).fetchone():
        raise BookError(f"{symbol} is not in the tradeable universe")
    if (
        not allow_duplicate
        and state.execute(
            "SELECT 1 FROM bets WHERE hypothesis_id = ? AND symbol = ? AND side = ? "
            "AND status IN ('pending', 'open')",
            (hypothesis_id, symbol, side),
        ).fetchone()
    ):
        raise BookError(f"hypothesis #{hypothesis_id} already has a live {side} bet on {symbol}")
    try:
        cursor = state.execute(
            "INSERT INTO bets (hypothesis_id, symbol, side, notional, horizon, entry, origin, "
            "reason, event_ids, signal_date, placed_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                hypothesis_id,
                symbol,
                side,
                notional,
                horizon,
                entry,
                origin,
                reason.strip(),
                json.dumps(event_ids),
                signal_date.isoformat() if signal_date else None,
                db.to_iso(now or datetime.now(UTC)),
            ),
        )
    except sqlite3.IntegrityError:
        raise BookError("a bet already exists for that signal") from None
    return int(cursor.lastrowid or 0)


def request_close(
    state: sqlite3.Connection,
    bet_id: int,
    reason: str,
    now: datetime | None = None,
    author: str = "human",
) -> str:
    """Ask for a bet to end early. Returns what happened: 'cancelled' or 'closing'.

    A pending bet is cancelled. An open one exits at the next close. The agent may end its
    own bets and trigger bets, not ones the owner placed.
    """
    rows = db.rows(state, "SELECT * FROM bets WHERE id = ?", bet_id)
    if not rows:
        raise BookError(f"no bet #{bet_id}")
    if not reason.strip():
        raise BookError("closing a bet needs a reason")
    bet = rows[0]
    if author == "agent" and bet["origin"] == "human":
        raise BookError(f"bet #{bet_id} was placed by the owner; only the owner can end it")
    reason = f"{reason.strip()} (by {author})"
    if bet["status"] == "pending":
        state.execute(
            "UPDATE bets SET status = 'cancelled', note = ? WHERE id = ?",
            (f"cancelled before fill: {reason.strip()}", bet_id),
        )
        return "cancelled"
    if bet["status"] != "open":
        raise BookError(f"bet #{bet_id} is already {bet['status']}")
    state.execute(
        "UPDATE bets SET close_requested_at = ?, note = ? WHERE id = ?",
        (db.to_iso(now or datetime.now(UTC)), f"closed early: {reason.strip()}", bet_id),
    )
    return "closing"


# ------------------------------------------------------------------------ settling


@dataclass
class _Prices:
    """Price lookups for one settle run."""

    duck: duckdb.DuckDBPyConnection
    days: list[date]
    final: date

    def bar(self, symbol: str, day: date) -> tuple[float, float] | None:
        row = self.duck.execute(
            "SELECT open, close FROM tradeable WHERE symbol = ? AND date = ?", [symbol, day]
        ).fetchone()
        return (row[0], row[1]) if row and row[1] and row[1] > 0 else None

    def bench(self, day: date) -> tuple[float, float] | None:
        row = self.duck.execute(
            "SELECT open, close FROM prices WHERE exchange = ? AND symbol = ? AND date = ?",
            [*BENCHMARK, day],
        ).fetchone()
        return (row[0], row[1]) if row and row[1] and row[1] > 0 else None

    def first_close_from(self, symbol: str, day: date) -> tuple[date, float] | None:
        row = self.duck.execute(
            "SELECT date, close FROM tradeable WHERE symbol = ? AND date >= ? AND date <= ? "
            "AND close > 0 ORDER BY date LIMIT 1",
            [symbol, day, self.final],
        ).fetchone()
        return (row[0], row[1]) if row else None

    def last_close_before(self, symbol: str, day: date) -> tuple[date, float] | None:
        row = self.duck.execute(
            "SELECT date, close FROM tradeable WHERE symbol = ? AND date < ? AND close > 0 "
            "ORDER BY date DESC LIMIT 1",
            [symbol, day],
        ).fetchone()
        return (row[0], row[1]) if row else None

    def gap_between(self, symbol: str, after: date, through: date) -> date | None:
        """The first suspected unlisted split after `after` and on or before `through`."""
        row = self.duck.execute(
            "SELECT min(date) FROM gaps WHERE symbol = ? AND date > ? AND date <= ?",
            [symbol, after, through],
        ).fetchone()
        return row[0] if row else None

    def sessions_after(self, day: date) -> int:
        return sum(1 for d in self.days if d > day)


def _prices(duck: duckdb.DuckDBPyConnection) -> _Prices:
    days = [row[0] for row in duck.execute("SELECT date FROM calendar ORDER BY date").fetchall()]
    if not days:
        raise BookError("the trading calendar is empty")
    return _Prices(duck, days, market.final_through() or days[-1])


def fill_day(bet: dict[str, Any], prices: _Prices) -> date | None:
    """The session a pending bet fills on, or None if that session has not happened yet."""
    placed = _moment(bet["placed_at"])
    if bet["entry"] == "next_open":
        return next((d for d in prices.days if open_time(d) > placed), None)
    return next((d for d in prices.days if close_time(d) > placed and d <= prices.final), None)


def _fill(state: sqlite3.Connection, bet: dict[str, Any], prices: _Prices) -> str:
    day = fill_day(bet, prices)
    if day is None:
        return "waiting"
    bar, bench = prices.bar(bet["symbol"], day), prices.bench(day)
    index = 0 if bet["entry"] == "next_open" else 1
    if not bar or not bench or not bar[index] or bar[index] <= 0 or not bench[index]:
        if prices.sessions_after(day) >= STALE_SESSIONS:
            state.execute(
                "UPDATE bets SET status = 'cancelled', note = ? WHERE id = ?",
                (f"no price for {bet['symbol']} from {day} onward", bet["id"]),
            )
            return "cancelled"
        return "waiting"
    state.execute(
        "UPDATE bets SET status = 'open', entry_date = ?, entry_price = ?, bench_entry = ? "
        "WHERE id = ?",
        (day.isoformat(), bar[index], bench[index], bet["id"]),
    )
    return "filled"


def exit_due(bet: dict[str, Any], prices: _Prices) -> date | None:
    """The session an open bet is due to exit on, or None if it has not arrived yet."""
    entered = prices.days.index(date.fromisoformat(bet["entry_date"]))
    due = entered + bet["horizon"] - (1 if bet["entry"] == "next_open" else 0)
    if bet["close_requested_at"]:
        asked = _moment(bet["close_requested_at"])
        early = next(
            (i for i, d in enumerate(prices.days) if i >= entered and close_time(d) > asked), None
        )
        if early is not None:
            due = min(due, early)
    return prices.days[due] if due < len(prices.days) else None


def _exit(state: sqlite3.Connection, bet: dict[str, Any], prices: _Prices) -> str:
    due = exit_due(bet, prices)
    if due is None or due > prices.final:
        return "waiting"
    note = bet["note"]
    found = prices.first_close_from(bet["symbol"], due)
    if found is None:
        if prices.sessions_after(due) < STALE_SESSIONS:
            return "waiting"
        # Halted or delisted. Exit at the last price there was, and say so.
        found = prices.last_close_before(bet["symbol"], due)
        if found is None:
            return "waiting"
        note = (note + "; " if note else "") + f"no price on {due}: exited at the last close"
    exit_date, exit_price = found
    bench = prices.bench(exit_date)
    if not bench:
        return "waiting"
    entered = date.fromisoformat(bet["entry_date"])
    gap = prices.gap_between(bet["symbol"], entered, exit_date)
    if gap:
        # The share count appears to have changed while the bet was held. Its return cannot
        # be computed honestly, so the bet is voided rather than scored.
        state.execute(
            "UPDATE bets SET status = 'cancelled', note = ? WHERE id = ?",
            (
                (note + "; " if note else "")
                + f"void: suspected unlisted split on {gap} during the holding period",
                bet["id"],
            ),
        )
        return "cancelled"
    # Read the entry price again from today's data. A split listed after the bet was placed
    # rescales all earlier prices, and the stored entry price would then be in old shares.
    entry_bar = prices.bar(bet["symbol"], entered)
    entry_price = (
        entry_bar[0 if bet["entry"] == "next_open" else 1] if entry_bar else bet["entry_price"]
    ) or bet["entry_price"]
    sign = 1.0 if bet["side"] == "long" else -1.0
    raw = exit_price / entry_price - 1
    bench_ret = bench[1] / bet["bench_entry"] - 1
    if bet["symbol"] == BENCHMARK[1]:
        # A bet on the benchmark is measured against its average drift, as in study.
        bench_ret = study.benchmark_drift(prices.duck, bet["horizon"], bet["entry"])
    state.execute(
        "UPDATE bets SET status = 'closed', entry_price = ?, exit_date = ?, exit_price = ?, "
        "bench_exit = ?, ret = ?, excess = ?, pnl = ?, note = ? WHERE id = ?",
        (
            entry_price,
            exit_date.isoformat(),
            exit_price,
            bench[1],
            sign * raw,
            sign * (raw - bench_ret),
            sign * raw * bet["notional"],
            note,
            bet["id"],
        ),
    )
    return "closed"


def settle(state: sqlite3.Connection, duck: duckdb.DuckDBPyConnection) -> dict[str, int]:
    """Fill pending bets and close due ones against the prices now on disk.

    Safe to run at any time and any number of times: each bet only ever moves forward.
    """
    prices = _prices(duck)
    counts = {"filled": 0, "closed": 0, "cancelled": 0}
    for bet in db.rows(state, "SELECT * FROM bets WHERE status = 'pending' ORDER BY id"):
        outcome = _fill(state, bet, prices)
        if outcome in counts:
            counts[outcome] += 1
    # A bet filled above may already be due (a one-session hold on a finished day).
    for bet in db.rows(state, "SELECT * FROM bets WHERE status = 'open' ORDER BY id"):
        outcome = _exit(state, bet, prices)
        if outcome in counts:
            counts[outcome] += 1
    return counts


# ------------------------------------------------------------------------ triggers


def _still_enterable(signal_day: date, entry: str, prices: _Prices, now: datetime) -> bool:
    """Would a bet placed now enter where the backtest says this signal enters?"""
    if entry == "next_open":
        following = next((d for d in prices.days if d > signal_day), None)
        return following is None or open_time(following) > now
    session = next((d for d in prices.days if d >= signal_day), None)
    return session is None or close_time(session) > now


def run_triggers(
    state: sqlite3.Connection, duck: duckdb.DuckDBPyConnection, now: datetime | None = None
) -> dict[str, int]:
    """Place bets for active hypotheses whose trigger query has just fired.

    A signal row is acted on only while the entry the backtest assumed is still ahead. One
    seen too late is counted as missed, never entered late: a late entry would be a
    different strategy from the one that was tested.
    """
    now = now or datetime.now(UTC)
    prices = _prices(duck)
    recent = prices.days[-(STALE_SESSIONS + 1) :][0]
    counts = {"placed": 0, "missed": 0, "skipped": 0, "errors": 0}
    for hypothesis in hypotheses.listing(state, "active"):
        if not hypothesis["trigger_sql"]:
            continue
        try:
            trades_sql = market.single_select(hypothesis["trigger_sql"])
            rows = duck.execute(
                f"SELECT * FROM (\n{trades_sql}\n) WHERE CAST(date AS DATE) >= ?", [recent]
            ).fetchall()
            names = [d[0].lower() for d in duck.description or []]
        except (duckdb.Error, market.QueryError) as exc:
            counts["errors"] += 1
            hypotheses.log(
                state, hypothesis["id"], "system", "note", f"trigger failed: {exc}"[:500]
            )
            continue
        for row in rows:
            record = dict(zip(names, row, strict=True))
            signal_day = record["date"] if isinstance(record["date"], date) else None
            if isinstance(record["date"], datetime):
                signal_day = record["date"].date()
            if signal_day is None or not record.get("symbol"):
                counts["skipped"] += 1
                continue
            symbol, side = str(record["symbol"]).upper(), str(record.get("side") or "long").lower()
            if state.execute(
                "SELECT 1 FROM bets WHERE hypothesis_id = ? AND symbol = ? AND side = ? "
                "AND signal_date = ?",
                (hypothesis["id"], symbol, side, signal_day.isoformat()),
            ).fetchone():
                continue
            if not _still_enterable(signal_day, hypothesis["entry"], prices, now):
                counts["missed"] += 1
                continue
            try:
                place(
                    state,
                    duck,
                    hypothesis["id"],
                    symbol,
                    side,
                    reason=f"trigger fired for {signal_day}",
                    origin="trigger",
                    signal_date=signal_day,
                    allow_duplicate=True,
                    now=now,
                )
                counts["placed"] += 1
            except BookError:
                counts["skipped"] += 1
    return counts


# ------------------------------------------------------------------------- scoring


def positions(
    state: sqlite3.Connection, duck: duckdb.DuckDBPyConnection, status: str | None = None
) -> list[dict[str, Any]]:
    """Bets, newest first. Open ones are marked to the latest close."""
    where, params = "", []
    if status:
        where, params = "WHERE b.status = ?", [status]
    bets = db.rows(
        state,
        "SELECT b.*, h.title AS hypothesis FROM bets b JOIN hypotheses h ON h.id = b.hypothesis_id "
        f"{where} ORDER BY b.id DESC",
        *params,
    )
    for bet in bets:
        if bet["status"] != "open":
            continue
        last = duck.execute(
            "SELECT date, close FROM tradeable WHERE symbol = ? AND close > 0 "
            "ORDER BY date DESC LIMIT 1",
            [bet["symbol"]],
        ).fetchone()
        # The entry price as today's data has it, in case a split has rescaled history.
        entry_now = duck.execute(
            f"SELECT {'open' if bet['entry'] == 'next_open' else 'close'} FROM tradeable "
            "WHERE symbol = ? AND date = ?",
            [bet["symbol"], bet["entry_date"]],
        ).fetchone()
        entry_price = (entry_now[0] if entry_now else None) or bet["entry_price"]
        if last:
            sign = 1.0 if bet["side"] == "long" else -1.0
            bet["mark_date"] = last[0].isoformat()
            bet["mark_price"] = last[1]
            bet["unrealized_ret"] = sign * (last[1] / entry_price - 1)
            bet["unrealized_pnl"] = bet["unrealized_ret"] * bet["notional"]
    return bets


def scorecard(state: sqlite3.Connection, duck: duckdb.DuckDBPyConnection) -> list[dict[str, Any]]:
    """Each hypothesis's forward record: what its bets actually did."""
    live = positions(state, duck)
    cards = []
    for hypothesis in hypotheses.listing(state):
        bets = [b for b in live if b["hypothesis_id"] == hypothesis["id"]]
        closed = [b for b in bets if b["status"] == "closed"]
        trades = [
            study.Trade(
                date=date.fromisoformat(b["entry_date"]),
                symbol=b["symbol"],
                side=b["side"],
                entry_date=date.fromisoformat(b["entry_date"]),
                exit_date=date.fromisoformat(b["exit_date"]),
                entry_price=b["entry_price"],
                exit_price=b["exit_price"],
                ret=b["ret"],
                excess=b["excess"],
            )
            for b in closed
        ]
        cards.append(
            {
                "id": hypothesis["id"],
                "title": hypothesis["title"],
                "status": hypothesis["status"],
                "latest_grade": hypothesis["latest_grade"],
                "pending": sum(b["status"] == "pending" for b in bets),
                "open": sum(b["status"] == "open" for b in bets),
                "closed": len(closed),
                "realized_pnl": sum(b["pnl"] for b in closed),
                "unrealized_pnl": sum(b.get("unrealized_pnl", 0.0) for b in bets),
                "forward": study.summarize(trades),
            }
        )
    return cards


def summary(state: sqlite3.Connection, duck: duckdb.DuckDBPyConnection) -> dict[str, Any]:
    """The whole book: totals, and realized profit accumulated by exit date."""
    live = positions(state, duck)
    closed = sorted((b for b in live if b["status"] == "closed"), key=lambda b: b["exit_date"])
    curve, running = [], 0.0
    for bet in closed:
        running += bet["pnl"]
        if curve and curve[-1]["date"] == bet["exit_date"]:
            curve[-1]["realized_pnl"] = running
        else:
            curve.append({"date": bet["exit_date"], "realized_pnl": running})
    returns = [b["ret"] for b in closed]
    return {
        "pending": sum(b["status"] == "pending" for b in live),
        "open": sum(b["status"] == "open" for b in live),
        "closed": len(closed),
        "cancelled": sum(b["status"] == "cancelled" for b in live),
        "realized_pnl": running,
        "unrealized_pnl": sum(b.get("unrealized_pnl", 0.0) for b in live),
        "hit_rate": sum(r > 0 for r in returns) / len(returns) if returns else None,
        "mean_return": statistics.fmean(returns) if returns else None,
        "mean_excess": statistics.fmean(b["excess"] for b in closed) if closed else None,
        "curve": curve,
    }
