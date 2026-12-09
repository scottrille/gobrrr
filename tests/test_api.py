from datetime import UTC, datetime

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from gobrrr import api, book, db, hypotheses, scheduler, sources

JSON = {"X-Gobrrr": "1"}


@pytest.fixture
def client(market_data):
    """The API over the twenty-session fixture, with background work run inline."""
    app = api.create_app(spawn=lambda fn: fn())
    return TestClient(app, base_url="http://localhost", raise_server_exceptions=False)


def post(client: TestClient, path: str, body: dict | None = None):
    return client.post(path, json=body or {}, headers=JSON)


def make_hypothesis(client: TestClient, days, **overrides) -> int:
    rows = " UNION ALL ".join(f"SELECT DATE '{d}' AS date, 'AAA' AS symbol" for d in days[:18])
    body = {"title": "Up", "statement": "If X then AAA rises", "horizon": 1, "trigger_sql": rows}
    return post(client, "/api/hypotheses", {**body, **overrides}).json()["id"]


# ------------------------------------------------------------------------ the guard


@pytest.mark.parametrize(
    "host", ["evil.example", "localhost.evil.example", "127.0.0.1.evil.example", ""]
)
def test_requests_for_another_host_are_refused(client, host):
    """DNS rebinding: a hostile name pointed at 127.0.0.1 must not be served."""
    response = client.get("/api/overview", headers={"Host": host})
    assert response.status_code == 403


@pytest.mark.parametrize(
    "host",
    [
        "localhost:evil.example",
        "localhost:@evil.example",
        "127.0.0.1:80@evil.example",
        "localhost:",
    ],
)
def test_host_port_must_be_a_number(client, host):
    assert client.get("/api/overview", headers={"Host": host}).status_code == 403


def test_two_host_headers_are_refused(client):
    response = client.get(
        "/api/overview", headers=[("Host", "evil.example"), ("Host", "localhost")]
    )
    assert response.status_code == 403


def test_responses_carry_protective_headers(client):
    for path in ("/api/overview", "/api/nope", "/"):
        headers = client.get(path).headers
        assert headers["x-content-type-options"] == "nosniff"
        assert "default-src 'self'" in headers["content-security-policy"]
        assert "frame-ancestors 'none'" in headers["content-security-policy"]


def test_the_agent_program_cannot_be_set_over_http(client):
    """It decides what runs on this machine, so no web page, ours included, may change it."""
    refused = post(client, "/api/settings", {"key": "agent.claude_bin", "value": "/tmp/evil"})
    assert refused.status_code == 400 and "brrr config" in refused.json()["error"]
    assert db.get_setting(db.connect(), "agent.claude_bin") is None
    keys = [s["key"] for s in client.get("/api/settings").json()["settings"]]
    assert "agent.claude_bin" not in keys and "agent.model" in keys


@pytest.mark.parametrize(
    "host", ["localhost", "localhost:8377", "127.0.0.1:8377", "[::1]:8377", "[::1]"]
)
def test_local_hosts_are_served(client, host):
    assert client.get("/api/overview", headers={"Host": host}).status_code == 200


def test_every_mutating_route_needs_the_header_and_json(client):
    """Held over every route, so a new one cannot be added without this protection."""
    routes = [r for r in client.app.routes if isinstance(r, APIRoute)]  # type: ignore[attr-defined]
    mutating = [r for r in routes if set(r.methods or ()) - {"GET", "HEAD", "OPTIONS"}]
    assert len(mutating) >= 12
    for route in mutating:
        path = route.path.replace("{hypothesis_id}", "1").replace("{bet_id}", "1")
        path = path.replace("{request_id}", "1").replace("{slug}", "x")
        for method in route.methods or ():
            bare = client.request(method, path, json={})
            assert bare.status_code == 403, (method, path)
            form = client.request(
                method, path, content="a=1", headers={**JSON, "Content-Type": "text/plain"}
            )
            assert form.status_code == 415, (method, path)


def test_nothing_changes_on_a_refused_request(client):
    refused = client.post("/api/hypotheses", json={"title": "T", "statement": "S", "horizon": 1})
    assert refused.status_code == 403
    assert db.connect().execute("SELECT count(*) FROM hypotheses").fetchone()[0] == 0


