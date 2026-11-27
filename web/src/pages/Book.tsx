import { useState } from "react";
import { post, type Bet, type Overview, type SymbolPrices } from "../api";
import { Curve, Empty, Failure, Money, Pct, PriceChart, Section, StatusTag, type PriceMark } from "../components";
import { count } from "../format";
import { useAction, useLoad, type Loaded } from "../hooks";

const STATES = ["", "open", "pending", "closed", "cancelled"] as const;

export function Book({ overview }: { overview: Loaded<Overview> }) {
  const [status, setStatus] = useState<(typeof STATES)[number]>("");
  const bets = useLoad<{ bets: Bet[] }>(`/api/bets?status=${status}`);
  const act = useAction();
  const book = overview.data?.book;
  const list = bets.data?.bets ?? [];

  return (
    <>
      <h1>The book</h1>
      <p className="lede">
        Every bet is virtual dollars, a fixed stake, filled at the first open or close after it
        was placed. No money moves.
      </p>
      <Failure message={bets.error ?? act.failure} />

      {book && (
        <dl className="totals">
          <div>
            <dt>Realized</dt>
            <dd>
              <Money value={book.closed ? book.realized_pnl : null} />
            </dd>
          </div>
          <div>
            <dt>Open bets, marked to the last close</dt>
            <dd>
              <Money value={book.open ? book.unrealized_pnl : null} />
            </dd>
          </div>
          <div>
            <dt>Bets that made money</dt>
            <dd className="num">
              {book.hit_rate === null ? <span className="quiet">none closed</span> : `${Math.round(book.hit_rate * 100)}% of ${book.closed}`}
            </dd>
          </div>
          <div>
            <dt>Average return over SPY</dt>
            <dd>{book.mean_excess === null ? <span className="quiet">none closed</span> : <Pct value={book.mean_excess} />}</dd>
          </div>
        </dl>
      )}

      <Section title="Realized profit">
        <Curve points={book?.curve ?? []} />
      </Section>

      <Section
        title="Bets"
        aside={
          <label className="inline-label">
            Show
            <select value={status} onChange={(event) => setStatus(event.target.value as (typeof STATES)[number])}>
              {STATES.map((state) => (
                <option key={state} value={state}>
                  {state === "" ? "all" : state}
                </option>
              ))}
            </select>
          </label>
        }
      >
        {bets.data && list.length === 0 ? (
          <Empty>
            No {status} bets. A bet is placed when an active hypothesis's signal fires, or when the
            agent sees its signal in the news.
          </Empty>
        ) : (
          <div className="table-wrap">
            <table>
              <thead>
                <tr>
                  <th scope="col">Symbol</th>
                  <th scope="col">Side</th>
                  <th scope="col">Hypothesis</th>
                  <th scope="col">State</th>
                  <th scope="col">In</th>
                  <th scope="col">Out</th>
                  <th scope="col">Return</th>
                  <th scope="col">Over SPY</th>
                  <th scope="col">Profit</th>
                  <th scope="col">
                    <span className="visually-hidden">Actions</span>
                  </th>
                </tr>
              </thead>
              <tbody>
                {list.map((bet) => (
                  <tr key={bet.id}>
                    <th scope="row">
                      <a href={`#/symbol/${bet.symbol}/${bet.id}`}>{bet.symbol}</a>
                      <small>{bet.reason}</small>
                    </th>
                    <td>{bet.side}</td>
                    <td>
                      <a href={`#/hypotheses/${bet.hypothesis_id}`}>{bet.hypothesis}</a>
                    </td>
                    <td>
                      <StatusTag status={bet.status} />
                      {bet.note && <small>{bet.note}</small>}
                    </td>
                    <td className="num">{bet.entry_date ?? ""}</td>
                    <td className="num">{bet.exit_date ?? ""}</td>
                    <td>
                      <Pct value={bet.status === "closed" ? bet.ret : bet.unrealized_ret} />
                    </td>
                    <td>
                      <Pct value={bet.excess} />
                    </td>
                    <td>
                      <Money value={bet.status === "closed" ? bet.pnl : (bet.unrealized_pnl ?? null)} />
                    </td>
                    <td className="row-actions">
                      {(bet.status === "open" || bet.status === "pending") && (
                        <button
                          type="button"
                          className="plain"
                          disabled={act.busy}
                          onClick={() => {
                            const reason = window.prompt(
                              bet.status === "pending"
                                ? "Cancel this bet before it fills. Why?"
                                : "End this bet at the next close. Why?",
                            );
                            if (reason?.trim()) {
                              act.run(() => post(`/api/bets/${bet.id}/close`, { reason }), () => {
                                bets.refresh();
                                overview.refresh();
                              });
                            }
                          }}
                        >
                          {bet.status === "pending" ? "Cancel" : "End early"}
                        </button>
                      )}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </Section>
    </>
  );
}

export function SymbolPage({ symbol, betId }: { symbol: string; betId?: string }) {
  const prices = useLoad<SymbolPrices>(`/api/symbols/${encodeURIComponent(symbol)}?days=250`, 120);
  const bets = useLoad<{ bets: Bet[] }>("/api/bets?status=", 60);
  const data = prices.data;
  const mine = (bets.data?.bets ?? []).filter((bet) => bet.symbol === symbol.toUpperCase());
  const shown = betId ? mine.filter((bet) => String(bet.id) === betId) : mine;
  const marks: PriceMark[] = shown.flatMap((bet) => [
    ...(bet.entry_date ? [{ date: bet.entry_date, kind: "entry" as const, side: bet.side }] : []),
    ...(bet.exit_date ? [{ date: bet.exit_date, kind: "exit" as const, side: bet.side }] : []),
  ]);

  return (
    <>
      <p className="crumb">
        <a href="#/book">The book</a>
      </p>
      <h1>
        {symbol.toUpperCase()}
        {data?.name ? <span className="h1-sub"> {data.name}</span> : null}
      </h1>
      <Failure message={prices.error} />
      {data && (
        <Section title={`Daily closes, last ${count(data.bars.length, "session")}`}>
          <PriceChart bars={data.bars} marks={marks} />
          <p className="quiet">
            Split adjusted, without dividends. Hollow markers are entries, filled markers are
            exits.
          </p>
        </Section>
      )}
      <Section title={`Bets on ${symbol.toUpperCase()} (${mine.length})`}>
        {mine.length === 0 ? (
          <Empty>No bet has been placed on this symbol.</Empty>
        ) : (
          <ul className="plain-list">
            {mine.map((bet) => (
              <li key={bet.id}>
                <StatusTag status={bet.status} /> {bet.side} for{" "}
                <a href={`#/hypotheses/${bet.hypothesis_id}`}>{bet.hypothesis}</a>
                {bet.entry_date ? `, in ${bet.entry_date}` : ""}
                {bet.exit_date ? `, out ${bet.exit_date}` : ""}{" "}
                <Pct value={bet.status === "closed" ? bet.ret : bet.unrealized_ret} />
              </li>
            ))}
          </ul>
        )}
      </Section>
    </>
  );
}
