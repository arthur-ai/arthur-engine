import { describe, expect, it } from "vitest";

import {
  defaultOutputFormat,
  outputFormatError,
  outputFormatForRequest,
  outputFormatSummary,
  takesOutputFormat,
  type OutputFormat,
} from "./outputFormat";

const choice = (options: { name: string; description: string; passes: boolean }[]): OutputFormat => ({ type: "choice", options });

describe("takesOutputFormat", () => {
  it("is only ScaleDown", () => {
    expect(takesOutputFormat("scaledown")).toBe(true);
    expect(takesOutputFormat("openai")).toBe(false);
    expect(takesOutputFormat("")).toBe(false);
  });
});

describe("outputFormatError", () => {
  it("accepts the defaults once filled in", () => {
    expect(outputFormatError(defaultOutputFormat("binary"))).toBeNull();
    expect(
      outputFormatError(
        choice([
          { name: "on_topic", description: "Stays on topic", passes: true },
          { name: "off_topic", description: "Drifts", passes: false },
        ])
      )
    ).toBeNull();
    expect(outputFormatError({ type: "score", levels: ["bad", "ok", "good"], pass_threshold: 1.5 })).toBeNull();
  });

  it("asks for names and descriptions", () => {
    expect(outputFormatError(defaultOutputFormat("choice"))).toBe("Every option needs a name and a description.");
    expect(outputFormatError(defaultOutputFormat("score"))).toBe("Every level needs a description.");
  });

  it("needs a passing and a failing option", () => {
    expect(
      outputFormatError(
        choice([
          { name: "a", description: "A", passes: true },
          { name: "b", description: "B", passes: true },
        ])
      )
    ).toBe("At least one option must pass and one must fail.");
  });

  it("refuses duplicate option names", () => {
    expect(
      outputFormatError(
        choice([
          { name: "a", description: "A", passes: true },
          { name: " a ", description: "B", passes: false },
        ])
      )
    ).toBe("Option names must be unique.");
  });

  it("keeps thresholds in range", () => {
    expect(outputFormatError({ type: "binary", pass_threshold: 1.5 })).toBe("The pass threshold must be between 0 and 1.");
    expect(outputFormatError({ type: "score", levels: ["low", "high"], pass_threshold: 2 })).toBe("The pass threshold must be between 0 and 1.");
  });
});

describe("outputFormatForRequest", () => {
  it("sends nothing for models that don't take an output format", () => {
    expect(outputFormatForRequest("openai", defaultOutputFormat("binary"))).toBeUndefined();
  });

  it("trims what it sends", () => {
    expect(
      outputFormatForRequest(
        "scaledown",
        choice([
          { name: " on_topic ", description: " Stays on topic ", passes: true },
          { name: "off_topic", description: "Drifts", passes: false },
        ])
      )
    ).toEqual(
      choice([
        { name: "on_topic", description: "Stays on topic", passes: true },
        { name: "off_topic", description: "Drifts", passes: false },
      ])
    );
  });
});

describe("outputFormatSummary", () => {
  it("says what passes", () => {
    expect(outputFormatSummary({ type: "binary" })).toBe("Yes / no, passes at 0.5 or above");
    expect(
      outputFormatSummary(
        choice([
          { name: "polite", description: "Kind", passes: true },
          { name: "rude", description: "Hostile", passes: false },
        ])
      )
    ).toBe("Choice of polite (passes), rude (fails)");
    expect(outputFormatSummary({ type: "score", levels: ["Rude", "Neutral", "Polite"], pass_threshold: 1.5 })).toBe(
      "Score from 0 (Rude) to 2 (Polite), passes at 1.5 or above"
    );
  });
});
