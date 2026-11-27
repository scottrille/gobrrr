"""Hypotheses: claims of the form "if these signals occur, this outcome is likely".

A hypothesis is written down before it is tested, every change to it is logged, and every
backtest run against it is kept. The record is what stops a lucky tenth attempt from
looking like a discovery.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import date
from typing import Any

import duckdb

from gobrrr import db, study

STATUSES = ("idea", "active", "paused", "rejected")
ORIGINS = ("agent", "human")
REVISABLE = ("title", "statement", "horizon", "entry", "trigger_sql")


class HypothesisError(ValueError):
    pass


def _check(horizon: int | None, entry: str | None) -> None:
    if horizon is not None and not 1 <= horizon <= study.MAX_HORIZON:
        raise HypothesisError(f"horizon must be between 1 and {study.MAX_HORIZON} trading days")
    if entry is not None and entry not in study.ENTRIES:
        raise HypothesisError(f"entry must be one of {', '.join(study.ENTRIES)}")


def log(con: sqlite3.Connection, hypothesis_id: int, author: str, kind: str, text: str) -> None:
    con.execute(
        "INSERT INTO hypothesis_log (hypothesis_id, at, author, kind, text) VALUES (?, ?, ?, ?, ?)",
        (hypothesis_id, db.now(), author, kind, text),
    )


def create(
    con: sqlite3.Connection,
    title: str,
    statement: str,
    horizon: int,
    entry: str = "next_open",
    trigger_sql: str | None = None,
    origin: str = "agent",
) -> int:
    if not title.strip() or not statement.strip():
        raise HypothesisError("a hypothesis needs a title and a statement")
    if origin not in ORIGINS:
        raise HypothesisError(f"origin must be one of {', '.join(ORIGINS)}")
    _check(horizon, entry)
    now = db.now()
    cursor = con.execute(
        "INSERT INTO hypotheses (title, statement, origin, horizon, entry, trigger_sql, "
        "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (title.strip(), statement.strip(), origin, horizon, entry, trigger_sql or None, now, now),
    )
    hypothesis_id = int(cursor.lastrowid or 0)
    log(con, hypothesis_id, origin, "created", statement.strip())
    return hypothesis_id


def get(con: sqlite3.Connection, hypothesis_id: int) -> dict[str, Any]:
    found = db.rows(con, "SELECT * FROM hypotheses WHERE id = ?", hypothesis_id)
    if not found:
        raise HypothesisError(f"no hypothesis #{hypothesis_id}")
    return found[0]


def detail(con: sqlite3.Connection, hypothesis_id: int) -> dict[str, Any]:
    """A hypothesis with its full log and every study run against it."""
    record = get(con, hypothesis_id)
    record["log"] = db.rows(
        con,
        "SELECT at, author, kind, text FROM hypothesis_log WHERE hypothesis_id = ? ORDER BY id",
        hypothesis_id,
    )
    record["studies"] = db.rows(
        con, "SELECT * FROM studies WHERE hypothesis_id = ? ORDER BY id", hypothesis_id
    )
    return record


def listing(con: sqlite3.Connection, status: str | None = None) -> list[dict[str, Any]]:
    where, params = "", []
    if status:
        where, params = "WHERE h.status = ?", [status]
    return db.rows(
        con,
        "SELECT h.*, "
        "(SELECT count(*) FROM studies s WHERE s.hypothesis_id = h.id) AS studies, "
        # Only a study of the current definition counts: revising a hypothesis must not
        # leave an earlier definition's grade showing beside it.
        "(SELECT grade FROM studies s WHERE s.hypothesis_id = h.id "
        "AND s.signal_sql = h.trigger_sql AND s.horizon = h.horizon AND s.entry = h.entry "
        "ORDER BY s.id DESC LIMIT 1) "
        f"AS latest_grade FROM hypotheses h {where} ORDER BY h.id",
        *params,
    )


def set_status(
    con: sqlite3.Connection, hypothesis_id: int, status: str, author: str, reason: str
) -> None:
    if status not in STATUSES:
        raise HypothesisError(f"status must be one of {', '.join(STATUSES)}")
    if not reason.strip():
        raise HypothesisError("a status change needs a reason")
    before = get(con, hypothesis_id)["status"]
    con.execute(
        "UPDATE hypotheses SET status = ?, updated_at = ? WHERE id = ?",
        (status, db.now(), hypothesis_id),
    )
    log(con, hypothesis_id, author, "status", f"{before} -> {status}: {reason.strip()}")


def note(con: sqlite3.Connection, hypothesis_id: int, author: str, text: str) -> None:
    get(con, hypothesis_id)
    if not text.strip():
        raise HypothesisError("a note needs text")
    log(con, hypothesis_id, author, "note", text.strip())


def revise(
    con: sqlite3.Connection, hypothesis_id: int, author: str, reason: str, **changes: Any
) -> list[str]:
    """Change a hypothesis's definition. Returns the fields that changed.

    The previous value of every changed field goes into the log, and earlier studies stay
    attached, so a revised hypothesis keeps its history of attempts.
    """
    unknown = set(changes) - set(REVISABLE)
    if unknown:
        raise HypothesisError(f"cannot revise {', '.join(sorted(unknown))}")
    if not reason.strip():
        raise HypothesisError("a revision needs a reason")
    _check(changes.get("horizon"), changes.get("entry"))
    before = get(con, hypothesis_id)
    changed = [key for key, value in changes.items() if value is not None and before[key] != value]
    if not changed:
        return []
    assignments = ", ".join(f"{key} = ?" for key in changed)
    con.execute(
        f"UPDATE hypotheses SET {assignments}, updated_at = ? WHERE id = ?",
        (*(changes[key] for key in changed), db.now(), hypothesis_id),
    )
    was = "; ".join(f"{key} was {before[key]!r}" for key in changed)
    log(con, hypothesis_id, author, "revision", f"{reason.strip()} ({was})")
    return changed


def run_study(
    con: sqlite3.Connection,
    market: duckdb.DuckDBPyConnection,
    hypothesis_id: int | None = None,
    sql: str | None = None,
    horizon: int | None = None,
    entry: str | None = None,
) -> dict[str, Any]:
    """Run a backtest and record it. With a hypothesis, its own definition is the default.

    The holdout boundary of a hypothesis is fixed the first time it is studied.
    """
    record = get(con, hypothesis_id) if hypothesis_id is not None else None
    if record:
        # A study recorded against a hypothesis tests that hypothesis, exactly as defined.
        # Otherwise a good grade for some other query could be filed under its name.
        given = {"signal query": sql, "horizon": horizon, "entry": entry}
        own = {
            "signal query": record["trigger_sql"],
            "horizon": record["horizon"],
            "entry": record["entry"],
        }
        different = [k for k, v in given.items() if v is not None and v != own[k]]
        if different:
            raise HypothesisError(
                f"a study on hypothesis #{hypothesis_id} uses its own {' and '.join(different)}. "
                "Revise the hypothesis first, or run an exploratory study without its id"
            )
        sql, horizon, entry = record["trigger_sql"], record["horizon"], str(record["entry"])
    entry = entry or "next_open"
    if not sql:
        raise HypothesisError("nothing to study: give a signal query, or set the trigger_sql")
    if horizon is None:
        raise HypothesisError("a study needs a horizon")

    holdout = (
        date.fromisoformat(record["holdout_start"]) if record and record["holdout_start"] else None
    )
    result = study.run(market, sql, horizon, entry, holdout)
    earlier = 0
    if record:
        earlier = con.execute(
            "SELECT count(*) FROM studies WHERE hypothesis_id = ?", (hypothesis_id,)
        ).fetchone()[0]
        if not record["holdout_start"]:
            con.execute(
                "UPDATE hypotheses SET holdout_start = ? WHERE id = ?",
                (result["holdout_start"], hypothesis_id),
            )
    result["attempt"] = earlier + 1
    if earlier:
        result["flags"].append(
            f"attempt {earlier + 1} on this hypothesis: every retry raises the odds of a "
            "result that is only chance"
        )
    cursor = con.execute(
        "INSERT INTO studies (hypothesis_id, created_at, signal_sql, horizon, entry, grade, "
        "result) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (hypothesis_id, db.now(), sql, horizon, entry, result["grade"], json.dumps(result)),
    )
    result["study_id"] = cursor.lastrowid
    if record:
        out = result["out_of_sample"]
        summary = (
            f"study #{result['study_id']}: {result['grade']}; out of sample "
            f"{out.get('trades', 0)} trades on {out.get('dates', 0)} days"
        )
        if out.get("trades"):
            summary += f", mean excess {out['mean_excess']:+.2%}"
        log(con, int(hypothesis_id or 0), "system", "study", summary)
    return result
