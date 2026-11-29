"""Signal sources: a registry of fetchers and the runner that turns them into events.

A source is a row: a kind (which fetcher) and a config (what to fetch). Adding a feed of an
existing kind means adding a row, not code. Adding a kind means one function and one entry
in FETCHERS.

Everything fetched here is outside input. Text is stripped and capped before storage, and
the HTTP layer refuses anything but public http(s) hosts so a source cannot be pointed at
the local machine or network.
"""

from __future__ import annotations

import hashlib
import html
import io
import ipaddress
import json
import math
import re
import socket
import sqlite3
import string
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from datetime import time as clock
from typing import Any
from urllib.parse import quote, urlencode, urljoin, urlsplit
from zoneinfo import ZoneInfo

import feedparser
import httpx

from gobrrr import almanac, db
from gobrrr.config import has_secret, paths, secret
from gobrrr.eod import RateLimiter

USER_AGENT = "gobrrr/0.1 (market research bot)"
# The SEC asks automated clients to name a contact in the User-Agent. The owner's address
# is a secret like any other: it goes to sec.gov and nowhere else, and is never stored.
SEC_CONTACT = "SEC_EDGAR_CONTACT"
_EMAIL = re.compile(r"[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9.-]{1,180}\.[A-Za-z]{2,24}")
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
MAX_TITLE = 500
MAX_BODY = 4000
MAX_EVENTS_PER_RUN = 500
# After this many failed runs in a row a source is marked broken and stops being scheduled.
BROKEN_AFTER = 5
STATUSES = ("active", "paused", "needs_human", "broken")


class SourceError(RuntimeError):
    pass


class StatusError(SourceError):
    """The host answered with something other than 200. Carries the status, never the body."""

    def __init__(self, status: int, host: str) -> None:
        super().__init__(f"HTTP {status} from {host}")
        self.status = status


@dataclass
class Event:
    uid: str
    occurred_at: datetime
    title: str
    body: str = ""
    url: str = ""
    symbols: list[str] = field(default_factory=list)
    data: dict[str, Any] = field(default_factory=dict)


# ----------------------------------------------------------------------------- http


def resolve_host(host: str) -> list[str]:
    """Every address a host name resolves to. Empty if it does not resolve."""
    try:
        infos = socket.getaddrinfo(host, None)
    except OSError:
        return []
    # IPv4 first: many machines resolve IPv6 addresses they have no route to.
    return sorted({str(info[4][0]) for info in infos}, key=lambda a: (":" in a, a))


def _is_public(address: str) -> bool:
    try:
        return ipaddress.ip_address(address).is_global
    except ValueError:
        return False


def identity_for(host: str) -> dict[str, str]:
    """Extra headers for one host. Only sec.gov gets any: the owner's contact address."""
    host = host.lower().rstrip(".")
    if (host == "sec.gov" or host.endswith(".sec.gov")) and has_secret(SEC_CONTACT):
        contact = secret(SEC_CONTACT)
        # Anything that is not plainly an address is left out, so it cannot add a header.
        if _EMAIL.fullmatch(contact):
            return {"User-Agent": f"gobrrr research {contact}"}
    return {}


