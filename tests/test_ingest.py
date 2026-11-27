import json
import os
from datetime import UTC, date, datetime

import httpx
import pytest

from gobrrr import ingest, market
from gobrrr.eod import EodClient


def quote(symbol, day, close, volume=1_000_000.0, open_=None):
    return {
        "symbolCode": symbol,
        "dateStamp": day,
        "open": close if open_ is None else open_,
        "high": close,
        "low": close,
        "close": close,
        "volume": volume,
    }


def fake_client(quotes=None, splits=None) -> EodClient:
    """An EodClient served from dicts keyed by (exchange, day) and (exchange, symbol)."""
    quotes, splits = quotes or {}, splits or {}

    def handler(request: httpx.Request) -> httpx.Response:
        parts = request.url.path.strip("/").split("/")
        if parts[:2] == ["Quote", "List"]:
            rows = quotes.get((parts[2], request.url.params["DateStamp"]))
            return httpx.Response(200, json=rows) if rows else httpx.Response(404)
        if parts[:2] == ["Splits", "List"] and len(parts) == 4:
            return httpx.Response(200, json=splits.get((parts[2], parts[3]), []))
        return httpx.Response(200, json=[])

    return EodClient(
        api_key="k", per_minute=1e9, transport=httpx.MockTransport(handler), sleep=lambda _: None
    )


def test_weekdays_skips_weekends():
    days = ingest.weekdays(date(2024, 1, 5), date(2024, 1, 9))
    assert [d.isoformat() for d in days] == ["2024-01-05", "2024-01-08", "2024-01-09"]


@pytest.mark.parametrize(
    ("prev_close", "price", "multiplier", "expected"),
    [
        (891.29, 296.07, 1 / 3, True),  # TSLA 2022: 3-for-1 still visible in the series
        (124.81, 127.58, 0.25, False),  # AAPL 2020: history already adjusted
        (1.00, 9.80, 10.0, True),  # 1-for-10 reverse split, unadjusted
        (10.0, 10.1, 10.0, False),  # reverse split, already adjusted
        (100.0, 62.0, 0.5, True),  # split plus a rough day still counts
        (100.0, 100.0, 1.0, False),  # a 1-for-1 is nothing
        (0.0, 50.0, 0.5, False),  # no usable previous close
    ],
)
def test_split_is_unadjusted(prev_close, price, multiplier, expected):
    assert ingest.split_is_unadjusted(prev_close, price, multiplier) is expected


@pytest.mark.parametrize(
    ("ratio", "fallback", "expected"),
    [
        ("7-1", 0.1429, 1 / 7),  # exact ratio beats the API's rounded multiplier
        ("1-10", 10.0, 10.0),
        ("1.0106-1", 0.9895, 1 / 1.0106),
        ("garbage", 0.5, 0.5),
        (None, None, None),
        ("0-1", 0.0, None),
    ],
)
def test_split_multiplier(ratio, fallback, expected):
    assert ingest.split_multiplier(ratio, fallback) == pytest.approx(expected)


def test_fetch_is_resumable_and_refetches_partial_days(var):
    day = date(2024, 1, 2)
    client = fake_client({("NYSE", "2024-01-02"): [quote("A", "2024-01-02", 10)]})

    first = ingest.fetch_range(client, ["NYSE"], day, day)
    assert (first.fetched, first.skipped) == (1, 0)
    again = ingest.fetch_range(client, ["NYSE"], day, day)
    assert (again.fetched, again.skipped) == (0, 1)

    # A file written while the session was still open holds partial bars: fetch it again.
    raw = var.raw / "NYSE" / "2024-01-02.json.gz"
    during_session = datetime(2024, 1, 2, 15, tzinfo=UTC).timestamp()
    os.utime(raw, (during_session, during_session))
    partial = ingest.fetch_range(client, ["NYSE"], day, day)
    assert (partial.fetched, partial.skipped) == (1, 0)


def test_holiday_is_recorded_as_empty_and_not_refetched(var):
    day = date(2024, 1, 1)
    client = fake_client()
    assert ingest.fetch_range(client, ["NYSE"], day, day).fetched == 1
    assert (var.raw / "NYSE" / "2024-01-01.empty").exists()
    assert ingest.fetch_range(client, ["NYSE"], day, day).skipped == 1


def test_failed_days_are_counted_not_fatal(var):
    def handler(request: httpx.Request) -> httpx.Response:
        bad = request.url.params["DateStamp"] == "2024-01-03"
        return httpx.Response(418 if bad else 200, json=[quote("A", "2024-01-02", 1)])

    client = EodClient(api_key="k", per_minute=1e9, transport=httpx.MockTransport(handler))
    report = ingest.fetch_range(client, ["NYSE"], date(2024, 1, 2), date(2024, 1, 3))
    assert (report.fetched, report.failed) == (1, 1)
    assert "418" in report.first_error


DAYS = ["2024-01-02", "2024-01-03", "2024-01-04", "2024-01-05"]
HOLIDAY = "2024-01-01"


