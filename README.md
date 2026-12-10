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
  FRED macro series, a calendar almanac) fetched on a schedule into an event store.
  `brrr source seed` registers 35 sources and files requests for what needs you. The 13 FRED
  series wait for `FRED_API_KEY`, and each brings up to ten years of first-release history.

- **Hypotheses and backtests.** A hypothesis is written down, then tested with an event
  study: the return after each signal, against SPY, with the last 30 percent of history held
  out. Every study is recorded, and each result is graded supported, weak or unsupported.

- **The simulated book.** Bets of virtual dollars on active hypotheses, filled at the next
  open or close after they are placed and held a fixed number of sessions. Each hypothesis
  gets a forward record to set beside its backtest. A hypothesis with a signal query places
  its own bets when the query fires.

- **The agent.** A headless `claude -p` run per research cycle or chat message, using your
  Claude subscription. It works only through a fixed set of typed tools (sources, events,
  SQL, hypotheses, studies, bets, requests to you, a journal) plus web search and fetch. It
  has no shell and no file access. Its instructions are in `agent/PLAYBOOK.md`.
- **Your files.** Any file can be uploaded for the agent. A CSV or an Excel sheet becomes a
  table that hypotheses can query; a PDF or text file becomes text it can read. The agent
  never touches the file itself. Attach files in the chat panel (button, drag and drop, or
  paste); the Agent page lists them with their table names and the column that dates each
  table's rows, which is yours to set.

- **The scheduler.** `brrr run` fetches sources as they come due, refreshes prices and
  settles the book at set New York times on weekdays, and runs agent cycles if you turn them
  on. The agent is off by default, because each cycle spends Claude usage.

- **The web UI.** `make serve` opens it on http://localhost:8377. One screen shows which
  hypotheses are holding up, with the conversation with the agent beside it on every page.

## Setup

Needs [uv](https://docs.astral.sh/uv/), Node 24, an EODData API key, and the `claude` command
signed in to your subscription.

```
echo "EODDATA_API_KEY=..." > .env.secret
echo "FRED_API_KEY=..." >> .env.secret    # optional: macro series from FRED
echo "SEC_EDGAR_CONTACT=you@example.com" >> .env.secret    # optional: sent to sec.gov only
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

The agent:

```
uv run brrr agent cycle                  # one research cycle, now
uv run brrr agent chat "What have you found about insider buying?"
uv run brrr agent journal                # what it wrote about its runs
uv run brrr config agent.model opus      # default is the claude CLI's own default
```

Running unattended:

```
make run                                  # the scheduler, in the foreground
uv run brrr config                        # every setting and its value
uv run brrr config agent.enabled true     # let it run research cycles
uv run brrr config agent.cycle_minutes 120
```

A signal query returns `date`, `symbol` and optionally `side`. It can read `prices`,
`tradeable`, `indices`, `calendar`, `universe`, `almanac`, `events` and `event_symbols`.

The UI:

```
make serve        # builds the UI, then runs it with the API and the scheduler
```

Open http://localhost:8377. It listens on this machine only.

- **Desk**: where things stand, every live hypothesis with its evidence strip, what the agent
  needs from you, and its latest journal entry.
- **Hypotheses**: write one down, backtest it, start or stop betting on it, read its history.
- **Signals**: what came in, by source, symbol or text, and the health of each source.
- **The book**: every bet, realized profit over time, and price charts with entries and exits.
- **Agent**: its journal and runs, a button to run a cycle now, and the settings.

The evidence strip on each hypothesis plots average return per trade on one axis around
zero: a small grey circle for SPY on the same bets, a bold circle for the backtest over the
whole history, and a solid diamond for live bets. The line between the circles is the edge
over SPY. Hovering a mark shows its value.

`make help` lists every target. `make check` is what CI runs.

## Data

| View | Contents |
|---|---|
| `prices` | exchange, symbol, date, open, high, low, close, volume (split adjusted), raw_close, split_factor |
| `calendar` | days on which SPY traded |
| `universe` | the tradeable set, ranked by dollar volume |
| `splits` | the splits the build applied |
| `gaps` | overnight jumps that look like splits the source never listed |
| `tradeable` | `prices` for US listings, which is what a bet can be placed on |
| `indices` | `prices` for index and breadth series, usable as signals only |
| `almanac` | calendar facts for each trading day |
| `events` | recorded signals, with `known_date` for use in studies |
| `event_symbols` | events unnested to one row per symbol |

The price history has known gaps (survivorship, no dividend adjustment). They are listed in
`CLAUDE.md` under "Honest backtests".

## License

MIT; see `LICENSE`.