class Http:
    """A small HTTP client for sources: public hosts only, capped response size.

    A host name is resolved once, every address it resolves to must be public, and the
    connection is then made to one of those checked addresses. Resolving again at connect
    time would let a hostile DNS server pass the check with a public address and then hand
    the connection a local one. Redirects are followed by hand so each hop gets the same
    treatment.
    """

    MAX_REDIRECTS = 5

    def __init__(
        self,
        transport: httpx.BaseTransport | None = None,
        resolve: Callable[[str], list[str]] = resolve_host,
    ) -> None:
        self._resolve = resolve
        self._client = httpx.Client(
            transport=transport,
            timeout=30.0,
            follow_redirects=False,
            headers={"User-Agent": USER_AGENT, "Accept": "*/*"},
        )

    def _pinned(self, url: str) -> tuple[list[httpx.URL], str, str]:
        """Return (the URL once per checked address, the Host header, the host name)."""
        try:
            parsed = httpx.URL(url)
        except (httpx.InvalidURL, ValueError):
            raise SourceError("not a valid URL") from None
        if parsed.scheme not in ("http", "https") or not parsed.host:
            raise SourceError("source URLs must be http or https")
        if parsed.userinfo:
            raise SourceError("source URLs must not carry credentials")
        addresses = self._resolve(parsed.host)
        if not addresses or not all(_is_public(a) for a in addresses):
            raise SourceError(f"refusing non-public host {parsed.host!r}")
        host_header = parsed.netloc.decode("ascii")
        return [parsed.copy_with(host=a) for a in addresses], host_header, parsed.host

    @staticmethod
    def _check_peer(response: httpx.Response, name: str) -> None:
        """Second line of defence: the address actually connected to must be public too."""
        stream = response.extensions.get("network_stream")
        peer = stream.get_extra_info("server_addr") if stream else None
        if peer and not _is_public(str(peer[0])):
            raise SourceError(f"refusing non-public host {name!r}")

    def get(self, url: str, headers: dict[str, str] | None = None, redirects: bool = True) -> bytes:
        """Fetch a URL. `redirects=False` is for a request that carries a key: it goes to
        the host it was written for or fails."""
        for _ in range(self.MAX_REDIRECTS + 1):
            candidates, host_header, name = self._pinned(url)
            outcome = self._get_one(candidates, host_header, name, headers)
            if isinstance(outcome, bytes):
                return outcome
            if not redirects:
                raise SourceError(f"unexpected redirect from {name}")
            # A redirect. Headers given for one host are not passed on to another.
            url = urljoin(url, outcome)
            if urlsplit(url).hostname != name:
                headers = None
        raise SourceError("too many redirects")

    def _get_one(
        self,
        candidates: list[httpx.URL],
        host_header: str,
        name: str,
        headers: dict[str, str] | None,
    ) -> bytes | str:
        """Fetch from the first checked address that accepts a connection.

        Returns the body, or the Location of a redirect.
        """
        for index, pinned in enumerate(candidates):
            try:
                with self._client.stream(
                    "GET",
                    pinned,
                    # Decided per hop from the checked name, so a redirect to another
                    # host does not carry it along.
                    headers={**identity_for(name), **(headers or {}), "Host": host_header},
                    # Certificates are verified against the name, not the address.
                    extensions={"sni_hostname": name},
                ) as response:
                    self._check_peer(response, name)
                    if response.is_redirect and response.headers.get("location"):
                        return str(response.headers["location"])
                    if response.status_code != 200:
                        raise StatusError(response.status_code, name)
                    chunks, size = [], 0
                    for chunk in response.iter_bytes():
                        size += len(chunk)
                        if size > MAX_RESPONSE_BYTES:
                            raise SourceError(f"response over {MAX_RESPONSE_BYTES} bytes")
                        chunks.append(chunk)
                    return b"".join(chunks)
            except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
                # Nothing was sent. Try the next address, all of which passed the same check.
                if index == len(candidates) - 1:
                    raise SourceError(f"{type(exc).__name__} fetching {name}") from None
            except httpx.HTTPError as exc:
                raise SourceError(f"{type(exc).__name__} fetching {name}") from None
        raise SourceError(f"no address for {name}")

    def close(self) -> None:
        self._client.close()


# ------------------------------------------------------------------------- helpers

_TAG = re.compile(r"<[^>]+>")
_SPACE = re.compile(r"\s+")
_CASHTAG = re.compile(r"(?<![A-Za-z0-9])\$([A-Z]{1,5})(?![A-Za-z0-9])")


def clean(text: Any, limit: int) -> str:
    """Plain text from possibly-HTML input: tags and entities removed, whitespace collapsed."""
    if text is None:
        return ""
    text = html.unescape(_TAG.sub(" ", str(text)))
    return _SPACE.sub(" ", text).strip()[:limit]


def cashtags(*texts: str) -> list[str]:
    return sorted({m for text in texts for m in _CASHTAG.findall(text)})


def lookup(item: Any, path: str) -> Any:
    """Follow a dotted path through dicts and lists; '' is the item itself."""
    for part in filter(None, path.split(".")):
        if isinstance(item, dict):
            item = item.get(part)
        elif isinstance(item, list) and part.lstrip("-").isdigit() and abs(int(part)) < len(item):
            item = item[int(part)]
        else:
            return None
    return item


