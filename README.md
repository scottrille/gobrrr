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

- **Hypotheses and backtests.** A hypothesis is written down, then tested with an event
  study: the return after each signal, against SPY, with the last 30 percent of history held
  out. Every study is recorded, and each result is graded supported, weak or unsupported.

- **The simulated book.** Bets of virtual dollars on active hypotheses, filled at the next
  open or close after they are placed and held a fixed number of sessions. Each hypothesis
  gets a forward record to set beside its backtest. A hypothesis with a signal query places
  its own bets when the query fires.

Still to come: the agent and the web UI.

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

Hypotheses:

```
uv run brrr hypothesis add --title "Full moon dip" --horizon 3 --entry close \
    --statement "SPY is weak in the three sessions after a full moon" \
    --sql "SELECT date, 'SPY' AS symbol, 'short' AS side FROM almanac WHERE moon_phase = 'full'"
uv run brrr study --hypothesis 1
uv run brrr hypothesis show 1
```

Bets:

```
uv run brrr hypothesis status 1 active --reason "worth a forward test"
uv run brrr bet place --hypothesis 1 --symbol SPY --side short --reason "full moon tonight"
uv run brrr book settle --triggers    # place trigger bets, then fill and close what is due
uv run brrr book summary
```

A signal query returns `date`, `symbol` and optionally `side`. It can read `prices`,
`tradeable`, `indices`, `calendar`, `universe`, `almanac`, `events` and `event_symbols`.

`make help` lists every target. `make check` is what CI runs.

## Data

| View | Contents |
|---|---|
| `prices` | exchange, symbol, date, open, high, low, close, volume (split adjusted), raw_close, split_factor |
| `calendar` | days on which SPY traded |
| `universe` | the tradeable set, ranked by dollar volume |
| `splits` | the splits the build applied |
| `tradeable` | `prices` for US listings, which is what a bet can be placed on |
| `indices` | `prices` for index and breadth series, usable as signals only |
| `almanac` | calendar facts for each trading day |
| `events` | recorded signals, with `known_date` for use in studies |
| `event_symbols` | events unnested to one row per symbol |

The price history has known gaps (survivorship, no dividend adjustment). They are listed in
`CLAUDE.md` under "Honest backtests".
