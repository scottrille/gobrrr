"""Paths and secrets. Everything derived lives under var/, which is never committed."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# Exchanges whose symbols can be traded on the simulated book. EODData files NYSE Arca
# listings (SPY and most ETFs) under AMEX.
US_EXCHANGES = ("NYSE", "NASDAQ", "AMEX")
# Indices and breadth series: signal input only, never traded.
INDEX_EXCHANGE = "INDEX"
ALL_EXCHANGES = (*US_EXCHANGES, INDEX_EXCHANGE)

# The symbol that defines the trading calendar and the benchmark for excess returns.
BENCHMARK = ("AMEX", "SPY")


@dataclass(frozen=True)
class Paths:
    var: Path
    seed: Path

    @property
    def raw(self) -> Path:
        """One gzipped API response per exchange per day, kept so builds never refetch."""
        return self.var / "raw"

    @property
    def quotes(self) -> Path:
        """Unadjusted quotes compiled to one parquet file per exchange per year."""
        return self.var / "quotes"

    @property
    def ref(self) -> Path:
        return self.var / "ref"

    @property
    def prices(self) -> Path:
        return self.var / "prices.parquet"

    @property
    def calendar(self) -> Path:
        return self.var / "calendar.parquet"

    @property
    def universe(self) -> Path:
        return self.var / "universe.parquet"

    @property
    def applied_splits(self) -> Path:
        return self.var / "applied_splits.parquet"

    @property
    def gaps(self) -> Path:
        """Overnight jumps that look like splits the source never listed."""
        return self.var / "gaps.parquet"

    @property
    def uploads(self) -> Path:
        """Files the owner handed to the agent, and the tables and text made from them."""
        return self.var / "uploads"

    @property
    def build_info(self) -> Path:
        return self.var / "build.json"

    @property
    def state(self) -> Path:
        """SQLite: sources, events, and everything else the system records about itself."""
        return self.var / "state.db"


def paths() -> Paths:
    """Read on every call so tests can redirect it with environment variables."""
    return Paths(
        var=Path(os.environ.get("GOBRRR_VAR", ROOT / "var")),
        seed=Path(os.environ.get("GOBRRR_SEED", ROOT / "data")),
    )


def secrets_file() -> Path:
    """Where secrets are kept. Tests point this away from the real file."""
    return Path(os.environ.get("GOBRRR_SECRETS_FILE", ROOT / ".env.secret"))


def secret(name: str) -> str:
    """Return a secret from the environment, falling back to the secrets file."""
    value = os.environ.get(name)
    if value:
        return value
    env_file = secrets_file()
    if env_file.exists():
        for line in env_file.read_text().splitlines():
            key, sep, val = line.strip().partition("=")
            if sep and key.strip() == name and val.strip().strip("'\""):
                return val.strip().strip("'\"")
    raise RuntimeError(f"{name} is not set in the environment or in .env.secret")


def has_secret(name: str) -> bool:
    try:
        secret(name)
    except RuntimeError:
        return False
    return True
