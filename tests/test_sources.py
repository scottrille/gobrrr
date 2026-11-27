import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from gobrrr import cli, db, sources

NOW = datetime(2026, 11, 27, 18, 0, tzinfo=UTC)

RSS = b"""<?xml version="1.0"?>
<rss version="2.0"><channel><title>t</title>
<item><guid>a1</guid><title>Fed &amp; friends raise rates</title>
  <link>https://example.org/a1</link>
  <description>&lt;p&gt;Rates up. $TSLA and $AAPL fall.&lt;/p&gt;&lt;script&gt;x()&lt;/script&gt;</description>
  <pubDate>Fri, 27 Nov 2026 15:00:00 GMT</pubDate></item>
<item><guid>a2</guid><title>From the future</title>
  <pubDate>Sat, 28 Nov 2026 15:00:00 GMT</pubDate></item>
<item><guid>a3</guid><title></title><description></description></item>
</channel></rss>"""

EDGAR = b"""<?xml version="1.0" encoding="ISO-8859-1" ?>
<feed xmlns="http://www.w3.org/2005/Atom">
<entry><title>4 - Apple Inc. (0000320193) (Issuer)</title>
  <link rel="alternate" type="text/html" href="https://www.sec.gov/x-index.htm"/>
  <summary type="html">&lt;b&gt;Filed:&lt;/b&gt; 2026-11-27 Item 2.02: Results Item 9.01: Exhibits</summary>
  <updated>2026-11-27T12:00:00-05:00</updated>
  <id>urn:tag:sec.gov,2008:accession-number=0000320193-26-000001</id></entry>
<entry><title>4 - COOK TIMOTHY D (0001214156) (Reporting)</title>
  <updated>2026-11-27T12:00:00-05:00</updated>
  <id>urn:tag:sec.gov,2008:accession-number=0000320193-26-000001</id></entry>
<entry><title>424B2 - BARCLAYS BANK PLC (0000312070) (Filer)</title>
  <updated>2026-11-27T12:00:00-05:00</updated>
  <id>urn:tag:sec.gov,2008:accession-number=0000312070-26-000002</id></entry>
<entry><title>4/A - Apple Inc. (0000320193) (Issuer)</title>
  <updated>2026-11-27T12:01:00-05:00</updated>
  <id>urn:tag:sec.gov,2008:accession-number=0000320193-26-000003</id></entry>
</feed>"""

TICKERS = json.dumps({"0": {"cik_str": 320193, "ticker": "AAPL", "title": "Apple Inc."}}).encode()


PUBLIC, PRIVATE = "93.184.216.34", "127.0.0.1"


class RecordingHttp(sources.Http):
    seen: list[httpx.Request]


def http_for(
    routes: dict[str, httpx.Response | bytes], resolve=lambda host: [PUBLIC]
) -> RecordingHttp:
    """An Http served from a dict of URL prefix -> response. Records requests on `.seen`."""
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        # The client connects to a checked address; the name it wanted is in the Host header.
        url = f"{request.url.scheme}://{request.headers['host']}{request.url.raw_path.decode()}"
        for prefix, response in routes.items():
            if url.startswith(prefix):
                if isinstance(response, bytes):
                    return httpx.Response(200, content=response)
                return response
        return httpx.Response(404)

    http = RecordingHttp(transport=httpx.MockTransport(handler), resolve=resolve)
    http.seen = seen
    return http


# ----------------------------------------------------------------------- fetchers


def test_rss_cleans_text_and_extracts_cashtags():
    events = sources.fetch_rss(
        {"url": "https://x.test/feed"}, http_for({"https://x.test": RSS}), NOW
    )
    assert [e.uid for e in events] == ["a1", "a2"]  # the empty item is skipped
    first = events[0]
    assert first.title == "Fed & friends raise rates"
    assert first.body == "Rates up. $TSLA and $AAPL fall."  # script content is dropped
    assert "<" not in first.body
    assert first.symbols == ["AAPL", "TSLA"]
    assert first.occurred_at == datetime(2026, 11, 27, 15, tzinfo=UTC)