def test_bodies_are_capped_at_the_declared_limit(client):
    padding = "x" * (api.MAX_BODY_BYTES - 200)
    under = {"title": "T", "statement": padding[:3900], "horizon": 1}
    assert post(client, "/api/hypotheses", under).status_code == 200
    over = client.post(
        "/api/hypotheses",
        content=b'{"title": "T", "statement": "' + b"x" * api.MAX_BODY_BYTES + b'", "horizon": 1}',
        headers={**JSON, "Content-Type": "application/json"},
    )
    assert over.status_code == 413
    exactly = b'{"pad": "' + b"x" * (api.MAX_BODY_BYTES - 11) + b'"}'
    assert len(exactly) == api.MAX_BODY_BYTES
    at_limit = client.post(
        "/api/hypotheses", content=exactly, headers={**JSON, "Content-Type": "application/json"}
    )
    assert at_limit.status_code == 422  # accepted by the cap, rejected by the schema


def test_no_cross_origin_permission_is_ever_given(client):
    preflight = client.options(
        "/api/hypotheses",
        headers={"Origin": "https://evil.example", "Access-Control-Request-Method": "POST"},
    )
    assert preflight.status_code == 403
    assert "access-control-allow-origin" not in preflight.headers
    plain = client.get("/api/overview", headers={"Origin": "https://evil.example"})
    assert "access-control-allow-origin" not in plain.headers


def test_unexpected_errors_do_not_leak_details(client, monkeypatch):
    def explode(*args, **kwargs):
        raise KeyError("secret internal detail /home/scott/x")

    monkeypatch.setattr(hypotheses, "listing", explode)
    response = client.get("/api/overview")
    assert response.status_code == 500
    assert response.json() == {"error": "something went wrong; see the server log"}


def test_ids_are_range_checked(client):
    for path in ("/api/hypotheses/0", "/api/hypotheses/99999999999999999999"):
        assert client.get(path).status_code in (400, 422)
    assert post(client, "/api/bets/0/close", {"reason": "x"}).status_code == 400
    assert post(client, "/api/requests/4294967296/resolve", {}).status_code == 400


# ------------------------------------------------------------------------ the flows


def test_overview_before_anything_exists(client):
    body = client.get("/api/overview").json()
    assert body["market"]["trading_days"] == 20
    assert body["book"]["closed"] == 0 and body["hypotheses"] == []
    assert body["agent"]["enabled"] is False and body["agent"]["running"] is None


def test_overview_without_market_data(var):
    app = api.create_app(spawn=lambda fn: fn())
    body = TestClient(app, base_url="http://localhost").get("/api/overview").json()
    assert body["market"] is None and body["book"] is None


def test_hypothesis_study_and_bet_flow(client, market_data):
    days = market_data
    hid = make_hypothesis(client, days)
    study = post(client, f"/api/hypotheses/{hid}/study").json()
    assert (study["grade"], study["attempt"]) == ("weak", 1)

    refused = post(
        client, "/api/bets", {"hypothesis_id": hid, "symbol": "AAA", "side": "long", "reason": "r"}
    )
    assert refused.status_code == 400 and "active" in refused.json()["error"]
    assert post(client, f"/api/hypotheses/{hid}/status", {"status": "active"}).status_code == 400
    activate = {"status": "active", "reason": "forward test"}
    assert post(client, f"/api/hypotheses/{hid}/status", activate).status_code == 200
    bet_id = post(
        client, "/api/bets", {"hypothesis_id": hid, "symbol": "aaa", "side": "long", "reason": "r"}
    ).json()["id"]
    assert post(client, f"/api/hypotheses/{hid}/note", {"text": "watching"}).status_code == 200

    detail = client.get(f"/api/hypotheses/{hid}").json()
    assert detail["origin"] == "human"
    assert [b["id"] for b in detail["bets"]] == [bet_id]
    assert detail["bets"][0]["origin"] == "human"
    assert [e["kind"] for e in detail["log"]] == ["created", "study", "status", "note"]
    assert {e["author"] for e in detail["log"]} == {"human", "system"}

    listed = client.get("/api/bets", params={"status": "pending"}).json()["bets"]
    assert [b["symbol"] for b in listed] == ["AAA"]
    assert post(client, f"/api/bets/{bet_id}/close", {"reason": "no"}).json() == {
        "outcome": "cancelled"
    }
    assert client.get("/api/bets", params={"status": "weird"}).status_code == 400

    (card,) = client.get("/api/overview").json()["hypotheses"]
    assert (card["id"], card["status"], card["latest_grade"], card["studies"]) == (
        hid,
        "active",
        "weak",
        1,
    )
    assert card["forward"] == {"trades": 0, "dates": 0}
    assert card["backtest"]["out_of_sample"]["trades"] == 5
    whole = card["backtest"]["all"]
    assert whole["trades"] == card["backtest"]["in_sample"]["trades"] + 5
    assert detail["forward"] == {"trades": 0, "dates": 0}


