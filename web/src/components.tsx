import type { ReactNode } from "react";
import type { Grade, Hypothesis, Stats } from "./api";
import { axisPosition, evidenceScale, linePoints, percent, tone } from "./format";

// ---------------------------------------------------------------- the evidence strip

const STRIP_WIDTH = 240;
const STRIP_HEIGHT = 30;
const STRIP_PAD = 10;

function x(value: number, scale: number): number {
  return STRIP_PAD + axisPosition(value, scale) * (STRIP_WIDTH - 2 * STRIP_PAD);
}

export interface Evidence {
  inSample?: Stats;
  outOfSample?: Stats;
  forward?: Stats;
}

/** Mean excess returns a strip can show, for working out a shared scale. */
export function evidenceValues(evidence: Evidence): Array<number | undefined> {
  return [
    evidence.inSample?.mean_excess,
    evidence.outOfSample?.mean_excess,
    evidence.forward?.mean_excess,
  ];
}

/**
 * Where the evidence for a hypothesis sits around zero: the backtest shaped on history
 * (hollow), the backtest on held-out history (ring), and what its bets have actually done
 * (solid). When the solid mark sits with the ring, forward results agree with the backtest.
 */
export function EvidenceStrip({ evidence, scale }: { evidence: Evidence; scale: number }) {
  const middle = STRIP_HEIGHT / 2;
  const marks = [
    { key: "in", stats: evidence.inSample, label: "in sample" },
    { key: "out", stats: evidence.outOfSample, label: "out of sample" },
    { key: "fwd", stats: evidence.forward, label: "forward" },
  ].filter((mark) => mark.stats?.mean_excess !== undefined && mark.stats.trades > 0);
  const out = evidence.outOfSample?.trades ? evidence.outOfSample.mean_excess : undefined;
  const forward = evidence.forward?.trades ? evidence.forward.mean_excess : undefined;
  const summary = marks.length
    ? marks.map((m) => `${m.label} ${percent(m.stats?.mean_excess)}`).join(", ")
    : "no evidence yet";

  return (
    <svg
      className="strip"
      width={STRIP_WIDTH}
      height={STRIP_HEIGHT}
      viewBox={`0 0 ${STRIP_WIDTH} ${STRIP_HEIGHT}`}
      role="img"
      aria-label={`Mean excess return over SPY: ${summary}`}
    >
      <line className="strip-axis" x1={STRIP_PAD} x2={STRIP_WIDTH - STRIP_PAD} y1={middle} y2={middle} />
      <line className="strip-zero" x1={STRIP_WIDTH / 2} x2={STRIP_WIDTH / 2} y1={4} y2={STRIP_HEIGHT - 4} />
      {out !== undefined && forward !== undefined && (
        <line className="strip-drift" x1={x(out, scale)} x2={x(forward, scale)} y1={middle} y2={middle} />
      )}
      {evidence.inSample?.trades && evidence.inSample.mean_excess !== undefined ? (
        <circle className="strip-in" cx={x(evidence.inSample.mean_excess, scale)} cy={middle} r={4} />
      ) : null}
      {out !== undefined && <circle className="strip-out" cx={x(out, scale)} cy={middle} r={5.5} />}
      {forward !== undefined && (
        <rect
          className={`strip-fwd ${tone(forward)}`}
          x={x(forward, scale) - 4.5}
          y={middle - 4.5}
          width={9}
          height={9}
          transform={`rotate(45 ${x(forward, scale)} ${middle})`}
        />
      )}
    </svg>
  );
}

export function EvidenceKey({ scale }: { scale: number }) {
  return (
    <p className="strip-key">
      <span>
        <i className="key-in" /> backtest, in sample
      </span>
      <span>
        <i className="key-out" /> backtest, held out
      </span>
      <span>
        <i className="key-fwd" /> live bets
      </span>
      <span className="quiet">
        mean return over SPY, axis from {percent(-scale, 1)} to {percent(scale, 1)}
      </span>
    </p>
  );
}

/** The scale shared by every strip in a list, so rows can be compared by eye. */
export function sharedScale(hypotheses: Hypothesis[], extra: Evidence[] = []): number {
  return evidenceScale([
    ...hypotheses.map((h) => h.forward?.mean_excess),
    ...extra.flatMap(evidenceValues),
  ]);
}

// --------------------------------------------------------------------- small pieces

const GRADE_WORDS: Record<Grade, string> = {
  supported: "Backtest supports it",
  weak: "Backtest is thin",
  unsupported: "Backtest does not support it",
  invalid: "Backtest is invalid",
};