def test_feed_times_in_the_future_are_clamped_to_now():
    events = sources.fetch_rss(
        {"url": "https://x.test/feed"}, http_for({"https://x.test": RSS}), NOW
    )
    assert events[1].occurred_at == NOW


def test_rss_rejects_non_feeds():
    with pytest.raises(sources.SourceError, match="not a readable feed"):
        sources.fetch_rss({"url": "https://x.test/"}, http_for({"https://x.test": b"<<<"}), NOW)


def test_edgar_keeps_exact_form_and_maps_tickers(var):
    http = http_for({"https://www.sec.gov/files": TICKERS, "https://www.sec.gov/cgi-bin": EDGAR})
    events = sources.fetch_edgar({"form": "4"}, http, NOW)
    # 424B2 is dropped (EDGAR matches by prefix); the amendment 4/A is kept.
    assert [e.data["form"] for e in events] == ["4", "4", "4/A"]
    issuer, owner, _ = events
    assert issuer.symbols == ["AAPL"] and owner.symbols == []
    assert issuer.data["items"] == ["2.02", "9.01"]
    assert issuer.data["company"] == "Apple Inc."
    # One filing listed for two parties must stay two events.
    assert issuer.uid != owner.uid
    assert issuer.occurred_at == datetime(2026, 11, 27, 17, tzinfo=UTC)


JSON_CONFIG = {
    "url": "https://api.test/quakes",
    "items": "features",
    "uid": "{id}",
    "title": "M{properties.mag} near {properties.place}",
    "link": "{properties.url}",
    "time": "properties.time",
    "time_format": "epoch_ms",
    "data": ["properties.mag", "missing.path"],
}


def test_json_source_maps_fields():
    payload = {
        "features": [
            {
                "id": "q1",
                "properties": {
                    "mag": 5.1,
                    "place": "Chile",
                    "time": 1795802400000,
                    "url": "https://u/q1",
                },
            },
            {"id": "q2", "properties": {"mag": 4.6, "place": "Japan", "time": "not a time"}},
            {"id": "", "properties": {"mag": 4.6, "place": "nowhere", "time": 1795802400000}},
        ]
    }
    http = http_for({"https://api.test": json.dumps(payload).encode()})
    events = sources.fetch_json(JSON_CONFIG, http, NOW)
    assert len(events) == 1  # unparseable time and empty uid are skipped
    event = events[0]
    assert (event.uid, event.title, event.url) == ("q1", "M5.1 near Chile", "https://u/q1")
    assert event.data == {"properties.mag": 5.1, "missing.path": None}
    assert event.occurred_at == datetime.fromtimestamp(1795802400, UTC)


def test_json_snapshot_uid_uses_the_day():
    config = {"url": "https://api.test/m", "uid": "{id}:{_today}", "title": "{q}"}
    http = http_for({"https://api.test": b'[{"id": 7, "q": "Rate cut?"}]'})
    assert sources.fetch_json(config, http, NOW)[0].uid == "7:2026-11-27"


def test_json_source_errors():
    with pytest.raises(sources.SourceError, match="not JSON"):
        sources.fetch_json(JSON_CONFIG, http_for({"https://api.test": b"<html>"}), NOW)
    with pytest.raises(sources.SourceError, match="no list"):
        sources.fetch_json(JSON_CONFIG, http_for({"https://api.test": b'{"features": 3}'}), NOW)


@pytest.mark.parametrize("template", ["{a[0]}", "{a!r}", "{a:>99999}", "{a.__class__[x]}"])
def test_templates_allow_only_plain_paths(template):
    with pytest.raises(sources.SourceError, match="unsupported template"):
        sources.render(template, {"a": "x"}, {})


def test_template_dotted_path_is_a_lookup_not_attribute_access():
    assert sources.render("{a.__class__}", {"a": "x"}, {}) == ""
    assert sources.render("{a.b} {missing}!", {"a": {"b": 1}}, {}) == "1 !"