def test_validation_errors_are_readable(client):
    bad = post(client, "/api/hypotheses", {"title": "T", "statement": "S", "horizon": 0})
    assert bad.status_code == 422
    bad = post(
        client, "/api/hypotheses", {"title": "T", "statement": "S", "horizon": 1, "entry": "noon"}
    )
    assert (bad.status_code, "entry must be" in bad.json()["error"]) == (400, True)
    assert client.get("/api/hypotheses/42").json() == {"error": "no hypothesis #42"}


def test_sources_and_events(client):
    state = db.connect()
    added = post(
        client,
        "/api/sources",
        {"slug": "cal", "name": "Almanac", "kind": "almanac", "rationale": "calendar effects"},
    )
    assert added.status_code == 200
    assert (
        post(client, "/api/sources", {"slug": "cal", "name": "x", "kind": "almanac"}).status_code
        == 400
    )
    local = {"slug": "local", "name": "x", "kind": "rss", "config": {"url": "file:///etc/passwd"}}
    assert post(client, "/api/sources", local).status_code == 400
    ran = post(client, "/api/sources/cal/run").json()
    assert (ran["ok"], ran["new"]) == (True, 1)
    assert post(client, "/api/sources/cal/status", {"status": "paused"}).status_code == 200
    assert post(client, "/api/sources/nope/status", {"status": "paused"}).status_code == 400
    listing = client.get("/api/sources").json()
    (source,) = listing["sources"]
    assert (source["origin"], source["status"], source["events"]) == ("human", "paused", 1)
    assert "rss" in listing["kinds"]

    source_id = sources.add_source(state, "news", "News", "almanac")
    stamp = datetime(2024, 1, 2, tzinfo=UTC)
    sources.store_events(
        state,
        source_id,
        [
            sources.Event("a", stamp, "Tesla recall", body="brakes", symbols=["TSLA"]),
            sources.Event("b", stamp, "Apple launch", symbols=["AAPL"]),
        ],
    )

    def titles(**params) -> list[str]:
        return [e["title"] for e in client.get("/api/events", params=params).json()["events"]]

    assert titles(source="news") == ["Apple launch", "Tesla recall"]
    assert titles(symbol="tsla") == ["Tesla recall"]
    assert titles(q="brakes") == ["Tesla recall"]
    assert titles(source="news", limit=1) == ["Apple launch"]
    newest = client.get("/api/events", params={"source": "news"}).json()["events"][0]["id"]
    assert titles(source="news", before=newest) == ["Tesla recall"]
    assert titles(q="' OR 1=1 --") == []


def test_symbol_prices(client):
    body = client.get("/api/symbols/aaa", params={"days": 3}).json()
    assert (body["symbol"], body["name"], len(body["bars"])) == ("AAA", "AAA", 3)
    assert body["bars"][-1]["close"] == 30.5
    assert [bar["date"] for bar in body["bars"]] == sorted(bar["date"] for bar in body["bars"])
    assert client.get("/api/symbols/NOPE").status_code == 400


