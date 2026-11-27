import { describe, expect, it } from "vitest";
import {
  ago,
  axisPosition,
  count,
  dollars,
  evidenceScale,
  linePoints,
  percent,
  safeUrl,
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