def test_almanac_source_emits_one_event_for_the_day():
    (event,) = sources.fetch_almanac({}, http_for({}), NOW)
    assert event.uid == "2026-11-27"
    assert event.data["weekday"] == "Friday"


# --------------------------------------------------------------------------- http


def by_name(table: dict[str, list[str]]):
    return lambda host: table.get(host, [])


def test_http_refuses_private_hosts_and_bad_urls():
    names = {"ok.test": [PUBLIC], "intranet.test": ["10.0.0.8"], "mixed.test": [PUBLIC, PRIVATE]}
    http = http_for({"http": b"x"}, resolve=by_name(names))
    assert http.get("https://ok.test/") == b"x"
    refused = [
        "http://intranet.test/",
        "http://mixed.test/",  # one private answer among public ones is enough to refuse
        "http://unresolvable.test/",
        "http://127.0.0.1/",
        "http://user:pw@ok.test/",
    ]
    for url in refused:
        with pytest.raises(sources.SourceError, match="non-public host|credentials"):
            http.get(url)
    for url in ("file:///etc/passwd", "ftp://ok.test/", "/etc/passwd", "http://"):
        with pytest.raises(sources.SourceError, match="http or https|valid URL"):
            http.get(url)
    assert len(http.seen) == 1  # nothing was sent for any refused URL


def test_http_connects_to_the_address_it_checked():
    """DNS rebinding: a name that resolves public when checked and local when connected."""
    answers = iter([[PUBLIC], [PRIVATE], [PRIVATE]])
    http = http_for({"https://rebind.test": b"x"}, resolve=lambda host: next(answers))
    assert http.get("https://rebind.test/admin?x=1", headers={"X-Token": "t"}) == b"x"
    (request,) = http.seen
    # The request went to the checked address, with the name kept for Host and TLS.
    assert request.url.host == PUBLIC
    assert request.headers["host"] == "rebind.test"
    assert request.extensions["sni_hostname"] == "rebind.test"
    # The name was resolved exactly once: there was no second lookup to poison.
    assert next(answers) == [PRIVATE]


def test_http_prefers_ipv4_and_falls_back_across_checked_addresses(monkeypatch):
    monkeypatch.setattr(
        sources.socket,
        "getaddrinfo",
        lambda host, port: [(0, 0, 0, "", ("2606:4700::1", 0)), (0, 0, 0, "", ("8.8.4.4", 0))],
    )
    assert sources.resolve_host("dual.test") == ["8.8.4.4", "2606:4700::1"]

    attempts = []

    def handler(request: httpx.Request) -> httpx.Response:
        attempts.append(request.url.host)
        if request.url.host == "8.8.4.4":
            raise httpx.ConnectError("no route")
        return httpx.Response(200, content=b"ok")

    http = sources.Http(transport=httpx.MockTransport(handler))
    assert http.get("https://dual.test/") == b"ok"
    assert attempts == ["8.8.4.4", "2606:4700::1"]

    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route")

    with pytest.raises(sources.SourceError, match="ConnectError fetching dual.test"):
        sources.Http(transport=httpx.MockTransport(refuse)).get("https://dual.test/")


def test_http_checks_every_redirect_hop():
    names = {"ok.test": [PUBLIC], "other.test": [PUBLIC], "internal.test": ["169.254.169.254"]}
    routes = {
        "https://ok.test/a": httpx.Response(302, headers={"Location": "/b"}),
        "https://ok.test/b": httpx.Response(301, headers={"Location": "https://other.test/c"}),
        "https://other.test/c": b"done",
        "https://ok.test/evil": httpx.Response(302, headers={"Location": "http://internal.test/"}),
        "https://ok.test/loop": httpx.Response(302, headers={"Location": "/loop"}),
    }
    http = http_for(routes, resolve=by_name(names))
    assert http.get("https://ok.test/a", headers={"X-Token": "t"}) == b"done"
    first, second, third = http.seen
    assert (first.headers.get("x-token"), second.headers.get("x-token")) == ("t", "t")
    assert "x-token" not in third.headers  # not passed on to a different host
    with pytest.raises(sources.SourceError, match="non-public host"):
        http.get("https://ok.test/evil")
    with pytest.raises(sources.SourceError, match="too many redirects"):
        http.get("https://ok.test/loop")