class _Fields(dict):
    """format_map helper: '{a.b}' resolves a dotted path, and missing values become ''."""

    def __init__(self, item: Any, extra: dict[str, Any]) -> None:
        super().__init__()
        self._item, self._extra = item, extra

    def __missing__(self, key: str) -> Any:
        value = self._extra[key] if key in self._extra else lookup(self._item, key)
        return "" if value is None else value


def render(template: str, item: Any, extra: dict[str, Any]) -> str:
    """Fill '{dotted.path}' placeholders from an item."""
    # Only plain paths: no indexing, conversions or format specs.
    if re.search(r"\{[^}]*[\[\]!:]", template):
        raise SourceError(f"unsupported template syntax in {template!r}")
    try:
        return _DottedFormatter().vformat(template, (), _Fields(item, extra))
    except (KeyError, IndexError, ValueError) as exc:
        raise SourceError(f"bad template {template!r}: {exc}") from None


class _DottedFormatter(string.Formatter):
    def get_field(self, field_name: str, args: Any, kwargs: Any) -> Any:
        # Treat the whole field name, dots included, as one key.
        return kwargs[field_name], field_name


def parse_time(value: Any, fmt: str) -> datetime | None:
    try:
        if value is None or value == "":
            return None
        if fmt == "epoch_s":
            return datetime.fromtimestamp(float(value), UTC)
        if fmt == "epoch_ms":
            return datetime.fromtimestamp(float(value) / 1000, UTC)
        text = str(value).strip().replace("Z", "+00:00")
        moment = datetime.fromisoformat(text)
        return moment if moment.tzinfo else moment.replace(tzinfo=UTC)
    except (ValueError, OverflowError, OSError):
        return None


# ------------------------------------------------------------------------ fetchers
# A fetcher takes (config, http, now) and returns events. It raises SourceError on failure.

Fetcher = Callable[[dict[str, Any], Http, datetime], list[Event]]


def _feed_entries(raw: bytes) -> list[Any]:
    # Wrapped in a stream on purpose: given bare bytes or a string, feedparser first tries
    # to open them as a local file path, so a body of "/some/file" would read that file.
    parsed = feedparser.parse(io.BytesIO(raw))
    if parsed.bozo and not parsed.entries:
        raise SourceError(f"not a readable feed: {type(parsed.bozo_exception).__name__}")
    return list(parsed.entries)


def _entry_time(entry: Any, now: datetime) -> datetime:
    for key in ("published_parsed", "updated_parsed"):
        stamp = entry.get(key)
        if stamp:
            moment = datetime(*stamp[:6], tzinfo=UTC)
            # A feed claiming a future time cannot be believed: the item is public now.
            return min(moment, now)
    return now


def fetch_rss(config: dict[str, Any], http: Http, now: datetime) -> list[Event]:
    """RSS or Atom. config: {url}"""
    events = []
    for entry in _feed_entries(http.get(config["url"])):
        title = clean(entry.get("title"), MAX_TITLE)
        link = str(entry.get("link") or "")
        body = clean(entry.get("summary"), MAX_BODY)
        uid = str(entry.get("id") or link) or hashlib.sha256(title.encode()).hexdigest()
        if not title and not body:
            continue
        events.append(
            Event(
                uid=uid,
                occurred_at=_entry_time(entry, now),
                title=title or body[:MAX_TITLE],
                body=body,
                url=link,
                symbols=cashtags(title, body),
            )
        )
    return events


