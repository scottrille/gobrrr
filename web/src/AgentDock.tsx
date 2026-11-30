import { useEffect, useRef, useState } from "react";
import { post, uploadFile, type AgentView, type Upload } from "./api";
import { Failure } from "./components";
import { ago, fileSize, fileSummary } from "./format";
import { useAction, useLoad } from "./hooks";

/** A file on its way to the agent: being sent, ready to go with the message, or refused. */
interface Attachment {
  key: string;
  name: string;
  size: number;
  upload?: Upload;
  failure?: string;
}

const MAX_ATTACHMENTS = 10;

/** What became of the files sent with a message. */
function Files({ files }: { files: Upload[] }) {
  if (files.length === 0) return null;
  return (
    <ul className="files">
      {files.map((file) => (
        <li key={file.id} className={file.problem ? "file file-unread" : "file"}>
          <span className="file-name">{file.name}</span>
          <span className="file-what">{fileSummary(file)}</span>
        </li>
      ))}
    </ul>
  );
}

const SUGGESTIONS = [
  "What changed since your last cycle?",
  "Which hypothesis has the best forward record, and do you trust it?",
  "I have an idea: stocks named in an 8-K about an executive leaving fall over the next week.",
];

/** The conversation with the agent. On screen on every page. */
export function AgentDock() {
  const [draft, setDraft] = useState("");
  const [waiting, setWaiting] = useState(false);
  const [attached, setAttached] = useState<Attachment[]>([]);
  const [dropping, setDropping] = useState(false);
  const picker = useRef<HTMLInputElement>(null);
  const serial = useRef(0);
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

  const sending = attached.some((file) => !file.upload && !file.failure);
  const ready = attached.flatMap((file) => (file.upload ? [file.upload.id] : []));

  /** Send files to the server as soon as they are chosen, so a problem shows before Send. */
  const attach = (chosen: FileList | File[] | null) => {
    const room = MAX_ATTACHMENTS - attached.length;
    const files = Array.from(chosen ?? []).slice(0, Math.max(0, room));
    for (const file of files) {
      const key = `a${(serial.current += 1)}`;
      setAttached((now) => [...now, { key, name: file.name, size: file.size }]);
      const settle = (change: Partial<Attachment>) =>
        setAttached((now) => now.map((item) => (item.key === key ? { ...item, ...change } : item)));
      uploadFile(file).then(
        (upload) => settle({ upload }),
        (reason: unknown) =>
          settle({ failure: reason instanceof Error ? reason.message : "It could not be sent." }),
      );
    }
  };

  const submit = (text: string) => {
    const trimmed = text.trim();
    if ((!trimmed && ready.length === 0) || sending || send.busy || running) return;
    send.run(
      () => post("/api/agent/chat", { text: trimmed, uploads: ready }),
      () => {
        setDraft("");
        setAttached([]);
        setWaiting(true);
        view.refresh();
      },
    );
  };

  const busyWith = running ? (running.kind === "cycle" ? "a research cycle" : "your message") : null;

  return (
    <aside
      className={dropping ? "dock dropping" : "dock"}
      aria-label="Conversation with the agent"
      onDragOver={(event) => {
        if (!event.dataTransfer.types.includes("Files")) return;
        event.preventDefault();
        setDropping(true);
      }}
      onDragLeave={(event) => {
        if (!event.currentTarget.contains(event.relatedTarget as Node | null)) setDropping(false);
      }}
      onDrop={(event) => {
        if (!event.dataTransfer.types.includes("Files")) return;
        event.preventDefault();
        setDropping(false);
        attach(event.dataTransfer.files);
      }}
    >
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
              what you suggest as a hypothesis and tells you what the backtest showed. Attach
              a spreadsheet, CSV or PDF and it can use the data.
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
            {message.text && <div className="said-text">{message.text}</div>}
            <Files files={message.files ?? []} />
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
          onPaste={(event) => {
            if (event.clipboardData.files.length > 0) {
              event.preventDefault();
              attach(event.clipboardData.files);
            }
          }}
        />
        {attached.length > 0 && (
          <ul className="files tray" aria-label="Files to send with this message">
            {attached.map((file) => (
              <li key={file.key} className={file.failure || file.upload?.problem ? "file file-unread" : "file"}>
                <span className="file-name">{file.name}</span>
                <span className="file-what" aria-live="polite">
                  {file.failure
                    ? `Not attached: ${file.failure}`
                    : file.upload
                      ? fileSummary(file.upload)
                      : `Sending ${fileSize(file.size)}`}
                </span>
                <button
                  type="button"
                  className="plain"
                  aria-label={`Remove ${file.name}`}
                  onClick={() => setAttached((now) => now.filter((item) => item.key !== file.key))}
                >
                  Remove
                </button>
              </li>
            ))}
          </ul>
        )}
        <input
          ref={picker}
          type="file"
          multiple
          hidden
          onChange={(event) => {
            attach(event.target.files);
            event.target.value = "";
          }}
        />
        <div className="dock-actions">
          <button
            type="button"
            disabled={attached.length >= MAX_ATTACHMENTS}
            onClick={() => picker.current?.click()}
          >
            Attach a file
          </button>
          <button
            type="submit"
            className="primary"
            disabled={(!draft.trim() && ready.length === 0) || sending || send.busy || Boolean(running)}
          >
            {running ? "Agent is working" : sending ? "Sending the file" : "Send to agent"}
          </button>
        </div>
        {dropping && <p className="drop-note">Drop the file to attach it</p>}
      </form>
    </aside>
  );
}