@pytest.mark.parametrize(
    ("address", "public"),
    [
        ("127.0.0.1", False),
        ("10.0.0.8", False),
        ("169.254.169.254", False),
        ("::1", False),
        ("::ffff:127.0.0.1", False),
        ("not an address", False),
        ("8.8.8.8", True),
    ],
)
def test_public_address_check(address, public):
    assert sources._is_public(address) is public


def test_literal_addresses_resolve_without_dns():
    assert sources.resolve_host("127.0.0.1") == ["127.0.0.1"]
    assert sources.resolve_host("2130706433") == ["127.0.0.1"]  # decimal form of loopback


class _Stream:
    def __init__(self, address: str) -> None:
        self.address = address

    def get_extra_info(self, name: str):
        return (self.address, 443) if name == "server_addr" else None


@pytest.mark.parametrize(("peer", "allowed"), [("127.0.0.1", False), ("93.184.216.34", True)])
def test_http_checks_the_address_actually_connected_to(peer, allowed):
    # The name passed the host check, but the connection landed somewhere else (DNS rebinding).
    response = httpx.Response(200, content=b"x", extensions={"network_stream": _Stream(peer)})
    http = http_for({"https://x.test": response})
    if allowed:
        assert http.get("https://x.test/") == b"x"
    else:
        with pytest.raises(sources.SourceError, match="non-public host"):
            http.get("https://x.test/")


def test_a_feed_body_that_is_a_file_path_is_not_opened(tmp_path):
    feed = tmp_path / "local.xml"
    feed.write_bytes(RSS)
    http = http_for({"https://x.test": str(feed).encode()})
    with pytest.raises(sources.SourceError, match="not a readable feed"):
        sources.fetch_rss({"url": "https://x.test/feed"}, http, NOW)


def test_http_caps_response_size(monkeypatch):
    monkeypatch.setattr(sources, "MAX_RESPONSE_BYTES", 10)
    with pytest.raises(sources.SourceError, match="over 10 bytes"):
        http_for({"https://x.test": b"x" * 11}).get("https://x.test/")
    assert http_for({"https://x.test": b"x" * 10}).get("https://x.test/") == b"x" * 10


def test_http_errors_are_reported_without_the_query_string():
    def boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"cannot reach {request.url}")

    http = sources.Http(transport=httpx.MockTransport(boom), resolve=lambda host: [PUBLIC])
    with pytest.raises(sources.SourceError) as caught:
        http.get("https://x.test/feed?token=SECRET")
    assert "SECRET" not in str(caught.value)
    with pytest.raises(sources.SourceError, match="HTTP 500"):
        http_for({"https://x.test": httpx.Response(500)}).get("https://x.test/")


# ----------------------------------------------------------------------- registry


def test_add_source_validates(var):
    con = db.connect()
    bad = [
        dict(slug="X", name="n", kind="rss", config={"url": "https://a.test"}),
        dict(slug="ok", name="n", kind="nope", config={}),
        dict(slug="ok", name="n", kind="rss", config={}),
        dict(slug="ok", name="n", kind="rss", config={"url": "file:///etc/passwd"}),
        dict(slug="ok", name="n", kind="json", config={"url": "https://a.test", "uid": "{id}"}),
        dict(slug="ok", name="n", kind="edgar", config={"form": "8-K&company=x"}),
        dict(slug="ok", name="n", kind="rss", config={"url": "https://a.test"}, interval_minutes=0),
        dict(slug="ok", name="n", kind="rss", config={"url": "https://a.test"}, status="weird"),
    ]
    for kwargs in bad:
        with pytest.raises(sources.SourceError):
            sources.add_source(con, **kwargs)
    assert con.execute("SELECT count(*) FROM sources").fetchone()[0] == 0


