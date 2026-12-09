import { describe, expect, it } from "vitest";
import {
  ago,
  axisPosition,
  count,
  dollars,
  evidenceScale,
  fileSize,
  fileSummary,
  linePoints,
  percent,
  safeUrl,
  stripMarks,
  benchmarkReturn,
  tone,
} from "./format";

const MINUS = "−";

describe("percent and dollars", () => {
  it("signs values and leaves missing ones blank", () => {
    expect(percent(0.0123)).toBe("+1.23%");
    expect(percent(-0.5, 0)).toBe(`${MINUS}50%`);
    expect(percent(0)).toBe("0.00%");
    expect(percent(null)).toBe("");
    expect(percent(undefined)).toBe("");
    expect(dollars(1234.4)).toBe("+$1,234");
    expect(dollars(-20)).toBe(`${MINUS}$20`);
    expect(dollars(null)).toBe("");
  });
});

describe("count", () => {
  it("picks singular or plural", () => {
    expect(count(1, "bet")).toBe("1 bet");
    expect(count(0, "bet")).toBe("0 bets");
    expect(count(2, "hypothesis", "hypotheses")).toBe("2 hypotheses");
  });
});

describe("ago", () => {
  const now = new Date("2026-11-27T20:00:00Z");
  it("describes recent times relative to now", () => {
    expect(ago("2026-11-27T19:59:40Z", now)).toBe("just now");
    expect(ago("2026-11-27T19:30:00Z", now)).toBe("30 min ago");
    expect(ago("2026-11-27T15:00:00Z", now)).toBe("5 hr ago");
    expect(ago("2026-11-26T19:00:00Z", now)).toBe("yesterday");
    expect(ago("2026-11-24T20:00:00Z", now)).toBe("3 days ago");
    expect(ago(null, now)).toBe("never");
    expect(ago("not a date", now)).toBe("");
  });
});

describe("safeUrl", () => {
  it("allows only http and https", () => {
    expect(safeUrl("https://www.sec.gov/x")).toBe("https://www.sec.gov/x");
    expect(safeUrl("http://example.org")).toBe("http://example.org/");
    expect(safeUrl("javascript:alert(1)")).toBeNull();
    expect(safeUrl("data:text/html,<script>1</script>")).toBeNull();
    expect(safeUrl(" JAVASCRIPT:alert(1)")).toBeNull();
    expect(safeUrl("//evil.example/x")).toBeNull();
    expect(safeUrl("")).toBeNull();
    expect(safeUrl(null)).toBeNull();
  });
});

describe("evidence axis", () => {
  it("rounds the scale up to a tidy step with a floor", () => {
    expect(evidenceScale([0.001, -0.002])).toBe(0.005);
    expect(evidenceScale([0.012, null, -0.004])).toBe(0.02);
    expect(evidenceScale([])).toBe(0.005);
    expect(evidenceScale([0.31])).toBe(0.5);
    expect(evidenceScale([3.2])).toBe(4);
  });
  it("places values and clamps them to the axis", () => {
    expect(axisPosition(0, 0.02)).toBe(0.5);
    expect(axisPosition(0.02, 0.02)).toBe(1);
    expect(axisPosition(-0.01, 0.02)).toBe(0.25);
    expect(axisPosition(9, 0.02)).toBe(1);
    expect(axisPosition(-9, 0.02)).toBe(0);
    expect(axisPosition(1, 0)).toBe(0.5);
  });
});

describe("linePoints", () => {
  it("fits a series to a box, highest value at the top", () => {
    expect(linePoints([0, 10], 100, 50, 0)).toBe("0.0,50.0 100.0,0.0");
    expect(linePoints([5, 5, 5], 100, 50, 0)).toBe("0.0,50.0 50.0,50.0 100.0,50.0");
    expect(linePoints([], 100, 50)).toBe("");
    expect(linePoints([7], 100, 50, 0)).toBe("0.0,50.0");
  });
});

describe("tone", () => {
  it("names the direction", () => {
    expect([tone(1), tone(-1), tone(0), tone(null)]).toEqual(["gain", "loss", "flat", "flat"]);
  });
});

describe("uploaded files", () => {
  const table = (name: string, rows: number, columns: number) => ({
    name,
    row_count: rows,
    columns: Array.from({ length: columns }),
  });

  it("sizes read in the largest unit that fits", () => {
    expect(fileSize(1)).toBe("1 byte");
    expect(fileSize(840)).toBe("840 bytes");
    expect(fileSize(12_300)).toBe("12 KB");
    expect(fileSize(3_565_158)).toBe("3.4 MB");
  });

  it("says what a file became, and a problem before anything else", () => {
    const none = { problem: null, text_chars: 0, tables: [] };
    expect(fileSummary({ ...none, tables: [table("file3", 1204, 6)] })).toBe(
      "Table file3: 1,204 rows, 6 columns",
    );
    expect(fileSummary({ ...none, tables: [table("file3", 1, 1)] })).toBe(
      "Table file3: 1 row, 1 column",
    );
    expect(fileSummary({ ...none, tables: [table("file4_a", 2, 2), table("file4_b", 3, 3)] })).toBe(
      "2 tables: file4_a, file4_b",
    );
    expect(fileSummary({ ...none, text_chars: 14200 })).toBe(
      "Text the agent can read, 14,200 characters",
    );
    expect(fileSummary(none)).toBe("Kept");
    expect(fileSummary({ problem: "it is not text", text_chars: 9, tables: [table("x", 1, 1)] })).toBe(
      "Kept, but the agent cannot read it: it is not text.",
    );
  });
});

describe("the evidence strip's marks", () => {
  const backtest = { trades: 266, dates: 200, mean_return: 0.012, mean_excess: 0.004 };
  const live = { trades: 1, dates: 1, mean_return: -0.02, mean_excess: -0.03 };

  it("places SPY where the same bets on SPY came out", () => {
    expect(benchmarkReturn(backtest)).toBeCloseTo(0.008, 6);
    expect(benchmarkReturn({ trades: 0, dates: 0 })).toBeUndefined();
    expect(benchmarkReturn(undefined)).toBeUndefined();
  });

  it("gives each mark its value and the sentence shown on hover", () => {
    const marks = stripMarks(backtest, live);
    expect(marks.map((m) => m.key)).toEqual(["spy", "backtest", "live"]);
    expect(marks.map((m) => m.value)).toEqual([expect.closeTo(0.008), 0.012, -0.02]);
    expect(marks[0]?.tip).toBe("SPY, same bets in the backtest: +0.80% a trade");
    expect(marks[1]?.tip).toBe("Backtest: +1.20% a trade over 266 trades, +0.40% against SPY");
    expect(marks[2]?.tip).toBe(`Live bets: ${MINUS}2.00% a bet over 1 closed bet, ${MINUS}3.00% against SPY`);
  });

  it("draws nothing for a study with no trades or a book with no closed bets", () => {
    expect(stripMarks({ trades: 0, dates: 0 }, { trades: 0, dates: 0 })).toEqual([]);
    expect(stripMarks(undefined, live).map((m) => m.key)).toEqual(["live"]);
  });
});
