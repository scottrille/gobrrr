import { useEffect, useRef, useState } from "react";
import { post, type AgentView } from "./api";
import { Failure } from "./components";
import { ago } from "./format";
import { useAction, useLoad } from "./hooks";

const SUGGESTIONS = [
  "What changed since your last cycle?",
  "Which hypothesis has the best forward record, and do you trust it?",
  "I have an idea: stocks named in an 8-K about an executive leaving fall over the next week.",
];

/** The conversation with the agent. On screen on every page. */
export function AgentDock() {
  const [draft, setDraft] = useState("");
  const [waiting, setWaiting] = useState(false);
  const view = useLoad<AgentView>("/api/agent", waiting ? 2 : 10);
  const send = useAction();
  const end = useRef<HTMLDivElement>(null);
  const running = view.data?.running ?? null;
  const messages = view.data?.messages ?? [];

  // Poll quickly from the moment a message is sent until the run it started has finished.
  useEffect(() => {
    if (waiting && view.data && !running && messages[messages.length - 1]?.role === "agent") {
      setWaiting(false);
    }
  }, [waiting, view.data, running, messages]);
  useEffect(() => {
    if (running) setWaiting(true);
  }, [running]);

  const lastId = messages[messages.length - 1]?.id ?? 0;
  const activity = view.data?.activity.length ?? 0;
  useEffect(() => {
    end.current?.scrollIntoView({ block: "end" });
  }, [lastId, activity, waiting]);

  const submit = (text: string) => {
    const trimmed = text.trim();
    if (!trimmed || send.busy || running) return;
    send.run(
      () => post("/api/agent/chat", { text: trimmed }),
      () => {
        setDraft("");
        setWaiting(true);
        view.refresh();
      },
    );
  };

  const busyWith = running ? (running.kind === "cycle" ? "a research cycle" : "your message") : null;

  return (
    <aside className="dock" aria-label="Conversation with the agent">
      <header className="dock-head">
        <h2>Agent</h2>
        <p className={running ? "dock-state live" : "dock-state"}>
          {running
            ? `Working on ${busyWith}`
            : view.data?.enabled
              ? `Idle. Runs a cycle every ${view.data.cycle_minutes} min`
              : "Idle. Scheduled cycles are off"}
        </p>
      </header>

      <div className="dock-log">
        {view.data && messages.length === 0 && (
          <div className="dock-start">
            <p>
              Ask what it has found, question a result, or hand it an idea to test. It records
              what you suggest as a hypothesis and tells you what the backtest showed.
            </p>
            {SUGGESTIONS.map((line) => (
              <button key={line} type="button" className="suggestion" onClick={() => setDraft(line)}>
                {line}
              </button>
            ))}
          </div>
        )}
        {messages.map((message) => (
          <article key={message.id} className={`said said-${message.role}`}>
            <p className="said-who">
              {message.role === "human" ? "You" : "Agent"}
              <time dateTime={message.at}>{ago(message.at)}</time>
            </p>
            <div className="said-text">{message.text}</div>
          </article>
        ))}
        {(running || waiting) && (
          <article className="said said-agent working" aria-live="polite">
            <p className="said-who">Agent</p>
            <ol className="steps">
              {(view.data?.activity ?? []).slice(-8).map((step, index) => (
                <li key={`${step.at}-${index}`} className={`step step-${step.kind}`}>
                  {step.kind === "tool" ? `used ${step.text.replace(/_/g, " ")}` : step.text}
                </li>
              ))}
              <li className="step step-now">working</li>
            </ol>
          </article>
        )}
        <div ref={end} />
      </div>

      <form
        className="dock-form"
        onSubmit={(event) => {
          event.preventDefault();
          submit(draft);
        }}
      >
        <Failure message={send.failure ?? view.error} />
        <label htmlFor="say" className="visually-hidden">
          Message to the agent
        </label>
        <textarea
          id="say"
          rows={3}
          value={draft}
          placeholder={running ? "Write now, send when it has finished" : "Ask, challenge, or suggest a signal"}
          onChange={(event) => setDraft(event.target.value)}
          onKeyDown={(event) => {
            if (event.key === "Enter" && !event.shiftKey) {
              event.preventDefault();
              submit(draft);
            }
          }}
        />
        <button type="submit" className="primary" disabled={!draft.trim() || send.busy || Boolean(running)}>
          {running ? "Agent is working" : "Send to agent"}
        </button>
      </form>
    </aside>
  );
}
