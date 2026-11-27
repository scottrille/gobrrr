import { useState } from "react";
import { post, type AgentView, type Setting } from "../api";
import { Empty, Failure, Section, StatusTag } from "../components";
import { ago, clock } from "../format";
import { useAction, useLoad } from "../hooks";

const LABELS: Record<string, { label: string; help: string }> = {
  "agent.enabled": {
    label: "Run research cycles on a schedule",
    help: "Each cycle uses your Claude subscription. Off until you turn it on.",
  },
  "agent.cycle_minutes": { label: "Minutes between cycles", help: "" },
  "agent.model": {
    label: "Model",
    help: "Leave empty for the claude command's own default. For example: opus, sonnet, haiku.",
  },
  "agent.timeout_minutes": { label: "Stop a run after this many minutes", help: "" },
  "schedule.sources": { label: "Fetch signal sources as they come due", help: "" },
  "schedule.market_times": {
    label: "Refresh prices and settle bets at (New York time, weekdays)",
    help: "Comma separated, like 08:00,15:40,18:30.",
  },
  "schedule.market_days": { label: "Days re-checked on each price refresh", help: "" },
};
// Which program runs as the agent is set from the command line only, never from a web page.
const HIDDEN = new Set(["agent.claude_bin"]);

function SettingRow({ setting, onSaved }: { setting: Setting; onSaved: () => void }) {
  const [value, setValue] = useState(String(setting.value));
  const save = useAction();
  const meta = LABELS[setting.key] ?? { label: setting.key, help: "" };
  const submit = (next: string) => save.run(() => post("/api/settings", { key: setting.key, value: next }), onSaved);

  if (typeof setting.default === "boolean") {
    return (
      <div className="setting">
        <label className="check">
          <input
            type="checkbox"
            checked={setting.value === true}
            disabled={save.busy}
            onChange={(event) => submit(String(event.target.checked))}
          />
          {meta.label}
        </label>
        {meta.help && <small>{meta.help}</small>}
        <Failure message={save.failure} />
      </div>
    );
  }
  return (
    <form
      className="setting"
      onSubmit={(event) => {
        event.preventDefault();
        submit(value);
      }}
    >
      <label>
        {meta.label}
        <span className="setting-field">
          <input value={value} onChange={(event) => setValue(event.target.value)} />
          <button type="submit" disabled={save.busy || value === String(setting.value)}>
            Save
          </button>
        </span>
      </label>
      {meta.help && <small>{meta.help}</small>}
      <Failure message={save.failure} />
    </form>
  );
}

export function AgentPage() {
  const view = useLoad<AgentView>("/api/agent", 5);
  const settings = useLoad<{ settings: Setting[] }>("/api/settings", 60);
  const start = useAction();
  const data = view.data;

  return (
    <>
      <h1>Agent</h1>
      <p className="lede">
        It reads the signals, proposes and tests hypotheses, and places virtual bets. It works
        only through a fixed set of tools: it cannot run commands or read files on this machine.
      </p>
      <Failure message={view.error ?? start.failure} />
      <p className="actions">
        <button
          type="button"
          className="primary"
          disabled={start.busy || Boolean(data?.running)}
          onClick={() => start.run(() => post("/api/agent/cycle"), view.refresh)}
        >
          {data?.running ? "A run is in progress" : "Run a research cycle now"}
        </button>
      </p>

      <Section title="Journal">
        {data && data.journal.length === 0 ? (
          <Empty>Empty. The agent writes here at the end of every cycle.</Empty>
        ) : (
          <ul className="journal long">
            {(data?.journal ?? []).map((entry) => (
              <li key={entry.id}>
                <time dateTime={entry.at}>{clock(entry.at)}</time>
                <p>{entry.text}</p>
              </li>
            ))}
          </ul>
        )}
      </Section>

      <Section title="Runs">
        {data && data.runs.length === 0 ? (
          <Empty>No runs yet.</Empty>
        ) : (
          <div className="table-wrap">
            <table>
              <thead>
                <tr>
                  <th scope="col">Started</th>
                  <th scope="col">Kind</th>
                  <th scope="col">Result</th>
                  <th scope="col">Tool calls</th>
                  <th scope="col">Turns</th>
                </tr>
              </thead>
              <tbody>
                {(data?.runs ?? []).map((run) => (
                  <tr key={run.id}>
                    <th scope="row">{ago(run.started_at)}</th>
                    <td>{run.kind === "cycle" ? "research cycle" : "chat reply"}</td>
                    <td>
                      <StatusTag status={run.status} />
                      {run.error && <small>{run.error}</small>}
                    </td>
                    <td className="num">{run.tool_calls}</td>
                    <td className="num">{run.turns ?? ""}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </Section>

      <Section title="Settings">
        <Failure message={settings.error} />
        <div className="settings">
          {(settings.data?.settings ?? [])
            .filter((setting) => !HIDDEN.has(setting.key))
            .map((setting) => (
              <SettingRow key={`${setting.key}:${String(setting.value)}`} setting={setting} onSaved={settings.refresh} />
            ))}
        </div>
      </Section>
    </>
  );
}
