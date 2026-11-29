"""The starting set of signal sources. Every entry was fetched successfully on 2026-11-27.

This is a seed, not a boundary: the agent adds sources of its own, and anything it cannot
reach without a key or a login becomes a request to the owner instead of an entry here.
"""

from __future__ import annotations

from typing import Any


def _rss(slug: str, name: str, url: str, minutes: int, why: str) -> dict[str, Any]:
    return {
        "slug": slug,
        "name": name,
        "kind": "rss",
        "config": {"url": url},
        "interval_minutes": minutes,
        "rationale": why,
    }


def _edgar(form: str, minutes: int, why: str) -> dict[str, Any]:
    return {
        "slug": "sec-" + form.lower().replace(" ", "-").replace("/", "-"),
        "name": f"SEC EDGAR {form} filings",
        "kind": "edgar",
        "config": {"form": form},
        "interval_minutes": minutes,
        "rationale": why,
    }


def _fred(series: str, name: str, minutes: int, why: str) -> dict[str, Any]:
    return {
        "slug": "fred-" + series.lower(),
        "name": f"FRED: {name}",
        "kind": "fred",
        "config": {"series": series},
        "interval_minutes": minutes,
        "rationale": why,
        # Seeded as needs_human until this secret is present.
        "needs": "FRED_API_KEY",
    }


CATALOG: list[dict[str, Any]] = [
    # Company filings
    _edgar("8-K", 5, "Material events: earnings, guidance, executive departures, deals."),
    _edgar("4", 10, "Insider buys and sells, reported within two business days."),
    _edgar("SCHEDULE 13D", 30, "Activist stakes above 5 percent."),
    # Government and regulators
    _rss(
        "fed-press",
        "Federal Reserve press releases",
        "https://www.federalreserve.gov/feeds/press_all.xml",
        15,
        "Rate decisions, statements and bank regulation.",
    ),
    _rss(
        "whitehouse-actions",
        "White House presidential actions",
        "https://www.whitehouse.gov/presidential-actions/feed/",
        15,
        "Executive orders and proclamations: tariffs, sanctions, industry policy.",
    ),
    _rss(
        "whitehouse-news",
        "White House news",
        "https://www.whitehouse.gov/news/feed/",
        30,
        "Administration statements and announcements.",
    ),
    _rss(
        "trump-truth-social",
        "Trump Truth Social posts (trumpstruth.org archive)",
        "https://trumpstruth.org/feed",
        5,
        "Posts by the president that name companies, sectors or trade partners.",
    ),
    _rss(
        "sec-press",
        "SEC press releases",
        "https://www.sec.gov/news/pressreleases.rss",
        30,
        "Enforcement actions and rule changes.",
    ),
    _rss(
        "bls-releases",
        "BLS latest releases",
        "https://www.bls.gov/feed/bls_latest.rss",
        30,
        "Jobs, CPI and PPI releases.",
    ),
    _rss(
        "fda-press",
        "FDA press releases",
        "https://www.fda.gov/about-fda/contact-fda/stay-informed/rss-feeds/press-releases/rss.xml",
        30,
        "Drug approvals, recalls and safety warnings.",
    ),
    _rss(
        "ftc-press",
        "FTC press releases",
        "https://www.ftc.gov/feeds/press-release.xml",
        60,
        "Merger challenges and antitrust actions.",
    ),
    _rss(
        "doj-press",
        "Department of Justice press releases",
        "https://www.justice.gov/news/rss?type=press_release&m=1",
        60,
        "Indictments, settlements and antitrust suits involving companies.",
    ),
    _rss(
        "cftc-press",
        "CFTC press releases",
        "https://www.cftc.gov/RSS/RSSGP/rssgp.xml",
        120,
        "Derivatives enforcement and rule changes.",
    ),
    _rss(
        "ecb-press",
        "ECB press releases",
        "https://www.ecb.europa.eu/rss/press.html",
        60,
        "Euro area rate decisions, which move US markets before the open.",
    ),
    _rss(
        "eia-today",
        "EIA Today in Energy",
        "https://www.eia.gov/rss/todayinenergy.xml",
        240,
        "Energy supply and demand notes.",
    ),
    # News and attention
    _rss(
        "gnews-guidance",
        "Google News: earnings guidance",
        "https://news.google.com/rss/search?q=%22raises+guidance%22+OR+%22cuts+guidance%22+OR+%22lowers+guidance%22&hl=en-US&gl=US&ceid=US:en",
        30,
        "Headlines about companies changing their outlook.",
    ),
    _rss(
        "gnews-layoffs",
        "Google News: layoffs",
        "https://news.google.com/rss/search?q=layoffs+OR+%22job+cuts%22&hl=en-US&gl=US&ceid=US:en",
        60,
        "Announced job cuts by company.",
    ),
    _rss(
        "hn-frontpage",
        "Hacker News front page",
        "https://hnrss.org/frontpage",
        30,
        "What technologists are paying attention to: outages, launches, breaches.",
    ),
    # Prediction markets
    {
        "slug": "polymarket-top",
        "name": "Polymarket most traded markets (daily snapshot)",
        "kind": "json",
        "config": {
            "url": "https://gamma-api.polymarket.com/markets?limit=50&active=true&closed=false&order=volume24hr&ascending=false",
            "items": "",
            "uid": "{id}:{_today}",
            "title": "{question}",
            "link": "https://polymarket.com/market/{slug}",
            "data": ["outcomes", "outcomePrices", "volume24hr", "liquidity", "endDate"],
        },
        "interval_minutes": 360,
        "rationale": "Crowd odds on rate cuts, elections and policy, as they shift day to day.",
    },
    # The physical world
    {
        "slug": "usgs-quakes",
        "name": "USGS earthquakes, magnitude 4.5 and up",
        "kind": "json",
        "config": {
            "url": "https://earthquake.usgs.gov/earthquakes/feed/v1.0/summary/4.5_day.geojson",
            "items": "features",
            "uid": "{id}",
            "title": "{properties.title}",
            "link": "{properties.url}",
            "time": "properties.time",
            "time_format": "epoch_ms",
            "data": ["properties.mag", "properties.place", "properties.tsunami"],
        },
        "interval_minutes": 60,
        "rationale": "Large quakes near supply chains, insurers and chip fabs.",
    },
    {
        "slug": "noaa-kp-index",
        "name": "NOAA planetary Kp index (geomagnetic activity)",
        "kind": "json",
        "config": {
            "url": "https://services.swpc.noaa.gov/products/noaa-planetary-k-index.json",
            "items": "",
            "uid": "{time_tag}",
            "title": "Planetary Kp index {Kp}",
            "time": "time_tag",
            "data": ["Kp", "a_running", "station_count"],
        },
        "interval_minutes": 180,
        "rationale": "Geomagnetic storms have been linked to investor mood in published work.",
    },
    {
        "slug": "almanac",
        "name": "Almanac (weekday, options expiry, moon phase)",
        "kind": "almanac",
        "config": {},
        "interval_minutes": 360,
        "rationale": "Calendar effects: turn of the month, expiry weeks, lunar cycle.",
    },
    # Macro series from FRED, each with ten years of first-release values and dates
    _fred("DGS10", "10-year Treasury yield", 360, "The discount rate for everything else."),
    _fred("DGS2", "2-year Treasury yield", 360, "The market's read of the Fed's next moves."),
    _fred(
        "T10Y2Y", "10-year minus 2-year Treasury spread", 360, "Curve inversions and steepening."
    ),
    _fred("BAMLH0A0HYM2", "High-yield bond spread", 360, "Credit stress tends to lead equities."),
    _fred("VIXCLS", "VIX close", 360, "Implied volatility: fear spikes and complacency."),
    _fred("DTWEXBGS", "Broad trade-weighted dollar index", 360, "Dollar strength hits exporters."),
    _fred("DCOILWTICO", "WTI crude oil price", 360, "Energy costs and energy-sector revenue."),
    _fred("ICSA", "Initial jobless claims", 360, "The most timely weekly read on layoffs."),
    _fred("NFCI", "Chicago Fed financial conditions index", 360, "Tightening or loosening credit."),
    _fred("UNRATE", "Unemployment rate", 720, "The monthly jobs report's headline number."),
    _fred("PAYEMS", "Nonfarm payrolls", 720, "The monthly jobs report's other headline."),
    _fred("CPIAUCSL", "Consumer price index", 720, "Inflation surprises move rate expectations."),
    _fred("UMCSENT", "Michigan consumer sentiment", 720, "Household mood ahead of spending."),
]