def fetch_json(config: dict[str, Any], http: Http, now: datetime) -> list[Event]:
    """A JSON API returning a list of items.

    config:
        url          where to GET
        items        dotted path to the list ('' if the response is the list)
        uid, title   templates, e.g. "{id}" or "Kp index {Kp}"
        body, link   optional templates
        time         dotted path to the item's timestamp; omitted means "now"
        time_format  iso (default) | epoch_s | epoch_ms
        data         list of dotted paths to keep as structured fields
        headers      optional request headers

    Templates may also use {_today}, for sources that are a daily snapshot rather than a
    stream: "uid": "{id}:{_today}" records one event per item per day.
    """
    try:
        payload = json.loads(http.get(config["url"], config.get("headers")))
    except ValueError:
        raise SourceError("response was not JSON") from None
    items = lookup(payload, config.get("items", ""))
    if not isinstance(items, list):
        raise SourceError(f"no list at items path {config.get('items', '')!r}")
    extra = {"_today": now.date().isoformat()}
    events = []
    for item in items:
        uid = render(config["uid"], item, extra)
        title = clean(render(config["title"], item, extra), MAX_TITLE)
        if not uid or not title:
            continue
        moment = now
        if config.get("time"):
            parsed = parse_time(lookup(item, config["time"]), config.get("time_format", "iso"))
            if parsed is None:
                continue
            moment = min(parsed, now)
        events.append(
            Event(
                uid=uid,
                occurred_at=moment,
                title=title,
                body=clean(render(config["body"], item, extra), MAX_BODY)
                if config.get("body")
                else "",
                url=render(config["link"], item, extra) if config.get("link") else "",
                symbols=cashtags(title),
                data={path: lookup(item, path) for path in config.get("data", [])},
            )
        )
    return events


_EDGAR_TITLE = re.compile(r"^(?P<form>.+?)\s+-\s+(?P<company>.+?)\s+\((?P<cik>\d{10})\)")
_EDGAR_ITEM = re.compile(r"Item (\d+\.\d+)")
_EDGAR_ACCESSION = re.compile(r"accession-number=([\d-]+)")
SEC_TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
SEC_TICKERS_MAX_AGE = 7 * 86400


def sec_tickers(http: Http) -> dict[int, str]:
    """CIK -> ticker, from the SEC's own mapping, cached on disk for a week."""
    cache = paths().ref / "sec_tickers.json"
    if not cache.exists() or time.time() - cache.stat().st_mtime > SEC_TICKERS_MAX_AGE:
        raw = http.get(SEC_TICKERS_URL)
        json.loads(raw)  # refuse to cache something unreadable
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_bytes(raw)
    mapping: dict[int, str] = {}
    for row in json.loads(cache.read_text()).values():
        # The file is ordered by size, so the first ticker seen for a CIK is its main one.
        mapping.setdefault(int(row["cik_str"]), str(row["ticker"]).upper())
    return mapping


def fetch_edgar(config: dict[str, Any], http: Http, now: datetime) -> list[Event]:
    """SEC EDGAR's feed of the latest filings of one form type. config: {form}"""
    form = config["form"]
    url = (
        "https://www.sec.gov/cgi-bin/browse-edgar?action=getcurrent"
        f"&type={quote(form)}&company=&dateb=&owner=include&count=100&output=atom"
    )
    tickers = sec_tickers(http)
    events = []
    for entry in _feed_entries(http.get(url)):
        title = clean(entry.get("title"), MAX_TITLE)
        match = _EDGAR_TITLE.match(title)
        # Each filing is listed once per party (filer, reporting owner, issuer...). The
        # accession number plus the CIK keeps them distinct.
        accession = _EDGAR_ACCESSION.search(str(entry.get("id") or ""))
        if not match or not accession:
            continue
        # EDGAR matches form types by prefix: asking for "4" also returns 424B2 prospectuses.
        if match["form"].upper() not in (form.upper(), form.upper() + "/A"):
            continue
        cik = int(match["cik"])
        summary = clean(entry.get("summary"), MAX_BODY)
        ticker = tickers.get(cik)
        events.append(
            Event(
                uid=f"{accession[1]}:{cik}",
                occurred_at=_entry_time(entry, now),
                title=title,
                body=summary,
                url=str(entry.get("link") or ""),
                symbols=[ticker] if ticker else [],
                data={
                    "form": match["form"],
                    "company": match["company"],
                    "cik": cik,
                    "accession": accession[1],
                    "items": _EDGAR_ITEM.findall(summary),
                },
            )
        )
    return events


