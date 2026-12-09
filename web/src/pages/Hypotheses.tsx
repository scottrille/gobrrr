import { useState } from "react";
import {
  post,
  type HypothesisDetail,
  type HypothesisStatus,
  type Overview,
  type Stats,
  type StudyResult,
} from "../api";
import {
  Empty,
  EvidenceKey,
  EvidenceStrip,
  evidenceValues,
  Failure,
  GradeTag,
  Money,
  Pct,
  Section,
  StatusTag,
} from "../components";
import { ago, clock, count, evidenceScale } from "../format";
import { useAction, useLoad, type Loaded } from "../hooks";
import { Ledger } from "./Desk";

function SuggestForm({ onAdded }: { onAdded: () => void }) {
  const [open, setOpen] = useState(false);
  const [form, setForm] = useState({ title: "", statement: "", horizon: "5", entry: "next_open", sql: "" });
  const add = useAction();
  const set = (key: keyof typeof form) => (event: { target: { value: string } }) =>
    setForm((current) => ({ ...current, [key]: event.target.value }));

  if (!open) {
    return (
      <button type="button" className="primary" onClick={() => setOpen(true)}>
        Write down a hypothesis
      </button>
    );
  }
  return (
    <form
      className="form"
      onSubmit={(event) => {
        event.preventDefault();
        add.run(
          () =>
            post("/api/hypotheses", {
              title: form.title,
              statement: form.statement,
              horizon: Number(form.horizon),
              entry: form.entry,
              trigger_sql: form.sql,
            }),
          () => {
            setOpen(false);
            setForm({ title: "", statement: "", horizon: "5", entry: "next_open", sql: "" });
            onAdded();
          },
        );
      }}
    >
      <label>
        Name
        <input value={form.title} onChange={set("title")} required maxLength={200} />
      </label>
      <label>
        The claim: if these signals occur, then this outcome is likely
        <textarea value={form.statement} onChange={set("statement")} required rows={3} />
      </label>
      <div className="form-row">
        <label>
          Sessions held
          <input type="number" min={1} max={252} value={form.horizon} onChange={set("horizon")} required />
        </label>
        <label>
          Enters at
          <select value={form.entry} onChange={set("entry")}>
            <option value="next_open">the next open after the signal</option>
            <option value="close">the close of the signal day</option>
          </select>
        </label>
      </div>
      <label>
        Signal query, if the signal can be computed (optional)
        <textarea
          className="code"
          value={form.sql}
          onChange={set("sql")}
          rows={3}
          placeholder="SELECT date, 'SPY' AS symbol, 'short' AS side FROM almanac WHERE moon_phase = 'full'"
        />
        <small>
          Returns date, symbol and optionally side. With a query the hypothesis can be backtested
          and places its own bets. Without one, the agent judges the signal case by case.
        </small>
      </label>
      <Failure message={add.failure} />
      <p className="actions">
        <button type="submit" className="primary" disabled={add.busy}>
          Record hypothesis
        </button>
        <button type="button" className="plain" onClick={() => setOpen(false)}>
          Cancel
        </button>
      </p>
    </form>
  );
}

export function Hypotheses({ overview }: { overview: Loaded<Overview> }) {
  const all = overview.data?.hypotheses ?? [];
  const rejected = all.filter((h) => h.status === "rejected");
  return (
    <>
      <h1>Hypotheses</h1>
      <p className="lede">
        Each one is a claim written down before it was tested. The strip shows whether history
        backs it and whether its live bets agree.
      </p>
      <SuggestForm onAdded={overview.refresh} />
      <Failure message={overview.error} />
      <Section title="Live and waiting">
        <Ledger hypotheses={all.filter((h) => h.status !== "rejected")} />
      </Section>
      {rejected.length > 0 && (
        <Section title={`Rejected (${rejected.length})`}>
          <Ledger hypotheses={rejected} />
        </Section>
      )}
    </>
  );
}

