import { describe, expect, it } from "vitest";
import {
  blockOffersRepick,
  conversationPersonaBlock,
  conversationPersonaBlockNotice,
  DROPPED_OUT_NOTICE,
  defaultPersonaSelection,
  isPersonaSelectionMissing,
  MONITORING_NOTICE,
  NEVER_SELECTED_NOTICE,
} from "./personaSelection";

describe("defaultPersonaSelection", () => {
  it("pre-selects the only persona when the caller is connected to exactly one", () => {
    expect(defaultPersonaSelection([{ id: "persona-a" }])).toEqual(["persona-a"]);
  });

  it("pre-selects nothing when the caller has several personas", () => {
    expect(defaultPersonaSelection([{ id: "persona-a" }, { id: "persona-b" }])).toEqual([]);
  });

  it("pre-selects nothing when the caller has no personas", () => {
    expect(defaultPersonaSelection([])).toEqual([]);
  });
});

describe("isPersonaSelectionMissing", () => {
  it("is true for a new conversation with nothing selected", () => {
    expect(isPersonaSelectionMissing(null, [])).toBe(true);
    expect(isPersonaSelectionMissing(undefined, [])).toBe(true);
  });

  it("is false once a persona is selected", () => {
    expect(isPersonaSelectionMissing(null, ["persona-a"])).toBe(false);
  });

  it("is false for an existing conversation — its selection lives server-side", () => {
    expect(isPersonaSelectionMissing("conv-1", [])).toBe(false);
  });
});

describe("conversationPersonaBlock", () => {
  it("is null for a new conversation and while the selection is unknown", () => {
    expect(conversationPersonaBlock(null, [])).toBeNull();
    expect(conversationPersonaBlock("c-1", undefined)).toBeNull();
  });

  it("is never_selected for a conversation with no persona at all", () => {
    expect(conversationPersonaBlock("c-1", [])).toBe("never_selected");
    expect(conversationPersonaBlockNotice("never_selected")).toBe(NEVER_SELECTED_NOTICE);
    expect(NEVER_SELECTED_NOTICE).not.toContain("any more");
  });

  it("is dropped_out only when every persona is unavailable", () => {
    expect(conversationPersonaBlock("c-1", [{ available: false }, { available: false }])).toBe(
      "dropped_out"
    );
    expect(conversationPersonaBlock("c-1", [{ available: false }, { available: true }])).toBeNull();
    expect(conversationPersonaBlock("c-1", [{}])).toBeNull();
    expect(conversationPersonaBlockNotice("dropped_out")).toBe(DROPPED_OUT_NOTICE);
  });
});

describe("monitoring conversations stay read only", () => {
  it("an automation's monitoring conversation is `monitoring`, with its own notice", () => {
    expect(conversationPersonaBlock("c-1", [], true)).toBe("monitoring");
    expect(conversationPersonaBlockNotice("monitoring")).toBe(MONITORING_NOTICE);
    expect(MONITORING_NOTICE).not.toMatch(/pick a persona/i);
  });

  it("only a dropped-out or never-selected conversation offers the re-pick", () => {
    expect(blockOffersRepick("never_selected")).toBe(true);
    expect(blockOffersRepick("dropped_out")).toBe(true);
    expect(blockOffersRepick("monitoring")).toBe(false);
    expect(blockOffersRepick(null)).toBe(false);
  });
});