def fetch_almanac(config: dict[str, Any], http: Http, now: datetime) -> list[Event]:
    """One event a day carrying calendar facts (weekday, options expiry, moon phase...)."""
    today = now.date()
    facts = almanac.facts(today)
    return [
        Event(
            uid=today.isoformat(),
            occurred_at=datetime(today.year, today.month, today.day, tzinfo=UTC),
            title=f"{facts['weekday']} {today.isoformat()}, moon {facts['moon_phase']}",
            data=facts,
        )
    ]


FRED_URL = "https://api.stlouisfed.org/fred/series/observations"
FRED_KEY = "FRED_API_KEY"
# FRED refuses a request that spans too many publication dates, so history is read in
# windows. Four years of a daily series is accepted; three leaves room.
FRED_WINDOW = timedelta(days=3 * 365)
# How far an observation's date can trail its first publication (quarterly data, shutdowns).
FRED_LAG = timedelta(days=400)
FRED_MAX_YEARS = 10
# FRED answers 429 above about two requests a second. Every series shares this limiter, so
# a round over many series, or a backfill, stays well under it.
FRED_LIMITER = RateLimiter(per_minute=60)
_FRED_SERIES = re.compile(r"[A-Z0-9_]{1,40}")
_NEW_YORK = ZoneInfo("America/New_York")


def _fred_date(value: Any) -> date | None:
    try:
        return date.fromisoformat(str(value))
    except ValueError:
        return None


def fetch_fred(config: dict[str, Any], http: Http, now: datetime) -> list[Event]:
    """One series from the St. Louis Fed's FRED, as first published.

    config: {series, history_years (optional, default and most 10)}

    Each observation becomes one event carrying the value of its first release, dated the
    day FRED first showed it. FRED records that day but not the hour, so the event is placed
    at the end of it in New York: a study enters at the next open, which is a day later than
    a trader watching an 08:30 release could have. Later revisions are not recorded.
    History goes back as far as FRED's own record of publication days, which for some
    series is less than was asked for.

    The key is sent to api.stlouisfed.org and nowhere else, which is why this is a source
    kind of its own and not a URL template: a template would let a source send it anywhere.
    """
    series = str(config["series"])
    try:
        key = secret(FRED_KEY)
    except RuntimeError:
        raise SourceError(f"{FRED_KEY} is not set") from None
    years = min(int(config.get("history_years") or FRED_MAX_YEARS), FRED_MAX_YEARS)
    today = now.astimezone(_NEW_YORK).date()
    oldest = today - timedelta(days=365 * max(years, 1))
    # Windows split time by publication day. FRED lists an observation only in the window
    # holding its first publication (checked live: one published earlier is left out), so
    # the windows together give each observation once.
    events: dict[str, Event] = {}
    end = today
    while end >= oldest:
        start = max(end - FRED_WINDOW, oldest)
        query = urlencode(
            {
                "series_id": series,
                "output_type": 4,  # the first release of each observation
                "realtime_start": start.isoformat(),
                "realtime_end": "9999-12-31" if end == today else end.isoformat(),
                "observation_start": (start - FRED_LAG).isoformat(),
                "file_type": "json",
                "api_key": key,
            }
        )
        FRED_LIMITER.wait()
        try:
            raw = http.get(f"{FRED_URL}?{query}", redirects=False)
        except StatusError as exc:
            if exc.status != 400:
                raise
            if end == today:
                raise SourceError(
                    f"FRED refused {series}: no such series, or it has no publication history"
                ) from None
            # FRED answers 400 for a window older than its record of the series (licensed
            # series keep three years). The history simply ends here.
            break
        except SourceError:
            raise
        except Exception as exc:  # noqa: BLE001 - the URL holds the key; keep only the type
            raise SourceError(f"{type(exc).__name__} fetching FRED") from None
        try:
            payload = json.loads(raw)
        except ValueError:
            raise SourceError("response was not JSON") from None
        rows = payload.get("observations") if isinstance(payload, dict) else None
        if not isinstance(rows, list):
            raise SourceError("no observations in the response")
        for row in rows:
            if not isinstance(row, dict):
                continue
            observed, published = _fred_date(row.get("date")), _fred_date(row.get("realtime_start"))
            try:
                value = float(str(row.get("value")))  # a missing value is "."
            except ValueError:
                continue
            if observed is None or published is None or not math.isfinite(value):
                continue
            if not start <= published <= end:
                continue  # not this window's to report, whatever the response says
            # Never earlier than the day it describes, whatever the publication day says.
            if observed > today:
                continue  # nothing is observed in the future
            public = datetime.combine(max(published, observed), clock(23, 59, 59), _NEW_YORK)
            uid = f"{series}:{observed.isoformat()}"
            events[uid] = Event(
                uid=uid,
                occurred_at=min(public.astimezone(UTC), now),
                title=f"{series} {observed.isoformat()}: {value:g}",
                data={
                    "series": series,
                    "date": observed.isoformat(),
                    "value": value,
                    "published": published.isoformat(),
                },
            )
        end = start - timedelta(days=1)
    # Newest first: a run stores a capped number of new events, and the latest matter most.
    return sorted(events.values(), key=lambda event: event.uid, reverse=True)


