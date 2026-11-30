"""The state database: SQLite in WAL mode, so the server, the scheduler and the agent's CLI
calls can all use it at once.

Schema changes are appended to MIGRATIONS and never edited in place; `user_version` records
how many have been applied.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime
from typing import Any

from gobrrr.config import paths

MIGRATIONS = [
    """
    CREATE TABLE sources (
        id INTEGER PRIMARY KEY,
        slug TEXT NOT NULL UNIQUE,
        name TEXT NOT NULL,
        kind TEXT NOT NULL,
        config TEXT NOT NULL DEFAULT '{}',
        -- active | paused | needs_human | broken
        status TEXT NOT NULL DEFAULT 'active',
        interval_minutes INTEGER NOT NULL DEFAULT 60,
        -- seed | agent | human
        origin TEXT NOT NULL DEFAULT 'seed',
        rationale TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL,
        last_run_at TEXT,
        last_ok_at TEXT,
        last_error TEXT,
        consecutive_failures INTEGER NOT NULL DEFAULT 0
    );

    CREATE TABLE events (
        id INTEGER PRIMARY KEY,
        source_id INTEGER NOT NULL REFERENCES sources(id),
        uid TEXT NOT NULL,
        -- When the thing became public, UTC. A bet may only fill after this.
        occurred_at TEXT NOT NULL,
        -- When this system first saw it, UTC.
        fetched_at TEXT NOT NULL,
        title TEXT NOT NULL,
        body TEXT NOT NULL DEFAULT '',
        url TEXT NOT NULL DEFAULT '',
        symbols TEXT NOT NULL DEFAULT '[]',
        data TEXT NOT NULL DEFAULT '{}',
        UNIQUE (source_id, uid)
    );
    CREATE INDEX events_occurred ON events (occurred_at);
    CREATE INDEX events_source ON events (source_id, occurred_at);

    CREATE TABLE source_runs (
        id INTEGER PRIMARY KEY,
        source_id INTEGER NOT NULL REFERENCES sources(id),
        started_at TEXT NOT NULL,
        ok INTEGER NOT NULL,
        seen INTEGER NOT NULL DEFAULT 0,
        new_events INTEGER NOT NULL DEFAULT 0,
        error TEXT
    );
    CREATE INDEX source_runs_source ON source_runs (source_id, started_at);

    -- Things the agent needs a person to do: an API key, a login, a paid feed.
    CREATE TABLE human_requests (
        id INTEGER PRIMARY KEY,
        title TEXT NOT NULL,
        detail TEXT NOT NULL DEFAULT '',
        source_id INTEGER REFERENCES sources(id),
        -- open | done | declined
        status TEXT NOT NULL DEFAULT 'open',
        created_at TEXT NOT NULL,
        resolved_at TEXT,
        resolution TEXT NOT NULL DEFAULT ''
    );
    """,
    """
    CREATE TABLE hypotheses (
        id INTEGER PRIMARY KEY,
        title TEXT NOT NULL,
        -- "If these signals occur, then this outcome is likely": the claim in words.
        statement TEXT NOT NULL,
        -- idea | active | paused | rejected
        status TEXT NOT NULL DEFAULT 'idea',
        -- agent | human
        origin TEXT NOT NULL DEFAULT 'agent',
        -- Trading sessions a bet is held for.
        horizon INTEGER NOT NULL,
        -- next_open | close
        entry TEXT NOT NULL DEFAULT 'next_open',
        -- Optional query returning (date, symbol[, side]): the signal defined mechanically.
        -- With it, the hypothesis can be backtested and can place its own bets.
        trigger_sql TEXT,
        -- First out-of-sample day. Fixed when first studied and never moved.
        holdout_start TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    );

    -- Everything that happens to a hypothesis, in order. Never edited.
    CREATE TABLE hypothesis_log (
        id INTEGER PRIMARY KEY,
        hypothesis_id INTEGER NOT NULL REFERENCES hypotheses(id),
        at TEXT NOT NULL,
        author TEXT NOT NULL,
        -- created | note | status | revision | study
        kind TEXT NOT NULL,
        text TEXT NOT NULL
    );
    CREATE INDEX hypothesis_log_hypothesis ON hypothesis_log (hypothesis_id, id);

    -- Every backtest ever run, kept so the number of attempts is on the record.
    CREATE TABLE studies (
        id INTEGER PRIMARY KEY,
        hypothesis_id INTEGER REFERENCES hypotheses(id),
        created_at TEXT NOT NULL,
        signal_sql TEXT NOT NULL,
        horizon INTEGER NOT NULL,
        entry TEXT NOT NULL,
        grade TEXT NOT NULL,
        result TEXT NOT NULL
    );
    CREATE INDEX studies_hypothesis ON studies (hypothesis_id, id);
    """,
    """
    -- The simulated book. One row per bet; no real order is ever placed.
    CREATE TABLE bets (
        id INTEGER PRIMARY KEY,
        hypothesis_id INTEGER NOT NULL REFERENCES hypotheses(id),
        symbol TEXT NOT NULL,
        -- long | short
        side TEXT NOT NULL,
        -- Virtual dollars. Fixed per bet so hypotheses can be compared.
        notional REAL NOT NULL,
        -- Trading sessions to hold.
        horizon INTEGER NOT NULL,
        -- next_open | close: which price the bet fills at, the first one after placed_at.
        entry TEXT NOT NULL,
        -- agent | human | trigger
        origin TEXT NOT NULL,
        reason TEXT NOT NULL DEFAULT '',
        event_ids TEXT NOT NULL DEFAULT '[]',
        -- For bets placed by a hypothesis's trigger query: the signal row's date.
        signal_date TEXT,
        -- pending | open | closed | cancelled
        status TEXT NOT NULL DEFAULT 'pending',
        placed_at TEXT NOT NULL,
        entry_date TEXT,
        entry_price REAL,
        bench_entry REAL,
        close_requested_at TEXT,
        exit_date TEXT,
        exit_price REAL,
        bench_exit REAL,
        -- Signed by side: positive means the bet made money.
        ret REAL,
        -- ret minus the benchmark's signed return over the same span.
        excess REAL,
        pnl REAL,
        note TEXT NOT NULL DEFAULT ''
    );
    CREATE INDEX bets_hypothesis ON bets (hypothesis_id, id);
    CREATE INDEX bets_status ON bets (status);
    -- A trigger places at most one bet per signal row, however often it runs.
    CREATE UNIQUE INDEX bets_signal ON bets (hypothesis_id, symbol, side, signal_date)
        WHERE signal_date IS NOT NULL;
    """,
    """
    CREATE TABLE settings (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    );

    -- One row per invocation of the LLM agent.
    CREATE TABLE agent_runs (
        id INTEGER PRIMARY KEY,
        -- cycle | chat
        kind TEXT NOT NULL,
        started_at TEXT NOT NULL,
        finished_at TEXT,
        -- running | ok | error | timeout
        status TEXT NOT NULL DEFAULT 'running',
        pid INTEGER,
        model TEXT NOT NULL DEFAULT '',
        session_id TEXT,
        turns INTEGER,
        cost_usd REAL,
        tool_calls INTEGER NOT NULL DEFAULT 0,
        -- The agent's final message.
        output TEXT NOT NULL DEFAULT '',
        error TEXT NOT NULL DEFAULT ''
    );

    -- What the agent chose to write down about a run, for the owner to read.
    CREATE TABLE journal (
        id INTEGER PRIMARY KEY,
        at TEXT NOT NULL,
        run_id INTEGER REFERENCES agent_runs(id),
        text TEXT NOT NULL
    );

    -- The conversation between the owner and the agent.
    CREATE TABLE messages (
        id INTEGER PRIMARY KEY,
        at TEXT NOT NULL,
        -- human | agent
        role TEXT NOT NULL,
        text TEXT NOT NULL,
        run_id INTEGER REFERENCES agent_runs(id)
    );
    """,
    """
    -- What the scheduler did and when.
    CREATE TABLE job_log (
        id INTEGER PRIMARY KEY,
        at TEXT NOT NULL,
        job TEXT NOT NULL,
        ok INTEGER NOT NULL,
        seconds REAL NOT NULL,
        detail TEXT NOT NULL DEFAULT ''
    );
    CREATE INDEX job_log_job ON job_log (job, id);
    """,
    """
    -- Files the owner handed to the agent. The file itself is kept under its hash.
    CREATE TABLE uploads (
        id INTEGER PRIMARY KEY,
        name TEXT NOT NULL,
        sha256 TEXT NOT NULL UNIQUE,
        size INTEGER NOT NULL,
        -- csv | xlsx | pdf | text | binary
        kind TEXT NOT NULL,
        text_chars INTEGER NOT NULL DEFAULT 0,
        -- why it could not be read, if it could not
        problem TEXT,
        created_at TEXT NOT NULL
    );

    -- A table made from an upload: a CSV, or one sheet of a workbook.
    CREATE TABLE upload_tables (
        id INTEGER PRIMARY KEY,
        upload_id INTEGER NOT NULL REFERENCES uploads(id),
        name TEXT NOT NULL UNIQUE,
        sheet TEXT NOT NULL DEFAULT '',
        columns TEXT NOT NULL,
        row_count INTEGER NOT NULL,
        -- the column that says when each row became known; NULL if none does
        date_column TEXT,
        date_note TEXT
    );

    -- Every change to a table's date column: it decides what a backtest may see.
    CREATE TABLE upload_changes (
        id INTEGER PRIMARY KEY,
        at TEXT NOT NULL,
        table_name TEXT NOT NULL,
        old_value TEXT,
        new_value TEXT,
        note TEXT NOT NULL,
        -- human | agent
        author TEXT NOT NULL
    );

    -- Upload ids attached to a chat message, as a JSON array.
    ALTER TABLE messages ADD COLUMN uploads TEXT NOT NULL DEFAULT '[]';
    """,
]


def get_setting(con: sqlite3.Connection, key: str, default: Any = None) -> Any:
    row = con.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    return json.loads(row["value"]) if row else default


def set_setting(con: sqlite3.Connection, key: str, value: Any) -> None:
    con.execute(
        "INSERT INTO settings (key, value) VALUES (?, ?) "
        "ON CONFLICT (key) DO UPDATE SET value = excluded.value",
        (key, json.dumps(value)),
    )


def now() -> str:
    return to_iso(datetime.now(UTC))


def to_iso(moment: datetime) -> str:
    """UTC, second precision, sortable as text."""
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def connect() -> sqlite3.Connection:
    path = paths().state
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path, timeout=30, isolation_level=None)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode = WAL")
    con.execute("PRAGMA foreign_keys = ON")
    con.execute("PRAGMA busy_timeout = 30000")
    migrate(con)
    return con


def migrate(con: sqlite3.Connection) -> None:
    version = con.execute("PRAGMA user_version").fetchone()[0]
    for index in range(version, len(MIGRATIONS)):
        # executescript commits first, so take the write lock and re-check inside it: two
        # processes starting together must not both apply the same migration.
        con.execute("BEGIN IMMEDIATE")
        try:
            if con.execute("PRAGMA user_version").fetchone()[0] == index:
                for statement in _statements(MIGRATIONS[index]):
                    con.execute(statement)
                con.execute(f"PRAGMA user_version = {index + 1}")
            con.execute("COMMIT")
        except BaseException:
            con.execute("ROLLBACK")
            raise


def _statements(script: str) -> list[str]:
    lines = [line for line in script.splitlines() if not line.strip().startswith("--")]
    return [s.strip() for s in "\n".join(lines).split(";") if s.strip()]


def rows(con: sqlite3.Connection, sql: str, *params: Any) -> list[dict[str, Any]]:
    """Run a query and return plain dicts, with JSON columns decoded."""
    return [decode(row) for row in con.execute(sql, params).fetchall()]


JSON_COLUMNS = {"config", "symbols", "data", "result", "event_ids", "uploads"}


def decode(row: sqlite3.Row) -> dict[str, Any]:
    out = dict(row)
    for key in JSON_COLUMNS & out.keys():
        if isinstance(out[key], str):
            out[key] = json.loads(out[key])
    return out