def build_fixture(var):
    """Four trading days and a holiday, with one split of each kind."""
    quotes = {}
    for i, day in enumerate(DAYS):
        after_split = i >= 2
        quotes[("AMEX", day)] = [quote("SPY", day, 500 + i, volume=80e6)]
        quotes[("NYSE", day)] = [
            # 2-for-1 on the third day, not adjusted by the source: 100, 102 -> 51, 52
            quote("SPLT", day, [100, 102, 51, 52][i], volume=2e6 if after_split else 1e6),
            # 4-for-1 listed on the third day but history is already adjusted
            quote("ADJD", day, [50, 51, 52, 53][i], volume=1e6),
            # liquid enough but under the price floor
            quote("PENY", day, 2.0, volume=50e6),
            # priced fine but too thin
            quote("THIN", day, 40.0, volume=1_000),
        ]
        quotes[("INDEX", day)] = [quote("DJI", day, 40000 + i, volume=0)]
    # A weekday holiday: the source returns stale rows for some symbols but SPY has no volume.
    quotes[("AMEX", HOLIDAY)] = [quote("SPY", HOLIDAY, 499, volume=0)]
    quotes[("NYSE", HOLIDAY)] = [quote("SPLT", HOLIDAY, 99)]
    splits = {
        ("NYSE", "SPLT"): [
            {
                "exchangeCode": "NYSE",
                "symbolCode": "SPLT",
                "dateStamp": "2024-01-04",
                "ratio": "2-1",
                "multiplier": 0.5,
            }
        ],
        ("NYSE", "ADJD"): [
            {
                "exchangeCode": "NYSE",
                "symbolCode": "ADJD",
                "dateStamp": "2024-01-04",
                "ratio": "4-1",
                "multiplier": 0.25,
            }
        ],
    }
    client = fake_client(quotes, splits)
    ingest.fetch_range(client, ["NYSE", "AMEX", "INDEX"], date(2024, 1, 1), date(2024, 1, 5))

    # Seed CSVs for INDEX: one day the API also has (API must win), one only the seed has.
    seed = var.seed / "2023"
    seed.mkdir(parents=True)
    header = "<ticker>,<per>,<date>,<open>,<high>,<low>,<close>,<vol>\n"
    (seed / "INDEX_20231229.txt").write_text(header + "DJI,D,20231229,1,1,1,37000,0\n")
    seed = var.seed / "2024"
    seed.mkdir(parents=True)
    (seed / "INDEX_20240102.txt").write_text(header + "DJI,D,20240102,1,1,1,-1,0\n")

    for name, rows in {
        "symbols_NYSE.json": [{"code": "SPLT", "name": "Split Co", "type": "Equity"}]
    }.items():
        var.ref.mkdir(parents=True, exist_ok=True)
        (var.ref / name).write_text(json.dumps(rows))

    ingest.compile_all()
    ingest.fetch_symbol_splits(client, [("NYSE", "SPLT"), ("NYSE", "ADJD")])
    return ingest.build_prices()


def test_build_adjusts_only_splits_that_show_in_the_series(var):
    counts = build_fixture(var)
    assert counts["trading_days"] == 4
    assert counts["splits_applied"] == 1

    _, rows = market.query(
        "SELECT date::VARCHAR, close, volume, raw_close, split_factor FROM prices "
        "WHERE symbol = 'SPLT' ORDER BY date"
    )
    assert rows == [
        ("2024-01-02", 50.0, 2e6, 100.0, 0.5),
        ("2024-01-03", 51.0, 2e6, 102.0, 0.5),
        ("2024-01-04", 51.0, 2e6, 51.0, 1.0),
        ("2024-01-05", 52.0, 2e6, 52.0, 1.0),
    ]
    _, rows = market.query("SELECT close FROM prices WHERE symbol = 'ADJD' ORDER BY date")
    assert [r[0] for r in rows] == [50, 51, 52, 53]
    _, rows = market.query("SELECT symbol, effective::VARCHAR, multiplier FROM splits")
    assert rows == [("SPLT", "2024-01-04", 0.5)]


def test_build_drops_holiday_rows(var):
    build_fixture(var)
    _, rows = market.query(f"SELECT count(*) FROM prices WHERE date = '{HOLIDAY}'")
    assert rows == [(0,)]
    _, rows = market.query("SELECT date::VARCHAR FROM calendar ORDER BY date")
    assert [r[0] for r in rows] == DAYS


def test_api_rows_win_over_seed_rows(var):
    build_fixture(var)
    _, rows = market.query(
        "SELECT close FROM prices WHERE exchange = 'INDEX' AND date = '2024-01-02'"
    )
    assert rows == [(40000.0,)]
    # The seed-only day is outside the benchmark's calendar, so it is dropped with the rest.
    _, rows = market.query("SELECT count(*) FROM prices WHERE date = '2023-12-29'")
    assert rows == [(0,)]


def test_universe_is_liquid_priced_us_listings(var):
    counts = build_fixture(var)
    columns, rows = market.query("SELECT exchange, symbol, name, rank FROM universe ORDER BY rank")
    assert rows == [
        ("AMEX", "SPY", None, 1),
        ("NYSE", "SPLT", "Split Co", 2),
        ("NYSE", "ADJD", None, 3),
    ]
    assert counts["universe"] == 3