def test_add_source_is_idempotent_by_slug(var):
    con = db.connect()
    first = sources.add_source(con, "feed", "Feed", "rss", {"url": "https://a.test"})
    second = sources.add_source(con, "feed", "Other name", "rss", {"url": "https://b.test"})
    assert first == second
    (row,) = db.rows(con, "SELECT * FROM sources")
    assert row["config"] == {"url": "https://a.test"}


# ------------------------------------------------------------------------- runner


def test_run_stores_new_events_once(var):
    con = db.connect()
    sources.add_source(con, "feed", "Feed", "rss", {"url": "https://x.test/feed"})
    http = http_for({"https://x.test": RSS})
    (first,) = sources.run_due(con, http, NOW)
    assert (first.ok, first.seen, first.new) == (True, 2, 2)
    (second,) = sources.run_due(con, http, NOW + timedelta(hours=2))
    assert (second.ok, second.seen, second.new) == (True, 2, 0)
    events = db.rows(con, "SELECT * FROM events ORDER BY id")
    assert len(events) == 2
    assert events[0]["symbols"] == ["AAPL", "TSLA"]
    assert events[0]["occurred_at"] == "2026-11-27T15:00:00Z"


def test_run_respects_schedule_and_status(var):
    con = db.connect()
    sources.add_source(con, "fast", "Fast", "almanac", interval_minutes=10)
    sources.add_source(con, "paused", "Paused", "almanac", status="paused")
    http = http_for({})
    assert [r.slug for r in sources.run_due(con, http, NOW)] == ["fast"]
    assert sources.run_due(con, http, NOW + timedelta(minutes=9)) == []
    assert [r.slug for r in sources.run_due(con, http, NOW + timedelta(minutes=10))] == ["fast"]
    # Naming a source runs it regardless of schedule or status.
    assert [r.slug for r in sources.run_due(con, http, NOW, slugs=["paused"])] == ["paused"]
    with pytest.raises(sources.SourceError, match="no source nope"):
        sources.run_due(con, http, NOW, slugs=["nope"])


def test_failing_source_is_recorded_then_marked_broken_and_others_continue(var):
    con = db.connect()
    sources.add_source(
        con, "bad", "Bad", "rss", {"url": "https://down.test/feed"}, interval_minutes=1
    )
    sources.add_source(con, "good", "Good", "almanac", interval_minutes=1)
    http = http_for({"https://down.test": httpx.Response(503)})
    for attempt in range(sources.BROKEN_AFTER):
        results = sources.run_due(con, http, NOW + timedelta(minutes=attempt))
        assert [(r.slug, r.ok) for r in results] == [("bad", False), ("good", True)]
        assert "HTTP 503" in results[0].error
    (bad,) = db.rows(con, "SELECT * FROM sources WHERE slug = 'bad'")
    assert (bad["status"], bad["consecutive_failures"]) == ("broken", sources.BROKEN_AFTER)
    assert bad["last_ok_at"] is None and "503" in bad["last_error"]
    # Broken sources are no longer scheduled.
    later = sources.run_due(con, http, NOW + timedelta(hours=1))
    assert [r.slug for r in later] == ["good"]
    runs = con.execute("SELECT count(*), sum(ok) FROM source_runs").fetchone()
    assert tuple(runs) == (2 * sources.BROKEN_AFTER + 1, sources.BROKEN_AFTER + 1)
    # Resuming clears the failure streak.
    sources.set_status(con, "bad", "active")
    (bad,) = db.rows(con, "SELECT * FROM sources WHERE slug = 'bad'")
    assert (bad["status"], bad["consecutive_failures"]) == ("active", 0)