# Sources that were tried and need something from the owner before they can be used.
# An entry with "secret" is asked for only while that secret is missing.
NEEDS_HUMAN: list[dict[str, str]] = [
    {
        "title": "FRED API key for macro series",
        "detail": "The St. Louis Fed's FRED API has yields, spreads, claims and hundreds of "
        "other series, with revision history. It needs a free key from "
        "https://fred.stlouisfed.org/docs/api/api_key.html. Add it to .env.secret as "
        "FRED_API_KEY, then run `brrr source seed` to switch the FRED sources on.",
        "secret": "FRED_API_KEY",
    },
    {
        "title": "Contact address for SEC EDGAR requests",
        "detail": "The SEC asks automated clients to identify themselves with a contact email "
        "in the User-Agent. Requests use a generic name without one and work, but may be "
        "throttled. Add the address to .env.secret as SEC_EDGAR_CONTACT. It is sent to "
        "sec.gov and nowhere else.",
        "secret": "SEC_EDGAR_CONTACT",
    },
    {
        "title": "Reddit API credentials",
        "detail": "Reddit's public feeds for r/wallstreetbets returned 404 to this client. "
        "Reading it needs an app registered at https://www.reddit.com/prefs/apps "
        "(client id and secret).",
    },
    {
        "title": "Kalshi market selection",
        "detail": "Kalshi's public market list is readable without a key, but the default "
        "listing is dominated by sports parlays. A useful source needs a chosen set of "
        "economic and policy series. Say if there are series you care about.",
    },
    {
        "title": "X (Twitter) API access",
        "detail": "Posts by executives and officials on X are not readable without a paid "
        "API plan. Decide whether it is worth a subscription.",
    },
]