export function GradeTag({ grade }: { grade: Grade | null }) {
  if (!grade) return <span className="tag tag-none">Not backtested</span>;
  return <span className={`tag tag-${grade}`}>{GRADE_WORDS[grade]}</span>;
}

export function StatusTag({ status }: { status: string }) {
  return <span className={`status status-${status}`}>{status.replace("_", " ")}</span>;
}

export function Money({ value }: { value: number | null | undefined }) {
  if (value === null || value === undefined) return <span className="quiet">none yet</span>;
  const sign = value > 0 ? "+" : value < 0 ? "−" : "";
  return (
    <span className={`num ${tone(value)}`}>
      {sign}${Math.abs(Math.round(value)).toLocaleString("en-US")}
    </span>
  );
}

export function Pct({ value, digits = 2 }: { value: number | null | undefined; digits?: number }) {
  if (value === null || value === undefined) return <span className="quiet"> </span>;
  return <span className={`num ${tone(value)}`}>{percent(value, digits)}</span>;
}

export function Failure({ message }: { message: string | null }) {
  if (!message) return null;
  return (
    <p className="failure" role="alert">
      {message}
    </p>
  );
}

export function Empty({ children }: { children: ReactNode }) {
  return <p className="empty">{children}</p>;
}

export function Section({
  title,
  aside,
  children,
}: {
  title: string;
  aside?: ReactNode;
  children: ReactNode;
}) {
  return (
    <section className="section">
      <header className="section-head">
        <h2>{title}</h2>
        {aside}
      </header>
      {children}
    </section>
  );
}

// --------------------------------------------------------------------------- charts

/** Realized profit over time. A line, a zero rule, and the final value. */
export function Curve({ points }: { points: Array<{ date: string; realized_pnl: number }> }) {
  const width = 560;
  const height = 120;
  if (points.length < 2) {
    return <Empty>The curve appears once two bets have closed on different days.</Empty>;
  }
  const values = [0, ...points.map((p) => p.realized_pnl)];
  const low = Math.min(...values);
  const high = Math.max(...values);
  const zero = height - 2 - ((0 - low) / (high - low || 1)) * (height - 4);
  const last = points[points.length - 1];
  return (
    <figure className="curve">
      <svg viewBox={`0 0 ${width} ${height}`} role="img" aria-label="Realized profit over time">
        <line className="curve-zero" x1={0} x2={width} y1={zero} y2={zero} />
        <polyline className={`curve-line ${tone(last?.realized_pnl)}`} points={linePoints(values, width, height)} />
      </svg>
      <figcaption>
        <span>{points[0]?.date}</span>
        <span>{last?.date}</span>
      </figcaption>
    </figure>
  );
}

export interface PriceMark {
  date: string;
  kind: "entry" | "exit";
  side: "long" | "short";
}

/** Closing prices with a bet's entry and exit marked on them. */
export function PriceChart({
  bars,
  marks,
}: {
  bars: Array<{ date: string; close: number }>;
  marks: PriceMark[];
}) {
  const width = 720;
  const height = 220;
  const pad = 6;
  if (bars.length < 2) return <Empty>Not enough price history to draw.</Empty>;
  const closes = bars.map((b) => b.close);
  const low = Math.min(...closes);
  const high = Math.max(...closes);
  const span = high - low || 1;
  const step = (width - 2 * pad) / (bars.length - 1);
  const place = (index: number, close: number) => ({
    cx: pad + index * step,
    cy: height - pad - ((close - low) / span) * (height - 2 * pad),
  });
  return (
    <figure className="price">
      <svg viewBox={`0 0 ${width} ${height}`} role="img" aria-label="Daily closing price">
        <polyline className="price-line" points={linePoints(closes, width, height, pad)} />
        {marks.map((mark) => {
          const index = bars.findIndex((b) => b.date === mark.date);
          const bar = bars[index];
          if (index < 0 || !bar) return null;
          const { cx, cy } = place(index, bar.close);
          return (
            <g key={`${mark.kind}-${mark.date}-${mark.side}`} className={`price-mark ${mark.kind}`}>
              <line x1={cx} x2={cx} y1={pad} y2={height - pad} />
              <circle cx={cx} cy={cy} r={4.5} />
            </g>
          );
        })}
      </svg>
      <figcaption>
        <span>{bars[0]?.date}</span>
        <span className="num">
          {low.toFixed(2)} to {high.toFixed(2)}
        </span>
        <span>{bars[bars.length - 1]?.date}</span>
      </figcaption>
    </figure>
  );
}