function StatRow({ label, stats }: { label: string; stats: Stats }) {
  return (
    <tr>
      <th scope="row">{label}</th>
      <td className="num">{stats.trades}</td>
      <td className="num">{stats.dates}</td>
      <td>
        <Pct value={stats.mean_return} />
      </td>
      <td>
        <Pct value={stats.mean_excess} />
      </td>
      <td className="num">
        {stats.excess_hit_rate === undefined ? "" : `${Math.round(stats.excess_hit_rate * 100)}%`}
      </td>
      <td className="num">{stats.t_stat === null || stats.t_stat === undefined ? "" : stats.t_stat.toFixed(2)}</td>
    </tr>
  );
}

function StudyTable({ result, forward }: { result: StudyResult; forward?: Stats }) {
  return (
    <div className="table-wrap">
      <table className="stats">
        <thead>
          <tr>
            <th scope="col">Period</th>
            <th scope="col">Trades</th>
            <th scope="col">Days</th>
            <th scope="col">Mean return</th>
            <th scope="col">Over SPY</th>
            <th scope="col">Beat SPY</th>
            <th scope="col">t</th>
          </tr>
        </thead>
        <tbody>
          <StatRow label="Whole backtest" stats={result.all} />
          <StatRow label={`Earlier part (before ${result.holdout_start})`} stats={result.in_sample} />
          <StatRow label={`Later part (from ${result.holdout_start})`} stats={result.out_of_sample} />
          {forward && forward.trades > 0 && <StatRow label="Live bets" stats={forward} />}
          {Object.entries(result.by_year).map(([year, stats]) => (
            <StatRow key={year} label={year} stats={stats} />
          ))}
        </tbody>
      </table>
    </div>
  );
}

const NEXT_STATUS: Record<HypothesisStatus, Array<{ to: HypothesisStatus; label: string }>> = {
  idea: [
    { to: "active", label: "Start betting on it" },
    { to: "rejected", label: "Reject" },
  ],
  active: [
    { to: "paused", label: "Pause" },
    { to: "rejected", label: "Reject" },
  ],
  paused: [
    { to: "active", label: "Resume" },
    { to: "rejected", label: "Reject" },
  ],
  rejected: [{ to: "idea", label: "Reopen as an idea" }],
};

