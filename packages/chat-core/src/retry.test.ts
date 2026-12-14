import { describe, expect, it } from "vitest";
import { CUT_OFF_CONTEXT_NOTE, CUT_OFF_NOTE, cutOffNote, joinContinuation } from "./retry";

// The same fixtures as `test_the_join_rule` in
// backend/tests/integration/test_cut_off_answer_chat.py — the two sides must
// agree on every one of them.
const CASES: [string, string, string][] = [
  ["The outlook is", "bright", "The outlook is bright"],
  ["The outlook is", " bright", "The outlook is bright"],
  ["The outlook is ", "bright", "The outlook is bright"],
  ["The outlook is\n", "Next", "The outlook is\nNext"],
  ["Costs rose", ", then fell", "Costs rose, then fell"],
  ["Costs rose.", "\n\nNext", "Costs rose.\n\nNext"],
  ["", "Start", "Start"],
  ["End", "", "End"],
  ["Done.", "1. First", "Done. 1. First"],
  ["你好", "世界", "你好世界"],
  ["see (", "figure", "see (figure"],
  ["a well-", "known", "a well-known"],
  ["**bold", "** text", "**bold** text"],
  ["Привет", "мир", "Привет мир"],
  ["Café", "ouvert", "Café ouvert"],
];

describe("joinContinuation", () => {
  it.each(CASES)("%j + %j -> %j", (partial, continuation, joined) => {
    expect(joinContinuation(partial, continuation)).toBe(joined);
  });
});

describe("cutOffNote", () => {
  it("words a context-window stop differently", () => {
    expect(cutOffNote(undefined)).toBe(CUT_OFF_NOTE);
    expect(cutOffNote("length")).toBe(CUT_OFF_NOTE);
    expect(cutOffNote("context_window")).toBe(CUT_OFF_CONTEXT_NOTE);
    expect(CUT_OFF_CONTEXT_NOTE).toContain("the conversation is too long for the model");
  });
});