FETCHERS: dict[str, Fetcher] = {
    "rss": fetch_rss,
    "json": fetch_json,
    "edgar": fetch_edgar,
    "almanac": fetch_almanac,
    "fred": fetch_fred,
}
REQUIRED_CONFIG: dict[str, tuple[str, ...]] = {
    "rss": ("url",),
    "json": ("url", "uid", "title"),
    "edgar": ("form",),
    "almanac": (),
    "fred": ("series",),
}


# ------------------------------------------------------------------------ registry

_SLUG = re.compile(r"[a-z0-9][a-z0-9_-]{1,62}")


def validate(kind: str, config: dict[str, Any]) -> None:
    if kind not in FETCHERS:
        raise SourceError(f"unknown source kind {kind!r}; known: {', '.join(FETCHERS)}")
    missing = [key for key in REQUIRED_CONFIG[kind] if not config.get(key)]
    if missing:
        raise SourceError(f"{kind} source needs config: {', '.join(missing)}")
    url = config.get("url")
    if url is not None and urlsplit(str(url)).scheme not in ("http", "https"):
        raise SourceError("source URLs must be http or https")
    if kind == "edgar" and not re.fullmatch(r"[A-Za-z0-9/ -]{1,20}", str(config["form"])):
        raise SourceError("edgar form must be a form type such as 8-K")
    if kind == "fred":
        if not _FRED_SERIES.fullmatch(str(config["series"])):
            raise SourceError("fred series must be a FRED series id such as DGS10")
        years = config.get("history_years", FRED_MAX_YEARS)
        if (
            isinstance(years, bool)
            or not isinstance(years, int)
            or not 1 <= years <= FRED_MAX_YEARS
        ):
            raise SourceError(
                f"fred history_years must be a whole number from 1 to {FRED_MAX_YEARS}"
            )


def add_source(
    con: sqlite3.Connection,
    slug: str,
    name: str,
    kind: str,
    config: dict[str, Any] | None = None,
    interval_minutes: int = 60,
    origin: str = "agent",
    rationale: str = "",
    status: str = "active",
) -> int:
    """Register a source. Returns its id; an existing slug is left untouched."""
    config = config or {}
    if not _SLUG.fullmatch(slug):
        raise SourceError("slug must be 2-63 characters of a-z, 0-9, '-' or '_'")
    if status not in STATUSES:
        raise SourceError(f"status must be one of {', '.join(STATUSES)}")
    if interval_minutes < 1:
        raise SourceError("interval_minutes must be at least 1")
    validate(kind, config)
    existing = con.execute("SELECT id FROM sources WHERE slug = ?", (slug,)).fetchone()
    if existing:
        return existing["id"]
    cursor = con.execute(
        "INSERT INTO sources (slug, name, kind, config, status, interval_minutes, origin, "
        "rationale, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            slug,
            name,
            kind,
            json.dumps(config),
            status,
            interval_minutes,
            origin,
            rationale,
            db.now(),
        ),
    )
    return int(cursor.lastrowid or 0)