def test_requests_and_settings(client):
    state = db.connect()
    state.execute(
        "INSERT INTO human_requests (title, detail, created_at) VALUES ('Key', 'd', ?)", (db.now(),)
    )
    assert len(client.get("/api/overview").json()["requests"]) == 1
    assert (
        post(client, "/api/requests/1/resolve", {"status": "done", "note": "added"}).status_code
        == 200
    )
    assert post(client, "/api/requests/1/resolve", {}).status_code == 400  # already resolved
    assert post(client, "/api/requests/1/resolve", {"status": "maybe"}).status_code == 422
    assert client.get("/api/overview").json()["requests"] == []

    assert post(client, "/api/settings", {"key": "agent.enabled", "value": "true"}).json() == {
        "key": "agent.enabled",
        "value": True,
    }
    assert (
        post(client, "/api/settings", {"key": "agent.enabled", "value": "yes"}).status_code == 400
    )
    assert post(client, "/api/settings", {"key": "nope", "value": "1"}).status_code == 400
    for bad in ("inf", "nan", "0", "-5"):
        change = {"key": "agent.timeout_minutes", "value": bad}
        assert post(client, "/api/settings", change).status_code == 400
    values = {s["key"]: s["value"] for s in client.get("/api/settings").json()["settings"]}
    assert values["agent.enabled"] is True and values["agent.cycle_minutes"] == 120


def test_chat_and_cycle_run_the_agent(client, fake_claude):
    api.ACTIVITY.clear()
    assert post(client, "/api/agent/chat", {"text": "What is new?"}).json() == {"started": True}
    view = client.get("/api/agent").json()
    assert [(m["role"], m["text"]) for m in view["messages"]] == [
        ("human", "What is new?"),
        ("agent", "All done."),
    ]
    assert [a["text"] for a in view["activity"]] == ["status", "thinking", "WebSearch"]
    assert view["runs"][0]["status"] == "ok" and view["running"] is None
    assert client.get("/api/agent", params={"after": 1}).json()["messages"][0]["role"] == "agent"
    assert post(client, "/api/agent/chat", {"text": " "}).status_code == 400
    assert post(client, "/api/agent/cycle").json() == {"started": True}
    assert [r["kind"] for r in client.get("/api/agent").json()["runs"]] == ["cycle", "chat"]


def test_a_second_agent_run_is_refused_while_one_is_live(client, fake_claude):
    import os

    db.connect().execute(
        "INSERT INTO agent_runs (kind, started_at, pid) VALUES ('cycle', ?, ?)",
        (db.now(), os.getpid()),
    )
    response = post(client, "/api/agent/chat", {"text": "hello"})
    assert response.status_code == 400 and "busy" in response.json()["error"]
    assert client.get("/api/agent").json()["running"]["kind"] == "cycle"


# ----------------------------------------------------------------------------- ui


def test_ui_files_are_served_and_cannot_escape_the_build_folder(client, tmp_path, monkeypatch):
    dist = tmp_path / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text("<html>app</html>")
    (dist / "assets" / "app.js").write_text("console.log(1)")
    (tmp_path / "secret.txt").write_text("CANARY")
    monkeypatch.setattr(api, "WEB_DIST", dist)
    assert client.get("/").text == "<html>app</html>"
    assert client.get("/assets/app.js").text == "console.log(1)"
    assert client.get("/hypotheses/3").text == "<html>app</html>"  # client-side route
    for path in ("/../secret.txt", "/%2e%2e/secret.txt", "/assets/../../secret.txt"):
        assert "CANARY" not in client.get(path).text
    assert client.get("/api/nope").status_code == 404


def test_ui_not_built_is_a_clear_message(client, tmp_path, monkeypatch):
    monkeypatch.setattr(api, "WEB_DIST", tmp_path / "missing")
    assert "make web" in client.get("/").json()["error"]


def test_only_loopback_is_served(var, monkeypatch):
    # Nothing here may start a real server: if the check under test is ever removed, the
    # test must fail, not bind a port and hang.
    started: list[dict] = []
    monkeypatch.setattr("uvicorn.run", lambda app, **kwargs: started.append(kwargs))
    monkeypatch.setattr(scheduler, "run_forever", lambda: None)
    for host in ("0.0.0.0", "192.168.1.5", "example.com", ""):
        with pytest.raises(ValueError, match="loopback"):
            api.serve(host=host)
    assert started == []
    api.serve(with_scheduler=False)
    assert (started[0]["host"], started[0]["port"]) == ("127.0.0.1", 8377)


def test_book_module_is_used_for_owner_bets(client, market_data):
    hid = make_hypothesis(client, market_data)
    post(client, f"/api/hypotheses/{hid}/status", {"status": "active", "reason": "go"})
    big = {"hypothesis_id": hid, "symbol": "AAA", "side": "long", "reason": "r", "notional": 5e6}
    assert post(client, "/api/bets", big).status_code == 422
    assert book.MAX_NOTIONAL == 1_000_000