def test_split_history_is_cached(var):
    build_fixture(var)
    client = fake_client()
    report = ingest.fetch_symbol_splits(client, [("NYSE", "SPLT"), ("NYSE", "NEW")])
    assert (report.fetched, report.skipped) == (1, 1)
    assert client.calls == 1


def test_market_reports_unbuilt_data(var):
    with pytest.raises(RuntimeError, match="make build"):
        market.connect()


def test_build_without_quotes_is_a_clear_error(var):
    with pytest.raises(RuntimeError, match="no compiled quotes"):
        ingest.build_prices()


def test_built_files_cannot_be_overwritten_through_the_query_sandbox(var):
    build_fixture(var)
    built = [var.prices, var.calendar, var.universe, var.applied_splits]
    before = [path.read_bytes() for path in built]
    con = market.connect()
    for path in built:
        assert not os.access(path, os.W_OK)
        # The allow-list alone would permit this write; the read-only file is what stops it.
        with pytest.raises(Exception, match="(?i)permission|cannot open|read-only|denied"):
            con.execute(f"COPY (SELECT 1 AS x) TO '{path}' (FORMAT parquet, USE_TMP_FILE false)")
    assert [path.read_bytes() for path in built] == before
    # A rebuild still replaces them.
    assert ingest.build_prices()["trading_days"] == 4


@pytest.mark.parametrize(
    ("ratio", "volume_ratio", "expected"),
    [
        # Real cases from the 2016-2026 history.
        (0.3177, 3.86, 1 / 3),  # SOXX 2026-11-05, a 3-for-1 the source never listed
        (0.5023, 1.33, 0.5),  # XLK 2025-12-05, 2-for-1
        (0.5004, 2.43, 0.5),  # IJT 2020-10-19
        (4.177, 0.3, 4.0),  # QID 2026-11-19, a 1-for-4 reverse split
        (0.4975, 10.16, None),  # XENE 2017-03-24: halved on ten times the volume, a crash
        (0.5137, 127.57, None),  # PRAX 2023-03-03: a crash
        (0.40, 2.0, None),  # not near any whole ratio
        (2.4003, 78.6, None),  # INSM 2017-09-05: a real spike
        # Known limit: a real doubling on ordinary volume cannot be told from a reverse split.
        (1.979, 0.86, 2.0),  # GME 2021-01-29
        (0.5, None, 0.5),  # no volume to go on
        (0.0, 1.0, None),
    ],
)
def test_looks_like_split(ratio, volume_ratio, expected):
    assert ingest.looks_like_split(ratio, volume_ratio) == (
        None if expected is None else pytest.approx(expected)
    )


def gap_fixture(var):
    """Six sessions with an unlisted split, a crash, and a symbol filed under two exchanges."""
    days = [f"2024-01-0{d}" for d in (2, 3, 4, 5)] + ["2024-01-08", "2024-01-09"]
    quotes = {}
    for i, day in enumerate(days):
        late = i >= 3
        quotes[("AMEX", day)] = [quote("SPY", day, 500, volume=80e6)]
        quotes[("NYSE", day)] = [
            # Halves on double the volume: a 2-for-1 nobody listed.
            quote("UNLISTED", day, 50 if late else 100, volume=4e6 if late else 2e6),
            # Halves on thirty times the volume: bad news, a real move.
            quote("CRASH", day, 50 if late else 100, volume=60e6 if late else 2e6),
            quote("TWICE", day, 30, volume=1e6),
        ]
        quotes[("NASDAQ", day)] = [quote("TWICE", day, 31, volume=5e6)]
    client = fake_client(quotes)
    ingest.fetch_range(client, ["NYSE", "NASDAQ", "AMEX"], date(2024, 1, 2), date(2024, 1, 9))
    ingest.compile_all()
    return ingest.build_prices()


def test_unlisted_splits_are_recorded_and_crashes_are_not(var):
    counts = gap_fixture(var)
    assert counts["suspected_unlisted_splits"] == 1
    _, rows = market.query("SELECT symbol, date::VARCHAR, ratio, split_ratio FROM gaps")
    assert rows == [("UNLISTED", "2024-01-05", 0.5, 0.5)]
    # Prices are left exactly as the source gave them: flagged, never rewritten.
    _, closes = market.query("SELECT close FROM prices WHERE symbol = 'UNLISTED' ORDER BY date")
    assert [c[0] for c in closes] == [100, 100, 100, 50, 50, 50]


def test_a_symbol_on_two_exchanges_has_one_price_a_day(var):
    gap_fixture(var)
    _, rows = market.query(
        "SELECT exchange, count(*), min(close) FROM tradeable WHERE symbol = 'TWICE' GROUP BY 1"
    )
    assert rows == [("NASDAQ", 6, 31.0)]  # the listing that traded more
    _, dupes = market.query(
        "SELECT count(*) FROM "
        "(SELECT symbol, date FROM tradeable GROUP BY 1, 2 HAVING count(*) > 1)"
    )
    assert dupes == [(0,)]
