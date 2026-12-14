import { describe, expect, it } from "vitest";
import { describeToolLimitPaused, toolLimitPromptText } from "./toolLimit";

describe("tool-limit copy", () => {
  it("asks with the number of calls made", () => {
    expect(toolLimitPromptText(4)).toBe(
      "The assistant has made 4 tool calls for this answer. Continue?"
    );
    expect(toolLimitPromptText(1)).toBe(
      "The assistant has made 1 tool call for this answer. Continue?"
    );
  });

  it("names how the pause ended", () => {
    const base = { calls_made: 4, soft_limit: 4, hard_limit: 10 };
    expect(describeToolLimitPaused({ ...base, outcome: "continue" })).toBe(
      "Paused after 4 tool calls — you chose to continue"
    );
    expect(describeToolLimitPaused({ ...base, outcome: "stop" })).toBe(
      "Paused after 4 tool calls — you stopped here"
    );
    expect(describeToolLimitPaused({ ...base, outcome: "timeout" })).toBe(
      "Paused after 4 tool calls — no answer, stopped"
    );
    expect(describeToolLimitPaused({})).toBe("Paused at the tool-call limit");
  });

  it("reads the same when the answer has no hard limit", () => {
    const base = { calls_made: 4, soft_limit: 4, hard_limit: null };
    expect(describeToolLimitPaused({ ...base, outcome: "continue" })).toBe(
      "Paused after 4 tool calls — you chose to continue"
    );
  });
});
