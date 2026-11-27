"""EODData API client: rate limited, retried, and careful never to leak the API key.

The key travels as a query parameter, so any URL in a log line or an exception message
would expose it. Errors raised here name the request path only.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from typing import Any

import httpx

from gobrrr.config import secret

BASE_URL = "https://api.eoddata.com"
# The subscription allows 200 calls a minute. Stay under it.
DEFAULT_PER_MINUTE = 150
RETRY_STATUSES = {429, 500, 502, 503, 504}


class EodError(RuntimeError):
    pass


class EodAuthError(EodError):
    """401. Also what the API returns for dates older than the subscription allows."""


class RateLimiter:
    """Spaces calls evenly so no rolling minute exceeds the limit. Thread safe."""

    def __init__(
        self,
        per_minute: float,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.interval = 60.0 / per_minute
        self._clock = clock
        self._sleep = sleep
        self._lock = threading.Lock()
        self._next = 0.0

    def wait(self) -> None:
        with self._lock:
            now = self._clock()
            slot = max(now, self._next)
            self._next = slot + self.interval
        if slot > now:
            self._sleep(slot - now)


class EodClient:
    def __init__(
        self,
        api_key: str | None = None,
        per_minute: float = DEFAULT_PER_MINUTE,
        transport: httpx.BaseTransport | None = None,
        retries: int = 4,
        backoff: float = 2.0,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._key = api_key or secret("EODDATA_API_KEY")
        self._http = httpx.Client(base_url=BASE_URL, timeout=60.0, transport=transport)
        self._limiter = RateLimiter(per_minute, sleep=sleep)
        self._retries = retries
        self._backoff = backoff
        self._sleep = sleep
        self.calls = 0

    def close(self) -> None:
        self._http.close()

    def get(self, path: str, **params: str) -> Any:
        """GET a path and return the decoded JSON. An empty body or a 404 decodes to []."""
        problem = "no attempt made"
        for attempt in range(self._retries + 1):
            if attempt:
                self._sleep(self._backoff * 2 ** (attempt - 1))
            self._limiter.wait()
            self.calls += 1
            try:
                response = self._http.get(path, params={**params, "apiKey": self._key})
            except httpx.HTTPError as exc:
                # Not chained: the original message carries the full URL and the key.
                problem = type(exc).__name__
                continue
            if response.status_code == 401:
                raise EodAuthError(f"{path}: 401 (bad key, or date outside the subscription)")
            if response.status_code == 404:
                # How the API says "no data": a market holiday, or a symbol with no splits.
                return []
            if response.status_code in RETRY_STATUSES:
                problem = f"HTTP {response.status_code}"
                continue
            if response.status_code != 200:
                raise EodError(f"{path}: HTTP {response.status_code}")
            if not response.content.strip():
                return []
            try:
                return response.json()
            except ValueError:
                raise EodError(f"{path}: response was not JSON") from None
        raise EodError(f"{path}: gave up after {self._retries + 1} attempts ({problem})")

    # Typed wrappers for the endpoints the ingest uses.

    def quotes_for_day(self, exchange: str, day: str) -> list[dict[str, Any]]:
        """Every daily quote on an exchange for one YYYY-MM-DD date."""
        return self.get(f"/Quote/List/{exchange}", DateStamp=day)

    def symbols(self, exchange: str) -> list[dict[str, Any]]:
        return self.get(f"/Symbol/List/{exchange}")

    def recent_splits(self, exchange: str) -> list[dict[str, Any]]:
        """Splits on an exchange over roughly the last three months only."""
        return self.get(f"/Splits/List/{exchange}")

    def symbol_splits(self, exchange: str, symbol: str) -> list[dict[str, Any]]:
        """The full split history of one symbol."""
        return self.get(f"/Splits/List/{exchange}/{symbol}")