def set_status(con: sqlite3.Connection, slug: str, status: str) -> None:
    if status not in STATUSES:
        raise SourceError(f"status must be one of {', '.join(STATUSES)}")
    # Reviving a source also forgives its failure streak.
    changed = con.execute(
        "UPDATE sources SET status = ?, consecutive_failures = 0 WHERE slug = ?", (status, slug)
    ).rowcount
    if not changed:
        raise SourceError(f"no source {slug!r}")


# -------------------------------------------------------------------------- runner


@dataclass
class RunResult:
    slug: str
    ok: bool
    seen: int = 0
    new: int = 0
    error: str = ""


def store_events(con: sqlite3.Connection, source_id: int, events: list[Event]) -> int:
    """Insert events not seen before, at most MAX_EVENTS_PER_RUN of them. Returns how many.

    The cap is on new events, not on the list, so a source with a long history fills in
    over several runs and never gets stuck behind events it has already stored.
    """
    fetched_at = db.now()
    new = 0
    for event in events:
        if new >= MAX_EVENTS_PER_RUN:
            break
        new += con.execute(
            "INSERT OR IGNORE INTO events (source_id, uid, occurred_at, fetched_at, title, "
            "body, url, symbols, data) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                source_id,
                event.uid[:500],
                db.to_iso(event.occurred_at),
                fetched_at,
                event.title[:MAX_TITLE],
                event.body[:MAX_BODY],
                event.url[:2000],
                json.dumps(event.symbols),
                json.dumps(event.data, default=str),
            ),
        ).rowcount
    return new


def run_source(
    con: sqlite3.Connection, source: dict[str, Any], http: Http, now: datetime | None = None
) -> RunResult:
    """Fetch one source and record the outcome. Never raises for a source's own failure."""
    now = now or datetime.now(UTC)
    started = db.to_iso(now)
    result = RunResult(slug=source["slug"], ok=False)
    try:
        validate(source["kind"], source["config"])
        events = FETCHERS[source["kind"]](source["config"], http, now)
        result.seen = len(events)
        result.new = store_events(con, source["id"], events)
        result.ok = True
    except SourceError as exc:
        result.error = str(exc)
    except Exception as exc:  # noqa: BLE001 - one bad feed must not stop the rest
        result.error = f"{type(exc).__name__}: {exc}"[:500]

    con.execute(
        "INSERT INTO source_runs (source_id, started_at, ok, seen, new_events, error) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (source["id"], started, int(result.ok), result.seen, result.new, result.error or None),
    )
    if result.ok:
        con.execute(
            "UPDATE sources SET last_run_at = ?, last_ok_at = ?, last_error = NULL, "
            "consecutive_failures = 0 WHERE id = ?",
            (started, started, source["id"]),
        )
    else:
        con.execute(
            "UPDATE sources SET last_run_at = ?, last_error = ?, "
            "consecutive_failures = consecutive_failures + 1, "
            "status = CASE WHEN consecutive_failures + 1 >= ? THEN 'broken' ELSE status END "
            "WHERE id = ?",
            (started, result.error, BROKEN_AFTER, source["id"]),
        )
    return result


def due_sources(con: sqlite3.Connection, now: datetime) -> list[dict[str, Any]]:
    due = []
    for source in db.rows(con, "SELECT * FROM sources WHERE status = 'active' ORDER BY id"):
        last = parse_time(source["last_run_at"], "iso")
        if last is None or now - last >= timedelta(minutes=source["interval_minutes"]):
            due.append(source)
    return due


def run_due(
    con: sqlite3.Connection,
    http: Http | None = None,
    now: datetime | None = None,
    slugs: list[str] | None = None,
) -> list[RunResult]:
    """Run every active source that is due, or the named sources regardless of schedule."""
    now = now or datetime.now(UTC)
    own_http = http is None
    http = http or Http()
    try:
        if slugs:
            marks = ", ".join("?" for _ in slugs)
            chosen = db.rows(con, f"SELECT * FROM sources WHERE slug IN ({marks})", *slugs)
            unknown = set(slugs) - {s["slug"] for s in chosen}
            if unknown:
                raise SourceError(f"no source {', '.join(sorted(unknown))}")
        else:
            chosen = due_sources(con, now)
        return [run_source(con, source, http, now) for source in chosen]
    finally:
        if own_http:
            http.close()
