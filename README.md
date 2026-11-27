# gobrrr

Find relationships between public signals and later stock moves, and test them with a
simulated trading book. No real money is involved. See `PLAN.md` for the full description
and `CLAUDE.md` for the rules this repo is built under.

## Status

Built so far:

- **Market data.** `brrr data backfill` downloads about 10 years of daily quotes for NYSE,
  NASDAQ, AMEX and the INDEX exchange from EODData. The build repairs split adjustment,
  derives the trading calendar from SPY, and selects a tradeable universe: US listings at $5
  or more with a 20 day average dollar volume of $25M or more.
- **Signal sources.** A registry of sources (RSS and Atom feeds, JSON APIs, SEC EDGAR filings,
  a calendar almanac) fetched on a schedule into an event store. `brrr source seed` registers
  22 working sources, and files requests for the ones that need a key from you.

Still to come: hypotheses and backtests, the simulated book, the agent, and the web UI.

## Setup

Needs [uv](https://docs.astral.sh/uv/) and an EODData API key.

```
echo "EODDATA_API_KEY=..." > .env.secret
make setup
make backfill     # about an hour the first time
make status
```

Then, for example:

```
uv run brrr sql "SELECT symbol, name, dollar_volume FROM universe ORDER BY rank LIMIT 10"
```

Signals:

```
uv run brrr source seed          # register the starting catalog
make sources                     # fetch every source that is due
uv run brrr events --since 6h    # what came in
uv run brrr request list         # what the system needs from you
```

`make help` lists every target. `make check` is what CI runs.

## Data

| View | Contents |
|---|---|
| `prices` | exchange, symbol, date, open, high, low, close, volume (split adjusted), raw_close, split_factor |
| `calendar` | days on which SPY traded |
| `universe` | the tradeable set, ranked by dollar volume |
| `splits` | the splits the build applied |

The price history has known gaps (survivorship, no dividend adjustment). They are listed in
`CLAUDE.md` under "Honest backtests".
