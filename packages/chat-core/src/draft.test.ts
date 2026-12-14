import { describe, expect, it } from "vitest";
import { draftPillLabel } from "./draft";

describe("draftPillLabel", () => {
  it("shows a short draft whole", () => {
    expect(draftPillLabel("buy milk")).toBe("Draft: buy milk");
  });
  it("cuts a long draft at about 40 characters and marks it", () => {
    const label = draftPillLabel("a".repeat(100));
    expect(label).toBe(`Draft: ${"a".repeat(40)}…`);
  });
  it("shows line breaks and runs of spaces as one space", () => {
    expect(draftPillLabel("one\n\ntwo   three")).toBe("Draft: one two three");
  });
  it("does not add an ellipsis at exactly 40 characters", () => {
    expect(draftPillLabel("b".repeat(40))).toBe(`Draft: ${"b".repeat(40)}`);
  });

  it("does not cut an emoji family or a combined accent in half", () => {
    const family = "👨‍👩‍👧‍👦";
    const text = `${"a".repeat(39)}${family}${"b".repeat(10)}`;
    const label = draftPillLabel(text);
    expect(label).toBe(`Draft: ${"a".repeat(39)}${family}…`);
    expect(label).not.toContain("b");
  });
});
