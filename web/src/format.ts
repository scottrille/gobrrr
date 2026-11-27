// Formatting and small pure helpers. Kept free of React so they can be tested directly.

const MINUS = "−";

export function percent(value: number | null | undefined, digits = 2): string {
  if (value === null || value === undefined || Number.isNaN(value)) return "";
  const sign = value > 0 ? "+" : value < 0 ? MINUS : "";
  return `${sign}${Math.abs(value * 100).toFixed(digits)}%`;
}

export function dollars(value: number | null | undefined): string {
  if (value === null || value === undefined || Number.isNaN(value)) return "";
  const sign = value > 0 ? "+" : value < 0 ? MINUS : "";
  return `${sign}$${Math.abs(Math.round(value)).toLocaleString("en-US")}`;
}

export function count(value: number, singular: string, plural = `${singular}s`): string {
  return `${value.toLocaleString("en-US")} ${value === 1 ? singular : plural}`;
}

/** "3 min ago", "yesterday", or a date for anything older than a week. */
export function ago(iso: string | null | undefined, now: Date = new Date()): string {
  if (!iso) return "never";
  const then = new Date(iso);
  if (Number.isNaN(then.getTime())) return "";
  const seconds = Math.round((now.getTime() - then.getTime()) / 1000);
  if (seconds < 45) return "just now";
  const minutes = Math.round(seconds / 60);
  if (minutes < 60) return `${minutes} min ago`;
  const hours = Math.round(minutes / 60);
  if (hours < 24) return `${hours} hr ago`;
  const days = Math.round(hours / 24);
  if (days === 1) return "yesterday";
  if (days < 7) return `${days} days ago`;
  return then.toLocaleDateString("en-US", { month: "short", day: "numeric", year: "numeric" });
}

export function clock(iso: string): string {
  const then = new Date(iso);
  if (Number.isNaN(then.getTime())) return "";
  return then.toLocaleString("en-US", {
    month: "short",
    day: "numeric",
    hour: "numeric",
    minute: "2-digit",
  });
}

export function tone(value: number | null | undefined): "gain" | "loss" | "flat" {
  if (!value) return "flat";
  return value > 0 ? "gain" : "loss";
}

/** Only http and https links from fetched content are ever made clickable. */
export function safeUrl(url: string | null | undefined): string | null {
  if (!url) return null;
  try {
    const parsed = new URL(url);
    return parsed.protocol === "http:" || parsed.protocol === "https:" ? parsed.href : null;
  } catch {
    return null;
  }
}

/**
 * Half-width of the evidence axis: the largest absolute value among the marks, rounded up
 * to a tidy step, and never less than half a percent so tiny effects do not look large.
 */
export function evidenceScale(values: Array<number | null | undefined>): number {
  const largest = Math.max(0, ...values.map((v) => Math.abs(v ?? 0)));
  const steps = [0.005, 0.01, 0.02, 0.05, 0.1, 0.2, 0.5, 1];
  return steps.find((step) => largest <= step) ?? Math.ceil(largest);
}

/** Position of a value on an axis running from -scale to +scale, as 0..1, clamped. */
export function axisPosition(value: number, scale: number): number {
  if (scale <= 0) return 0.5;
  return Math.min(1, Math.max(0, 0.5 + value / (2 * scale)));
}

/** Points for an SVG polyline through a series, fitted to a box. */
export function linePoints(values: number[], width: number, height: number, pad = 2): string {
  if (values.length === 0) return "";
  const low = Math.min(...values);
  const high = Math.max(...values);
  const span = high - low || 1;
  const step = values.length > 1 ? (width - 2 * pad) / (values.length - 1) : 0;
  return values
    .map((value, index) => {
      const x = pad + index * step;
      const y = height - pad - ((value - low) / span) * (height - 2 * pad);
      return `${x.toFixed(1)},${y.toFixed(1)}`;
    })
    .join(" ");
}
