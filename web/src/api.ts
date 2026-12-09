// The shapes the API returns, and the two functions that talk to it.

export interface Stats {
  trades: number;
  dates: number;
  mean_return?: number;
  median_return?: number;
  hit_rate?: number;
  mean_excess?: number;
  median_excess?: number;
  excess_hit_rate?: number;
  t_stat?: number | null;
}

export type Grade = "supported" | "weak" | "unsupported" | "invalid";
export type HypothesisStatus = "idea" | "active" | "paused" | "rejected";

export interface StudyResult {
  study_id?: number;
  horizon: number;
  entry: string;
  holdout_start: string;
  signals_not_completed: number;
  grade: Grade;
  flags: string[];
  caveats: string[];
  attempt: number;
  all: Stats;
  in_sample: Stats;
  out_of_sample: Stats;
  by_year: Record<string, Stats>;
}

export interface Study {
  id: number;
  created_at: string;
  signal_sql: string;
  horizon: number;
  entry: string;
  grade: Grade;
  result: StudyResult;
}

export interface Hypothesis {
  id: number;
  title: string;
  statement: string;
  status: HypothesisStatus;
  origin: "agent" | "human";
  horizon: number;
  entry: string;
  trigger_sql: string | null;
  holdout_start: string | null;
  created_at: string;
  updated_at: string;
  studies: number;
  latest_grade: Grade | null;
  backtest?: { all: Stats; in_sample: Stats; out_of_sample: Stats } | null;
  forward?: Stats;
  open?: number;
  pending?: number;
  closed?: number;
  realized_pnl?: number;
  unrealized_pnl?: number;
}

export interface LogEntry {
  at: string;
  author: string;
  kind: string;
  text: string;
}

export interface Bet {
  id: number;
  hypothesis_id: number;
  hypothesis: string;
  symbol: string;
  side: "long" | "short";
  notional: number;
  horizon: number;
  entry: string;
  origin: string;
  reason: string;
  status: "pending" | "open" | "closed" | "cancelled";
  placed_at: string;
  entry_date: string | null;
  entry_price: number | null;
  exit_date: string | null;
  exit_price: number | null;
  ret: number | null;
  excess: number | null;
  pnl: number | null;
  note: string;
  mark_price?: number;
  unrealized_ret?: number;
  unrealized_pnl?: number;
}

export interface HypothesisDetail extends Omit<Hypothesis, "studies" | "forward"> {
  forward: Stats | null;
  log: LogEntry[];
  studies: Study[];
  bets: Bet[];
}

export interface OwnerRequest {
  id: number;
  title: string;
  detail: string;
  created_at: string;
}

export interface JournalEntry {
  id: number;
  at: string;
  run_id: number | null;
  text: string;
}

export interface JobRun {
  id: number;
  at: string;
  job: string;
  ok: number;
  seconds: number;
  detail: string;
}

export interface AgentRun {
  id: number;
  kind: "cycle" | "chat";
  status: "running" | "ok" | "error" | "timeout";
  started_at: string;
  finished_at: string | null;
  turns: number | null;
  tool_calls: number;
  cost_usd: number | null;
  error: string;
}

export interface AgentState {
  enabled: boolean;
  cycle_minutes: number;
  running: { id: number; kind: string; started_at: string } | null;
  last_run: AgentRun | null;
}

export interface BookSummary {
  pending: number;
  open: number;
  closed: number;
  cancelled: number;
  realized_pnl: number;
  unrealized_pnl: number;
  hit_rate: number | null;
  mean_return: number | null;
  mean_excess: number | null;
  curve: Array<{ date: string; realized_pnl: number }>;
}

export interface Overview {
  now: string;
  market: {
    first_day: string | null;
    latest_day: string | null;
    final_day: string | null;
    trading_days: number;
    universe: number;
  } | null;
  book: BookSummary | null;
  hypotheses: Hypothesis[];
  sources: Record<string, number>;
  events_24h: number;
  events_total: number;
  requests: OwnerRequest[];
  journal: JournalEntry[];
  jobs: JobRun[];
  agent: AgentState;
}

export interface Source {
  id: number;
  slug: string;
  name: string;
  kind: string;
  status: "active" | "paused" | "needs_human" | "broken";
  interval_minutes: number;
  origin: string;
  rationale: string;
  last_ok_at: string | null;
  last_error: string | null;
  events: number;
  latest_event: string | null;
}

export interface SignalEvent {
  id: number;
  source: string;
  source_name: string;
  occurred_at: string;
  title: string;
  body: string;
  url: string;
  symbols: string[];
}

export interface UploadTable {
  name: string;
  sheet: string;
  columns: Array<{ name: string; type: string }>;
  row_count: number;
  date_column: string | null;
  date_note: string | null;
}

/** A file the owner handed to the agent, and what was made of it. */
export interface Upload {
  id: number;
  name: string;
  size: number;
  kind: "csv" | "xlsx" | "pdf" | "text" | "binary";
  text_chars: number;
  problem: string | null;
  created_at: string;
  tables: UploadTable[];
  duplicate?: boolean;
}

export interface Message {
  id: number;
  at: string;
  role: "human" | "agent";
  text: string;
  files: Upload[];
}

export interface AgentView extends AgentState {
  messages: Message[];
  runs: AgentRun[];
  journal: JournalEntry[];
  activity: Array<{ at: string; kind: "tool" | "text"; text: string }>;
}

export interface Setting {
  key: string;
  value: string | number | boolean;
  default: string | number | boolean;
}

export interface SymbolPrices {
  symbol: string;
  name: string | null;
  exchange: string | null;
  bars: Array<{ date: string; open: number; high: number; low: number; close: number }>;
}

export class ApiError extends Error {}

async function read<T>(response: Response): Promise<T> {
  let body: unknown = null;
  try {
    body = await response.json();
  } catch {
    // Fall through to the status-based message below.
  }
  if (!response.ok) {
    const record = (body ?? {}) as { error?: unknown; detail?: unknown };
    const message =
      typeof record.error === "string"
        ? record.error
        : response.status === 422
          ? "Some of what you entered is not valid. Check the fields and try again."
          : `The server answered ${response.status}.`;
    throw new ApiError(message);
  }
  return body as T;
}

export async function get<T>(path: string): Promise<T> {
  return read<T>(await fetch(path, { headers: { Accept: "application/json" } }));
}

/** Every change goes out as JSON with the header the server requires of its own UI. */
export async function post<T>(path: string, body: unknown = {}): Promise<T> {
  return read<T>(
    await fetch(path, {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Gobrrr": "1" },
      body: JSON.stringify(body),
    }),
  );
}

/** The server's limit on one file. Checked here first so a large file fails at once. */
export const MAX_UPLOAD_BYTES = 25 * 1024 * 1024;

function asBase64(file: File): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onerror = () => reject(new Error(`${file.name} could not be read from this device.`));
    reader.onload = () => {
      const url = String(reader.result);
      resolve(url.slice(url.indexOf(",") + 1));
    };
    reader.readAsDataURL(file);
  });
}

/** Send one file. It travels as base64 inside JSON, like every other change. */
export async function uploadFile(file: File): Promise<Upload> {
  if (file.size === 0) throw new Error(`${file.name} is empty.`);
  if (file.size > MAX_UPLOAD_BYTES) throw new Error(`${file.name} is over 25 MB.`);
  return post<Upload>("/api/uploads", { name: file.name, data: await asBase64(file) });
}
