import { post, type Hypothesis, type Overview } from "../api";
import {
  Curve,
  Empty,
  EvidenceKey,
  EvidenceStrip,
  Failure,
  GradeTag,
  Money,
  Pct,
  Section,
  sharedScale,
  StatusTag,
} from "../components";
import { ago, count, dollars } from "../format";
import { useAction, type Loaded } from "../hooks";

/** One sentence that says where things stand, written from the numbers. */
function headline(overview: Overview): string {
  const live = overview.hypotheses.filter((h) => h.status === "active").length;
  const ideas = overview.hypotheses.filter((h) => h.status === "idea").length;
  const book = overview.book;
  if (!overview.market) {
    return "No price history yet. Run `make backfill`, then come back.";
  }
  if (overview.hypotheses.length === 0) {
    return "Nothing is being tested yet. Suggest a signal to the agent, or let it run a cycle.";
  }
  const parts = [
    live
      ? `${count(live, "hypothesis is", "hypotheses are")} being tested with live bets`
      : `No hypothesis is live yet, and ${count(ideas, "idea is", "ideas are")} waiting`,
  ];
  if (book && book.closed > 0) {
    const direction = book.realized_pnl >= 0 ? "up" : "down";
    parts.push(
      `the book is ${direction} ${dollars(Math.abs(book.realized_pnl)).replace("+", "")} on ${count(book.closed, "closed bet")}`,
    );
  } else if (book && book.open + book.pending > 0) {
    parts.push(`${count(book.open + book.pending, "bet is", "bets are")} open and none has closed`);
  } else {
    parts.push("no bet has been placed");
  }
  return `${parts.join(", and ")}.`;
}

export function Ledger({ hypotheses }: { hypotheses: Hypothesis[] }) {
  if (hypotheses.length === 0) {
    return (
      <Empty>
        No hypotheses yet. Tell the agent an idea in the panel on the right, or add one under
        Hypotheses.
      </Empty>
    );
  }
  const scale = sharedScale(
    hypotheses,
    hypotheses.map((h) => ({ inSample: h.backtest?.in_sample, outOfSample: h.backtest?.out_of_sample })),
  );
  const order = { active: 0, idea: 1, paused: 2, rejected: 3 } as const;
  const rows = [...hypotheses].sort((a, b) => order[a.status] - order[b.status] || b.id - a.id);
  return (
    <>
      <EvidenceKey scale={scale} />
      <ol className="ledger">
        {rows.map((h) => (
          <li key={h.id} className={`ledger-row is-${h.status}`}>
            <a className="ledger-title" href={`#/hypotheses/${h.id}`}>
              {h.title}
            </a>
            <p className="ledger-meta">
              <StatusTag status={h.status} />
              <GradeTag grade={h.latest_grade} />
              <span className="quiet">
                {h.origin === "human" ? "yours" : "the agent's"}, holds {count(h.horizon, "session")}
              </span>
            </p>
            <EvidenceStrip
              scale={scale}
              evidence={{
                inSample: h.backtest?.in_sample,
                outOfSample: h.backtest?.out_of_sample,
                forward: h.forward,
              }}
            />
            <p className="ledger-forward">
              {h.forward && h.forward.trades > 0 ? (
                <>
                  <Pct value={h.forward.mean_excess} /> over SPY on {count(h.forward.trades, "bet")}
                </>
              ) : (
                <span className="quiet">
                  {(h.open ?? 0) + (h.pending ?? 0) > 0
                    ? `${count((h.open ?? 0) + (h.pending ?? 0), "bet")} still running`
                    : "no bets yet"}
                </span>
              )}
            </p>
            <p className="ledger-pnl">
              <Money value={h.closed ? h.realized_pnl : null} />
            </p>
          </li>
        ))}
      </ol>
    </>
  );
}

export function Desk({ overview }: { overview: Loaded<Overview> }) {
  const resolve = useAction();
  const data = overview.data;
  if (!data) return <Failure message={overview.error} />;
  const sources = Object.entries(data.sources);
  const unhealthy = (data.sources.broken ?? 0) + (data.sources.needs_human ?? 0);

  return (
    <>
      <h1 className="headline">{headline(data)}</h1>
      <Failure message={overview.error} />

      <Section title="Hypotheses" aside={<a href="#/hypotheses">All hypotheses</a>}>
        <Ledger hypotheses={data.hypotheses.filter((h) => h.status !== "rejected")} />
      </Section>

      <div className="split">
        <Section title="Needs you">
          <Failure message={resolve.failure} />
          {data.requests.length === 0 ? (
            <Empty>Nothing. The agent files a request here when it needs a key or a decision.</Empty>
          ) : (
            <ul className="requests">
              {data.requests.map((request) => (
                <li key={request.id}>
                  <h3>{request.title}</h3>
                  <p>{request.detail}</p>
                  <p className="actions">
                    <button
                      type="button"
                      disabled={resolve.busy}
                      onClick={() =>
                        resolve.run(
                          () => post(`/api/requests/${request.id}/resolve`, { status: "done" }),
                          overview.refresh,
                        )
                      }
                    >
                      Mark done
                    </button>
                    <button
                      type="button"
                      className="plain"
                      disabled={resolve.busy}
                      onClick={() =>
                        resolve.run(
                          () => post(`/api/requests/${request.id}/resolve`, { status: "declined" }),
                          overview.refresh,
                        )
                      }
                    >
                      Decline
                    </button>
                  </p>
                </li>
              ))}
            </ul>
          )}
        </Section>

        <Section title="From the agent's journal" aside={<a href="#/agent">Agent</a>}>
          {data.journal.length === 0 ? (
            <Empty>
              It writes an entry at the end of each research cycle. None has run yet.
            </Empty>
          ) : (
            <ul className="journal">
              {data.journal.slice(0, 3).map((entry) => (
                <li key={entry.id}>
                  <time dateTime={entry.at}>{ago(entry.at)}</time>
                  <p>{entry.text}</p>
                </li>
              ))}
            </ul>
          )}
        </Section>
      </div>

      <div className="split">
        <Section title="Realized profit" aside={<a href="#/book">The book</a>}>
          <Curve points={data.book?.curve ?? []} />
        </Section>

        <Section title="Running">
          <dl className="facts">
            <dt>Prices</dt>
            <dd>
              {data.market
                ? `${count(data.market.universe, "symbol")}, through ${data.market.latest_day}`
                : "not built"}
            </dd>
            <dt>Signals</dt>
            <dd>
              {count(data.events_24h, "event")} in the last day from{" "}
              {count(data.sources.active ?? 0, "source")}
              {unhealthy > 0 && (
                <>
                  {" "}
                  <a href="#/signals" className="loss">
                    ({unhealthy} need attention)
                  </a>
                </>
              )}
              {sources.length === 0 && " (none registered)"}
            </dd>
            <dt>Last jobs</dt>
            <dd>
              {data.jobs.length === 0
                ? "the scheduler has not run"
                : data.jobs.slice(0, 3).map((job) => (
                    <span key={job.id} className={job.ok ? "job" : "job loss"} title={job.detail}>
                      {job.job} {job.ok ? "ran" : "failed"} {ago(job.at)}
                    </span>
                  ))}
            </dd>
          </dl>
        </Section>
      </div>
    </>
  );
}
