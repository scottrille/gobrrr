import { useState } from "react";
import { post, type SignalEvent, type Source } from "../api";
import { Empty, Failure, Section, StatusTag } from "../components";
import { ago, count, safeUrl } from "../format";
import { useAction, useLoad } from "../hooks";

function AddFeed({ onAdded }: { onAdded: () => void }) {
  const [form, setForm] = useState({ name: "", url: "", why: "" });
  const add = useAction();
  const slug = form.name
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, "-")
    .replace(/^-+|-+$/g, "")
    .slice(0, 60);
  return (
    <form
      className="form"
      onSubmit={(event) => {
        event.preventDefault();
        add.run(
          () =>
            post("/api/sources", {
              slug,
              name: form.name,
              kind: "rss",
              config: { url: form.url },
              rationale: form.why,
            }),
          () => {
            setForm({ name: "", url: "", why: "" });
            onAdded();
          },
        );
      }}
    >
      <div className="form-row">
        <label>
          Name
          <input value={form.name} onChange={(e) => setForm({ ...form, name: e.target.value })} required />
        </label>
        <label>
          RSS or Atom address
          <input type="url" value={form.url} onChange={(e) => setForm({ ...form, url: e.target.value })} required placeholder="https://" />
        </label>
      </div>
      <label>
        Why it might predict anything
        <input value={form.why} onChange={(e) => setForm({ ...form, why: e.target.value })} />
      </label>
      <Failure message={add.failure} />
      <p className="actions">
        <button type="submit" disabled={add.busy || slug.length < 2}>
          Add feed
        </button>
        <span className="quiet">For anything other than a feed, describe it to the agent.</span>
      </p>
    </form>
  );
}

export function Signals() {
  const sources = useLoad<{ sources: Source[] }>("/api/sources", 30);
  const [filter, setFilter] = useState({ source: "", symbol: "", q: "" });
  const query = new URLSearchParams(
    Object.entries(filter).filter(([, value]) => value.trim() !== ""),
  ).toString();
  const events = useLoad<{ events: SignalEvent[] }>(`/api/events?${query}`, 30);
  const act = useAction();
  const list = sources.data?.sources ?? [];
  const troubled = list.filter((s) => s.status === "broken" || s.status === "needs_human");

  return (
    <>
      <h1>Signals</h1>
      <p className="lede">
        Everything the system watches, and what has come in. Text here is from the outside world
        and is shown exactly as received.
      </p>
      <Failure message={sources.error ?? act.failure} />

      <Section title="What came in">
        <form className="filters" onSubmit={(event) => event.preventDefault()}>
          <label>
            Source
            <select value={filter.source} onChange={(e) => setFilter({ ...filter, source: e.target.value })}>
              <option value="">All sources</option>
              {list.map((source) => (
                <option key={source.id} value={source.slug}>
                  {source.name}
                </option>
              ))}
            </select>
          </label>
          <label>
            Symbol
            <input value={filter.symbol} onChange={(e) => setFilter({ ...filter, symbol: e.target.value })} placeholder="TSLA" size={8} />
          </label>
          <label>
            Text
            <input value={filter.q} onChange={(e) => setFilter({ ...filter, q: e.target.value })} placeholder="guidance" />
          </label>
        </form>
        <Failure message={events.error} />
        {events.data && events.data.events.length === 0 && (
          <Empty>Nothing matches. Clear a filter, or fetch a source above.</Empty>
        )}
        <ol className="events">
          {(events.data?.events ?? []).map((event) => {
            const href = safeUrl(event.url);
            return (
              <li key={event.id}>
                <p className="event-meta">
                  <time dateTime={event.occurred_at}>{ago(event.occurred_at)}</time>
                  <span>{event.source_name}</span>
                  {event.symbols.map((symbol) => (
                    <a key={symbol} className="ticker" href={`#/symbol/${symbol}`}>
                      {symbol}
                    </a>
                  ))}
                </p>
                <h3>
                  {href ? (
                    <a href={href} target="_blank" rel="noopener noreferrer">
                      {event.title}
                    </a>
                  ) : (
                    event.title
                  )}
                </h3>
                {event.body && <p className="event-body">{event.body}</p>}
              </li>
            );
          })}
        </ol>
      </Section>

      <Section title={`Sources (${list.length})`}>
        {troubled.length > 0 && (
          <p className="failure">
            {count(troubled.length, "source needs", "sources need")} attention:{" "}
            {troubled.map((s) => s.name).join(", ")}.
          </p>
        )}
        {list.length === 0 ? (
          <Empty>
            No sources registered. Run <code>uv run brrr source seed</code> to add the starting
            set, or add a feed below.
          </Empty>
        ) : (
          <div className="table-wrap">
            <table>
              <thead>
                <tr>
                  <th scope="col">Source</th>
                  <th scope="col">State</th>
                  <th scope="col">Events</th>
                  <th scope="col">Latest</th>
                  <th scope="col">Checked</th>
                  <th scope="col">
                    <span className="visually-hidden">Actions</span>
                  </th>
                </tr>
              </thead>
              <tbody>
                {list.map((source) => (
                  <tr key={source.id}>
                    <th scope="row">
                      <button type="button" className="link" onClick={() => setFilter({ ...filter, source: source.slug })}>
                        {source.name}
                      </button>
                      <small>
                        {source.rationale}
                        {source.last_error ? ` Last error: ${source.last_error}` : ""}
                      </small>
                    </th>
                    <td>
                      <StatusTag status={source.status} />
                    </td>
                    <td className="num">{source.events.toLocaleString("en-US")}</td>
                    <td className="num">{source.latest_event ? ago(source.latest_event) : ""}</td>
                    <td className="num">
                      {ago(source.last_ok_at)}, every {source.interval_minutes} min
                    </td>
                    <td className="row-actions">
                      <button
                        type="button"
                        className="plain"
                        disabled={act.busy}
                        onClick={() => act.run(() => post(`/api/sources/${source.slug}/run`), sources.refresh)}
                      >
                        Fetch now
                      </button>
                      <button
                        type="button"
                        className="plain"
                        disabled={act.busy}
                        onClick={() =>
                          act.run(
                            () =>
                              post(`/api/sources/${source.slug}/status`, {
                                status: source.status === "active" ? "paused" : "active",
                              }),
                            sources.refresh,
                          )
                        }
                      >
                        {source.status === "active" ? "Pause" : "Resume"}
                      </button>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
        <details>
          <summary>Add a feed</summary>
          <AddFeed onAdded={sources.refresh} />
        </details>
      </Section>
    </>
  );
}
