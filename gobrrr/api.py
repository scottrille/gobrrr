"""The HTTP API behind the web UI. Local, single user, no accounts.

It listens on the loopback address only. That is not enough on its own: any web page the
owner visits can make their browser send requests to localhost. So every request is held to
two checks before it reaches a handler:

- The Host header must name this machine. That stops DNS rebinding, where a hostile domain
  is re-pointed at 127.0.0.1 so its pages can read our responses.
- Anything that changes state must carry the X-Gobrrr header and JSON. A cross-site form
  cannot set a custom header, and a cross-site fetch that tries triggers a preflight, which
  gets no CORS permission here.

Bodies are size-capped. Errors from the system's own validation go back to the UI as written;
anything unexpected is logged and reported as a fixed message.
"""

from __future__ import annotations

import base64
import binascii
import json
import logging
import threading
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import duckdb
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field
from starlette.types import ASGIApp, Receive, Scope, Send

from gobrrr import agent, book, db, hypotheses, market, settings, sources, study, uploads
from gobrrr.config import ROOT

log = logging.getLogger("gobrrr.api")

MAX_BODY_BYTES = 64 * 1024
# A file travels as base64 inside JSON, so every change still arrives as JSON. Base64 is
# four bytes for every three; the rest is room for the name and the JSON around it.
UPLOAD_PATH = "/api/uploads"
MAX_UPLOAD_BODY_BYTES = uploads.MAX_FILE_BYTES * 4 // 3 + 4096
MUTATION_HEADER = "x-gobrrr"
LOCAL_HOSTS = ("localhost", "127.0.0.1", "[::1]")
WEB_DIST = ROOT / "web" / "dist"
# Which program runs as the agent decides what code executes on this machine. It is the one
# setting that would turn any bug in the web UI into running a program, so the web cannot set it.
CLI_ONLY_SETTINGS = frozenset({"agent.claude_bin"})

DOMAIN_ERRORS = (
    book.BookError,
    hypotheses.HypothesisError,
    study.StudyError,
    sources.SourceError,
    market.QueryError,
    agent.AgentError,
    uploads.UploadError,
    ValueError,
)