def test_a_crashing_fetcher_does_not_stop_the_run(var, monkeypatch):
    def crash(config, http, now):
        raise ZeroDivisionError("boom")

    monkeypatch.setitem(sources.FETCHERS, "almanac", crash)
    con = db.connect()
    sources.add_source(con, "crashy", "Crashy", "almanac")
    (result,) = sources.run_due(con, http_for({}), NOW)
    assert not result.ok and "ZeroDivisionError" in result.error


def test_success_resets_the_failure_streak(var):
    con = db.connect()
    sources.add_source(
        con, "flaky", "Flaky", "rss", {"url": "https://x.test/feed"}, interval_minutes=1
    )
    sources.run_due(con, http_for({"https://x.test": httpx.Response(500)}), NOW)
    sources.run_due(con, http_for({"https://x.test": RSS}), NOW + timedelta(minutes=1))
    (row,) = db.rows(con, "SELECT * FROM sources")
    assert (row["consecutive_failures"], row["last_error"]) == (0, None)


# ----------------------------------------------------------------------------- db


def test_migrations_apply_once(var):
    con = db.connect()
    version = con.execute("PRAGMA user_version").fetchone()[0]
    assert version == len(db.MIGRATIONS)
    db.connect()  # a second connection must not try to recreate tables
    assert db.connect().execute("PRAGMA user_version").fetchone()[0] == version


def test_event_times_are_stored_in_utc():
    eastern = datetime.fromisoformat("2026-11-27T12:00:00-05:00")
    assert db.to_iso(eastern) == "2026-11-27T17:00:00Z"


# ---------------------------------------------------------------------------- cli


def test_cli_seed_is_idempotent_and_catalog_is_valid(var, capsys):
    assert cli.main(["source", "seed"]) == 0
    assert cli.main(["source", "seed"]) == 0
    out = capsys.readouterr().out.splitlines()
    assert out[1].startswith("added 0 sources")
    con = db.connect()
    assert con.execute("SELECT count(*) FROM sources").fetchone()[0] == len(cli.catalog.CATALOG)
    assert con.execute("SELECT count(*) FROM human_requests").fetchone()[0] == len(
        cli.catalog.NEEDS_HUMAN
    )


def test_cli_source_add_rejects_bad_input(var, capsys):
    base = ["source", "add", "--slug", "feed", "--name", "Feed", "--kind", "rss"]
    assert cli.main([*base, "--config", "not json"]) == 2
    assert cli.main([*base, "--config", "[]"]) == 2
    assert cli.main([*base, "--config", '{"url": "ftp://x"}']) == 2
    assert cli.main([*base, "--config", '{"url": "https://x.test/feed"}']) == 0
    assert "error" in capsys.readouterr().err


def test_cli_events_filters(var, capsys):
    con = db.connect()
    source_id = sources.add_source(con, "feed", "Feed", "almanac")
    sources.store_events(
        con,
        source_id,
        [
            sources.Event("1", NOW - timedelta(days=3), "Old news", symbols=["AAPL"]),
            sources.Event("2", NOW, "Tesla recalls", body="brakes", symbols=["TSLA"]),
        ],
    )

    def ids(*args: str) -> list[int]:
        assert cli.main(["events", "--json", *args]) == 0
        return [e["id"] for e in json.loads(capsys.readouterr().out)]

    assert ids() == [2, 1]
    assert ids("--symbol", "tsla") == [2]
    assert ids("--search", "brakes") == [2]
    assert ids("--since", "2026-11-26T00:00:00Z") == [2]
    assert ids("--source", "nope") == []
    assert ids("--limit", "1") == [2]


def test_cli_requests_roundtrip(var, capsys):
    assert cli.main(["request", "add", "--title", "Need a key", "--detail", "for X"]) == 0
    assert cli.main(["request", "resolve", "1", "--note", "added"]) == 0
    assert cli.main(["request", "resolve", "99"]) == 2
    assert cli.main(["request", "list"]) == 0
    assert "no open requests" in capsys.readouterr().out
    (row,) = db.rows(db.connect(), "SELECT * FROM human_requests")
    assert (row["status"], row["resolution"]) == ("done", "added")
