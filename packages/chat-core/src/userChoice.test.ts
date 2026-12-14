import { describe, expect, it } from "vitest";
import type { UserChoiceCard } from "./types";
import {
  canSubmitUserChoice,
  describeUserChoice,
  toUserChoiceCard,
  userChoiceSummary,
} from "./userChoice";

const card = (over: Partial<UserChoiceCard> = {}): UserChoiceCard => ({
  question: "Which?",
  options: [{ label: "A" }, { label: "B" }],
  multiple: false,
  allowOther: true,
  outcome: "answered",
  answer: ["A"],
  otherText: null,
  ...over,
});

describe("userChoiceSummary", () => {
  it("reads 'You chose: …' for an answer, the typed text included", () => {
    expect(userChoiceSummary(card())).toBe("You chose: A");
    expect(userChoiceSummary(card({ answer: ["A", "B"] }))).toBe("You chose: A, B");
    expect(userChoiceSummary(card({ answer: [], otherText: "the old one" }))).toBe(
      "You chose: the old one"
    );
  });

  it("reads 'No answer, skipped' for a skip and for an expired question", () => {
    expect(userChoiceSummary(card({ outcome: "skipped", answer: [] }))).toBe("No answer, skipped");
    expect(userChoiceSummary(card({ outcome: "expired", answer: [] }))).toBe("No answer, skipped");
  });
});

describe("canSubmitUserChoice", () => {
  it("a single choice takes exactly one selection, Other counting only with text", () => {
    expect(canSubmitUserChoice(false, [], false, "")).toBe(false);
    expect(canSubmitUserChoice(false, ["A"], false, "")).toBe(true);
    expect(canSubmitUserChoice(false, [], true, "  ")).toBe(false);
    expect(canSubmitUserChoice(false, [], true, "mine")).toBe(true);
    expect(canSubmitUserChoice(false, ["A"], true, "mine")).toBe(false);
  });

  it("a multiple choice takes at least one", () => {
    expect(canSubmitUserChoice(true, [], false, "")).toBe(false);
    expect(canSubmitUserChoice(true, ["A", "B"], false, "")).toBe(true);
    expect(canSubmitUserChoice(true, ["A"], true, "mine")).toBe(true);
  });
});

describe("toUserChoiceCard / describeUserChoice", () => {
  it("maps the wire shape, defaulting a missing description to null", () => {
    expect(
      toUserChoiceCard({
        question: "Q",
        options: [{ label: "A" }, { label: "B", description: "d" }],
        outcome: "skipped",
      })
    ).toEqual({
      question: "Q",
      options: [
        { label: "A", description: null },
        { label: "B", description: "d" },
      ],
      multiple: false,
      allowOther: true,
      outcome: "skipped",
      answer: [],
      otherText: null,
    });
  });

  it("describes the trace row for each outcome", () => {
    const base = { question: "Which?", answer: [], other_text_chars: 0 };
    expect(describeUserChoice({ ...base, outcome: "answered", answer: ["A"] })).toBe(
      "Asked you: Which? — you chose A"
    );
    expect(describeUserChoice({ ...base, outcome: "skipped" })).toBe(
      "Asked you: Which? — you skipped"
    );
    expect(describeUserChoice({ ...base, outcome: "expired" })).toBe(
      "Asked you: Which? — no answer, skipped"
    );
    expect(describeUserChoice(undefined)).toBe("Asked you to choose");
  });

  it("never shows typed text: only its length (privacy, decision 2026-10-29)", () => {
    const line = describeUserChoice({
      question: "Which?",
      outcome: "answered",
      answer: [],
      other_text_chars: 12,
    });
    expect(line).toBe("Asked you: Which? — typed their own answer (12 chars)");
    expect(
      describeUserChoice({
        question: "Which?",
        outcome: "answered",
        answer: ["A"],
        other_text_chars: 3,
      })
    ).toBe("Asked you: Which? — you chose A; typed their own answer (3 chars)");
  });
});