class Guard:
    """Rejects requests a browser could be tricked into sending from another site."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope["headers"]}
        if sum(1 for k, _ in scope["headers"] if k.lower() == b"host") != 1:
            await _reject(send, 403, "requests must be addressed to localhost")
            return
        if not _is_local(headers.get("host", "")):
            await _reject(send, 403, "requests must be addressed to localhost")
            return
        if scope["method"] not in ("GET", "HEAD", "OPTIONS"):
            if headers.get(MUTATION_HEADER) != "1":
                await _reject(send, 403, "missing X-Gobrrr header")
                return
            if not headers.get("content-type", "").startswith("application/json"):
                await _reject(send, 415, "send JSON")
                return
            length = headers.get("content-length", "")
            # One route takes a file. Every other body stays small.
            cap = MAX_UPLOAD_BODY_BYTES if scope["path"] == UPLOAD_PATH else MAX_BODY_BYTES
            if not length.isdigit() or int(length) > cap:
                await _reject(send, 413, f"body must be at most {cap} bytes")
                return
        elif scope["method"] == "OPTIONS":
            # No CORS: a preflight is answered without any permission headers.
            await _reject(send, 403, "cross-origin requests are not allowed")
            return

        async def send_with_headers(message: Any) -> None:
            if message["type"] == "http.response.start":
                extra = [
                    (b"x-content-type-options", b"nosniff"),
                    (b"referrer-policy", b"no-referrer"),
                    # The UI loads nothing from anywhere else and runs no inline script.
                    (
                        b"content-security-policy",
                        b"default-src 'self'; style-src 'self' 'unsafe-inline'; "
                        b"img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'; "
                        b"form-action 'none'",
                    ),
                ]
                message = {**message, "headers": [*message.get("headers", []), *extra]}
            await send(message)

        await self.app(scope, receive, send_with_headers)


def _is_local(host: str) -> bool:
    """True if a Host header names this machine, with nothing but a numeric port after it."""
    name, sep, port = host.rpartition(":")
    if not sep or host.endswith("]"):
        return host in LOCAL_HOSTS
    return name in LOCAL_HOSTS and port.isdigit()


async def _reject(send: Send, status: int, message: str) -> None:
    body = json.dumps({"error": message}).encode()
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [(b"content-type", b"application/json")],
        }
    )
    await send({"type": "http.response.body", "body": body})


# ---------------------------------------------------------------------- request bodies


class Text(BaseModel):
    text: str = Field(min_length=1, max_length=8000)


class ChatMessage(BaseModel):
    text: str = Field(default="", max_length=8000)
    uploads: list[int] = Field(default_factory=list, max_length=10)


class NewUpload(BaseModel):
    name: str = Field(min_length=1, max_length=400)
    # The file's bytes, base64 encoded.
    data: str = Field(min_length=1, max_length=MAX_UPLOAD_BODY_BYTES)


class DateColumn(BaseModel):
    # Empty means the table has no date column.
    column: str = Field(default="", max_length=80)
    reason: str = Field(min_length=1, max_length=500)


class StatusChange(BaseModel):
    status: str = Field(max_length=20)
    reason: str = Field(default="", max_length=2000)


class NewHypothesis(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    statement: str = Field(min_length=1, max_length=4000)
    horizon: int = Field(ge=1, le=study.MAX_HORIZON)
    entry: str = Field(default="next_open", max_length=20)
    trigger_sql: str = Field(default="", max_length=20000)


class NewBet(BaseModel):
    hypothesis_id: int = Field(ge=1, le=2**31)
    symbol: str = Field(min_length=1, max_length=12)
    side: str = Field(max_length=10)
    reason: str = Field(min_length=1, max_length=2000)
    horizon: int | None = Field(default=None, ge=1, le=study.MAX_HORIZON)
    entry: str | None = Field(default=None, max_length=20)
    notional: float = Field(default=book.DEFAULT_NOTIONAL, gt=0, le=book.MAX_NOTIONAL)


class Reason(BaseModel):
    reason: str = Field(min_length=1, max_length=2000)


class NewSource(BaseModel):
    slug: str = Field(min_length=2, max_length=63)
    name: str = Field(min_length=1, max_length=200)
    kind: str = Field(max_length=20)
    config: dict[str, Any] = Field(default_factory=dict)
    interval_minutes: int = Field(default=60, ge=1, le=60 * 24 * 7)
    rationale: str = Field(default="", max_length=2000)


class Resolution(BaseModel):
    status: str = Field(default="done", pattern="^(done|declined)$")
    note: str = Field(default="", max_length=2000)


class SettingChange(BaseModel):
    key: str = Field(max_length=60)
    value: str = Field(max_length=200)


def _id(value: int) -> int:
    """Path ids are range-checked before they reach SQLite."""
    if not 1 <= value <= 2**31:
        raise ValueError("no such id")
    return value


# ------------------------------------------------------------------------------- app


def create_app(spawn: Callable[[Callable[[], Any]], None] | None = None) -> FastAPI:
    """Build the app. `spawn` runs a function in the background (tests pass a direct call)."""
    app = FastAPI(title="gobrrr", docs_url=None, redoc_url=None, openapi_url=None)
    spawn = spawn or (lambda fn: threading.Thread(target=fn, daemon=True).start())

    @app.exception_handler(Exception)
    async def unexpected(request: Request, exc: Exception) -> JSONResponse:
        log.exception("unhandled error on %s %s", request.method, request.url.path)
        return JSONResponse({"error": "something went wrong; see the server log"}, 500)

    for error in DOMAIN_ERRORS:

        @app.exception_handler(error)
        async def refused(request: Request, exc: Exception) -> JSONResponse:
            return JSONResponse({"error": str(exc)[:1000]}, 400)

    def duck(state: bool = False) -> duckdb.DuckDBPyConnection:
        try:
            return market.connect(state=state)
        except RuntimeError as exc:
            raise ValueError(str(exc)) from None

    def market_ready() -> bool:
        try:
            market.connect(state=False).close()
        except RuntimeError:
            return False
        return True

    # ------------------------------------------------------------------ overview

    @app.get("/api/overview")
    def overview() -> dict[str, Any]:
        state = db.connect()
        since = db.to_iso(datetime.now(UTC) - timedelta(hours=24))
        result: dict[str, Any] = {
            "now": db.now(),
            "market": None,
            "book": None,
            "hypotheses": [],
            "sources": {
                row["status"]: row["n"]
                for row in state.execute(
                    "SELECT status, count(*) AS n FROM sources GROUP BY status"
                )
            },
            "events_24h": state.execute(
                "SELECT count(*) FROM events WHERE fetched_at >= ?", (since,)
            ).fetchone()[0],
            "events_total": state.execute("SELECT count(*) FROM events").fetchone()[0],
            "requests": db.rows(
                state, "SELECT * FROM human_requests WHERE status = 'open' ORDER BY id"
            ),
            "journal": db.rows(state, "SELECT * FROM journal ORDER BY id DESC LIMIT 5"),
            "jobs": db.rows(state, "SELECT * FROM job_log ORDER BY id DESC LIMIT 12"),
            "agent": _agent_state(state),
        }
        if not market_ready():
            backtests = _backtests(state)
            result["hypotheses"] = [
                {**row, "backtest": backtests.get(row["id"])} for row in hypotheses.listing(state)
            ]
            return result
        con = duck()
        try:
            days = con.execute("SELECT min(date), max(date), count(*) FROM calendar").fetchone()
            final = market.final_through()
            result["market"] = {
                "first_day": str(days[0]) if days else None,
                "latest_day": str(days[1]) if days else None,
                "final_day": str(final) if final else None,
                "trading_days": days[2] if days else 0,
                "universe": con.execute("SELECT count(*) FROM universe").fetchall()[0][0],
            }
            result["book"] = book.summary(state, con)
            cards = {card["id"]: card for card in book.scorecard(state, con)}
        finally:
            con.close()
        backtests = _backtests(state)
        for row in hypotheses.listing(state):
            row["backtest"] = backtests.get(row["id"])
            row.update(
                {k: cards[row["id"]][k] for k in ("forward", "open", "pending", "closed")}
                | {
                    "realized_pnl": cards[row["id"]]["realized_pnl"],
                    "unrealized_pnl": cards[row["id"]]["unrealized_pnl"],
                }
            )
            result["hypotheses"].append(row)
        return result

    def _backtests(state) -> dict[int, dict[str, Any]]:
        """Results of each hypothesis's latest study of its current definition, for the
        evidence strip: the whole history, and its earlier and later parts."""
        found: dict[int, dict[str, Any]] = {}
        for row in db.rows(
            state,
            "SELECT s.hypothesis_id, s.result FROM studies s JOIN hypotheses h "
            "ON h.id = s.hypothesis_id AND s.signal_sql = h.trigger_sql "
            "AND s.horizon = h.horizon AND s.entry = h.entry ORDER BY s.id",
        ):
            found[row["hypothesis_id"]] = {
                "all": row["result"]["all"],
                "in_sample": row["result"]["in_sample"],
                "out_of_sample": row["result"]["out_of_sample"],
            }
        return found

    def _agent_state(state) -> dict[str, Any]:
        running = db.rows(
            state, "SELECT id, kind, started_at FROM agent_runs WHERE status = 'running'"
        )
        return {
            "enabled": bool(settings.get(state, "agent.enabled")),
            "cycle_minutes": settings.get(state, "agent.cycle_minutes"),
            "running": running[0] if running else None,
            "last_run": (
                db.rows(state, "SELECT * FROM agent_runs ORDER BY id DESC LIMIT 1") or [None]
            )[0],
        }

    # ---------------------------------------------------------------- hypotheses

    @app.get("/api/hypotheses/{hypothesis_id}")
    def hypothesis(hypothesis_id: int) -> dict[str, Any]:
        state = db.connect()
        record = hypotheses.detail(state, _id(hypothesis_id))
        record["bets"], record["forward"] = [], None
        if market_ready():
            con = duck()
            try:
                record["bets"] = [
                    b for b in book.positions(state, con) if b["hypothesis_id"] == hypothesis_id
                ]
                record["forward"] = next(
                    c["forward"] for c in book.scorecard(state, con) if c["id"] == hypothesis_id
                )
            finally:
                con.close()
        return record

    @app.post("/api/hypotheses")
    def add_hypothesis(body: NewHypothesis) -> dict[str, Any]:
        hypothesis_id = hypotheses.create(
            db.connect(),
            body.title,
            body.statement,
            body.horizon,
            body.entry,
            body.trigger_sql or None,
            origin="human",
        )
        return {"id": hypothesis_id}

    @app.post("/api/hypotheses/{hypothesis_id}/status")
    def hypothesis_status(hypothesis_id: int, body: StatusChange) -> dict[str, Any]:
        hypotheses.set_status(db.connect(), _id(hypothesis_id), body.status, "human", body.reason)
        return {"ok": True}

    @app.post("/api/hypotheses/{hypothesis_id}/note")
    def hypothesis_note(hypothesis_id: int, body: Text) -> dict[str, Any]:
        hypotheses.note(db.connect(), _id(hypothesis_id), "human", body.text)
        return {"ok": True}

    @app.post("/api/hypotheses/{hypothesis_id}/study")
    def hypothesis_study(hypothesis_id: int) -> dict[str, Any]:
        con = duck(state=True)
        try:
            return hypotheses.run_study(db.connect(), con, _id(hypothesis_id))
        finally:
            con.close()

    # --------------------------------------------------------------------- book

    @app.get("/api/bets")
    def bets(status: str = "", limit: int = 200) -> dict[str, Any]:
        if status and status not in ("pending", "open", "closed", "cancelled"):
            raise ValueError("unknown status")
        if not market_ready():
            return {"bets": []}
        con = duck()
        try:
            rows = book.positions(db.connect(), con, status or None)
        finally:
            con.close()
        return {"bets": rows[: max(1, min(limit, 1000))]}

    @app.post("/api/bets")
    def place_bet(body: NewBet) -> dict[str, Any]:
        con = duck()
        try:
            bet_id = book.place(
                db.connect(),
                con,
                body.hypothesis_id,
                body.symbol,
                body.side,
                body.reason,
                origin="human",
                horizon=body.horizon,
                entry=body.entry,
                notional=body.notional,
            )
        finally:
            con.close()
        return {"id": bet_id}

    @app.post("/api/bets/{bet_id}/close")
    def close_bet(bet_id: int, body: Reason) -> dict[str, Any]:
        outcome = book.request_close(db.connect(), _id(bet_id), body.reason, author="human")
        return {"outcome": outcome}

    # ------------------------------------------------------------------ signals

    @app.get("/api/sources")
    def list_sources() -> dict[str, Any]:
        rows = db.rows(
            db.connect(),
            "SELECT s.*, (SELECT count(*) FROM events e WHERE e.source_id = s.id) AS events, "
            "(SELECT max(occurred_at) FROM events e WHERE e.source_id = s.id) AS latest_event "
            "FROM sources s ORDER BY s.id",
        )
        return {"sources": rows, "kinds": sorted(sources.FETCHERS)}

    @app.post("/api/sources")
    def add_source(body: NewSource) -> dict[str, Any]:
        state = db.connect()
        if state.execute("SELECT 1 FROM sources WHERE slug = ?", (body.slug,)).fetchone():
            raise ValueError(f"a source named {body.slug} already exists")
        source_id = sources.add_source(
            state,
            body.slug,
            body.name,
            body.kind,
            body.config,
            body.interval_minutes,
            origin="human",
            rationale=body.rationale,
        )
        return {"id": source_id}

    @app.post("/api/sources/{slug}/status")
    def source_status(slug: str, body: StatusChange) -> dict[str, Any]:
        sources.set_status(db.connect(), slug[:63], body.status)
        return {"ok": True}

    @app.post("/api/sources/{slug}/run")
    def source_run(slug: str) -> dict[str, Any]:
        (result,) = sources.run_due(db.connect(), slugs=[slug[:63]])
        return {"ok": result.ok, "seen": result.seen, "new": result.new, "error": result.error}

    @app.get("/api/events")
    def events(
        source: str = "", symbol: str = "", q: str = "", before: int = 0, limit: int = 60
    ) -> dict[str, Any]:
        where, params = ["1 = 1"], []
        if source:
            where.append("s.slug = ?")
            params.append(source[:63])
        if symbol:
            where.append("EXISTS (SELECT 1 FROM json_each(e.symbols) WHERE value = ?)")
            params.append(symbol[:12].upper())
        if q:
            where.append("(e.title LIKE ? OR e.body LIKE ?)")
            params += [f"%{q[:100]}%"] * 2
        if before > 0:
            where.append("e.id < ?")
            params.append(min(before, 2**62))
        rows = db.rows(
            db.connect(),
            "SELECT e.id, s.slug AS source, s.name AS source_name, e.occurred_at, e.title, "
            "e.body, e.url, e.symbols, e.data FROM events e JOIN sources s ON s.id = e.source_id "
            f"WHERE {' AND '.join(where)} ORDER BY e.id DESC LIMIT ?",
            *params,
            max(1, min(limit, 200)),
        )
        return {"events": rows}

    # ------------------------------------------------------------------- market

    @app.get("/api/symbols/{symbol}")
    def symbol_prices(symbol: str, days: int = 250) -> dict[str, Any]:
        con = duck()
        try:
            name = con.execute(
                "SELECT name, exchange FROM universe WHERE symbol = ?", [symbol[:12].upper()]
            ).fetchone()
            rows = con.execute(
                "SELECT date, open, high, low, close, volume FROM tradeable WHERE symbol = ? "
                "ORDER BY date DESC LIMIT ?",
                [symbol[:12].upper(), max(1, min(days, 2600))],
            ).fetchall()
        finally:
            con.close()
        if not rows:
            raise ValueError(f"no prices for {symbol[:12].upper()}")
        return {
            "symbol": symbol[:12].upper(),
            "name": name[0] if name else None,
            "exchange": name[1] if name else None,
            "bars": [
                {
                    "date": str(r[0]),
                    "open": r[1],
                    "high": r[2],
                    "low": r[3],
                    "close": r[4],
                    "volume": r[5],
                }
                for r in reversed(rows)
            ],
        }

    # -------------------------------------------------------------------- owner

    @app.post("/api/requests/{request_id}/resolve")
    def resolve_request(request_id: int, body: Resolution) -> dict[str, Any]:
        changed = (
            db.connect()
            .execute(
                "UPDATE human_requests SET status = ?, resolution = ?, resolved_at = ? "
                "WHERE id = ? AND status = 'open'",
                (body.status, body.note, db.now(), _id(request_id)),
            )
            .rowcount
        )
        if not changed:
            raise ValueError("no such open request")
        return {"ok": True}

    @app.get("/api/settings")
    def get_settings() -> dict[str, Any]:
        state = db.connect()
        return {
            "settings": [
                {"key": key, "value": settings.get(state, key), "default": default}
                for key, default in settings.DEFAULTS.items()
                if key not in CLI_ONLY_SETTINGS
            ]
        }

    @app.post("/api/settings")
    def set_setting(body: SettingChange) -> dict[str, Any]:
        if body.key in CLI_ONLY_SETTINGS:
            raise ValueError(f"{body.key} can only be changed with `brrr config`")
        value = settings.parse(body.key, body.value)
        db.set_setting(db.connect(), body.key, value)
        return {"key": body.key, "value": value}

    # -------------------------------------------------------------------- agent

    @app.get("/api/agent")
    def agent_view(after: int = 0) -> dict[str, Any]:
        state = db.connect()
        return {
            **_agent_state(state),
            "messages": _with_files(
                state,
                db.rows(
                    state,
                    "SELECT * FROM (SELECT * FROM messages WHERE id > ? ORDER BY id DESC "
                    "LIMIT 200) ORDER BY id",
                    max(0, min(after, 2**62)),
                ),
            ),
            "runs": db.rows(
                state,
                "SELECT id, kind, status, started_at, finished_at, turns, tool_calls, cost_usd, "
                "error FROM agent_runs ORDER BY id DESC LIMIT 20",
            ),
            "journal": db.rows(state, "SELECT * FROM journal ORDER BY id DESC LIMIT 20"),
            "activity": list(ACTIVITY),
        }

    def _busy(state) -> None:
        if state.execute("SELECT 1 FROM agent_runs WHERE status = 'running'").fetchone():
            raise agent.AgentError("the agent is busy with another run; try again when it is done")

    @app.post("/api/agent/chat")
    def agent_chat(body: ChatMessage) -> dict[str, Any]:
        state = db.connect()
        _busy(state)
        attached = [_id(upload_id) for upload_id in body.uploads]
        for upload_id in attached:
            uploads.detail(state, upload_id)  # refuse an id that does not exist
        if not body.text.strip() and not attached:
            raise agent.AgentError("the message is empty")
        ACTIVITY.clear()
        spawn(
            lambda: _quietly(
                lambda: agent.chat(body.text, on_event=_note_activity, attached=attached)
            )
        )
        return {"started": True}

    # ------------------------------------------------------------------ uploads

    @app.get(UPLOAD_PATH)
    def upload_list() -> dict[str, Any]:
        return {"uploads": uploads.listing(db.connect())}

    @app.post("/api/upload-tables/{table}/date")
    def upload_date(table: str, body: DateColumn) -> dict[str, Any]:
        return uploads.set_date_column(
            db.connect(), table[:80], body.column.strip() or None, body.reason, author="human"
        )

    @app.post(UPLOAD_PATH)
    def upload_add(body: NewUpload) -> dict[str, Any]:
        try:
            data = base64.b64decode(body.data, validate=True)
        except (binascii.Error, ValueError):
            raise uploads.UploadError("the file did not arrive intact; try again") from None
        return uploads.store(body.name, data)

    @app.post("/api/agent/cycle")
    def agent_cycle() -> dict[str, Any]:
        _busy(db.connect())
        ACTIVITY.clear()
        spawn(lambda: _quietly(lambda: agent.cycle(on_event=_note_activity)))
        return {"started": True}

    # ----------------------------------------------------------------------- ui

    @app.get("/{path:path}", response_model=None)
    def ui(path: str) -> FileResponse | JSONResponse:
        if path.startswith("api/"):
            return JSONResponse({"error": "not found"}, 404)
        if not WEB_DIST.exists():
            return JSONResponse({"error": "the web UI is not built; run `make web`"}, 404)
        candidate = (WEB_DIST / path).resolve()
        if path and candidate.is_file() and candidate.is_relative_to(WEB_DIST.resolve()):
            return FileResponse(candidate)
        return FileResponse(WEB_DIST / "index.html")

    app.add_middleware(Guard)
    return app


# What the agent is doing right now, for the UI to show while a run is in progress. Kept in
# memory: it is a live view, and the full transcript of every run is on disk.
def _with_files(state: Any, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Replace each message's upload ids with what the UI shows for them."""
    for message in messages:
        files = []
        for upload_id in message.pop("uploads", None) or []:
            try:
                files.append(uploads.detail(state, int(upload_id)))
            except (uploads.UploadError, TypeError, ValueError):
                continue
        message["files"] = files
    return messages