export function HypothesisPage({ id, onChange }: { id: string; onChange: () => void }) {
  const detail = useLoad<HypothesisDetail>(`/api/hypotheses/${encodeURIComponent(id)}`);
  const act = useAction();
  const [reason, setReason] = useState("");
  const [note, setNote] = useState("");
  const h = detail.data;
  if (!h) return <Failure message={detail.error} />;

  const done = () => {
    detail.refresh();
    onChange();
  };
  const current = h.studies.filter(
    (s) => s.signal_sql === h.trigger_sql && s.horizon === h.horizon && s.entry === h.entry,
  );
  const latest = current[current.length - 1]?.result;
  const forward = h.forward ?? undefined;
  const evidence = { backtest: latest?.all, forward };
  const scale = evidenceScale(evidenceValues(evidence));

  return (
    <>
      <p className="crumb">
        <a href="#/hypotheses">Hypotheses</a>
      </p>
      <h1>{h.title}</h1>
      <p className="lede">{h.statement}</p>
      <p className="ledger-meta">
        <StatusTag status={h.status} />
        <GradeTag grade={latest?.grade ?? null} />
        <span className="quiet">
          {h.origin === "human" ? "Yours" : "The agent's"}, recorded {ago(h.created_at)}. Holds{" "}
          {count(h.horizon, "session")}, entering at{" "}
          {h.entry === "close" ? "the close of the signal day" : "the next open"}.
        </span>
      </p>

      <Section title="Evidence">
        <EvidenceKey scale={scale} />
        <EvidenceStrip evidence={evidence} scale={scale} />
        {latest ? (
          <>
            <StudyTable result={latest} forward={forward} />
            <p className="quiet">
              The grade asks more than a good average. The history is cut at {latest.holdout_start},
              and the later part has to beat SPY on its own and point the same way as the earlier
              part. An edge that shows in only one stretch of years is more likely luck.
            </p>
            {latest.flags.length > 0 && (
              <ul className="flags">
                {latest.flags.map((flag) => (
                  <li key={flag}>{flag}</li>
                ))}
              </ul>
            )}
            <p className="quiet">
              Backtested {count(h.studies.length, "time")}. {latest.caveats.join(" ")}
            </p>
          </>
        ) : h.trigger_sql ? (
          <Empty>
            {h.studies.length > 0
              ? "The definition changed since the last backtest. Run it again."
              : "Not backtested yet."}
          </Empty>
        ) : (
          <Empty>
            This hypothesis has no signal query, so it cannot be backtested. Its live bets are its
            only evidence.
          </Empty>
        )}
        <Failure message={act.failure} />
        <p className="actions">
          {h.trigger_sql && (
            <button
              type="button"
              disabled={act.busy}
              onClick={() => act.run(() => post(`/api/hypotheses/${h.id}/study`), done)}
            >
              {act.busy ? "Running backtest" : "Run backtest"}
            </button>
          )}
        </p>
      </Section>

      <Section title="Decide">
        <label>
          Reason (kept in the log)
          <input value={reason} onChange={(event) => setReason(event.target.value)} maxLength={2000} />
        </label>
        <p className="actions">
          {NEXT_STATUS[h.status].map((step) => (
            <button
              key={step.to}
              type="button"
              disabled={act.busy || !reason.trim()}
              onClick={() =>
                act.run(
                  () => post(`/api/hypotheses/${h.id}/status`, { status: step.to, reason }),
                  () => {
                    setReason("");
                    done();
                  },
                )
              }
            >
              {step.label}
            </button>
          ))}
        </p>
      </Section>

      {h.trigger_sql && (
        <Section title="Signal query">
          <pre className="code">{h.trigger_sql}</pre>
        </Section>
      )}

      <Section title={`Bets (${h.bets.length})`}>
        {h.bets.length === 0 ? (
          <Empty>
            None yet. {h.status === "active" ? "A bet appears when its signal fires." : "Bets need an active hypothesis."}
          </Empty>
        ) : (
          <div className="table-wrap">
            <table>
              <thead>
                <tr>
                  <th scope="col">Symbol</th>
                  <th scope="col">Side</th>
                  <th scope="col">State</th>
                  <th scope="col">In</th>
                  <th scope="col">Out</th>
                  <th scope="col">Return</th>
                  <th scope="col">Over SPY</th>
                  <th scope="col">Profit</th>
                </tr>
              </thead>
              <tbody>
                {h.bets.map((bet) => (
                  <tr key={bet.id}>
                    <th scope="row">
                      <a href={`#/symbol/${bet.symbol}/${bet.id}`}>{bet.symbol}</a>
                    </th>
                    <td>{bet.side}</td>
                    <td>
                      <StatusTag status={bet.status} />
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
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </Section>

      <Section title="History">
        <ol className="log">
          {h.log.map((entry, index) => (
            <li key={`${entry.at}-${index}`}>
              <time dateTime={entry.at}>{clock(entry.at)}</time>
              <span className="log-who">
                {entry.author === "human" ? "you" : entry.author}, {entry.kind}
              </span>
              <p>{entry.text}</p>
            </li>
          ))}
        </ol>
        <form
          className="inline-form"
          onSubmit={(event) => {
            event.preventDefault();
            act.run(
              () => post(`/api/hypotheses/${h.id}/note`, { text: note }),
              () => {
                setNote("");
                detail.refresh();
              },
            );
          }}
        >
          <label htmlFor="note" className="visually-hidden">
            Add a note
          </label>
          <input id="note" value={note} onChange={(event) => setNote(event.target.value)} placeholder="Add a note to the history" />
          <button type="submit" disabled={act.busy || !note.trim()}>
            Add note
          </button>
        </form>
      </Section>
    </>
  );
}