ACTIVITY: list[dict[str, Any]] = []
MAX_ACTIVITY = 60


def _note_activity(event: dict[str, Any]) -> None:
    if event.get("type") != "assistant":
        return
    for block in (event.get("message") or {}).get("content") or []:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "tool_use":
            name = str(block.get("name", "")).removeprefix("mcp__gobrrr__")
            ACTIVITY.append({"at": db.now(), "kind": "tool", "text": name})
        elif block.get("type") == "text" and str(block.get("text", "")).strip():
            ACTIVITY.append({"at": db.now(), "kind": "text", "text": str(block["text"])[:400]})
    del ACTIVITY[:-MAX_ACTIVITY]


def _quietly(fn: Callable[[], Any]) -> None:
    try:
        fn()
    except Exception:  # noqa: BLE001 - a background run has nowhere to raise to
        log.exception("background agent run failed")


def serve(host: str = "127.0.0.1", port: int = 8377, with_scheduler: bool = True) -> None:
    import uvicorn

    from gobrrr import scheduler

    if host not in ("127.0.0.1", "localhost", "::1"):
        raise ValueError("gobrrr only serves on the loopback address")
    if with_scheduler:
        threading.Thread(target=scheduler.run_forever, daemon=True).start()
    uvicorn.run(create_app(), host=host, port=port, log_level="warning")
