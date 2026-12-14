import type { EmployeePersona, PromptHistoryItem } from "@collhive/types";
import { describe, expect, it } from "vitest";
import {
  caretOnFirstLine,
  caretOnLastLine,
  promptHistoryAnnouncement,
  restorableSkill,
  WALK_IDLE,
  walkBack,
  walkForward,
} from "./promptHistory";
import { invocableSkills } from "./skillInvocation";
import type { EmployeeSkill } from "./useSkills";

function item(text: string, skillId: string | null = null): PromptHistoryItem {
  return {
    message_id: `m-${text}`,
    conversation_id: "c",
    text,
    persona_id: "p",
    skill_id: skillId,
    sent_at: "2026-12-06T10:00:00Z",
  };
}

describe("the caret-line rule", () => {
  it("takes ↑ only on the first line and ↓ only on the last", () => {
    const text = "one\ntwo\nthree";
    expect(caretOnFirstLine(text, 0, 0)).toBe(true);
    expect(caretOnFirstLine(text, 3, 3)).toBe(true); // end of line 1
    expect(caretOnFirstLine(text, 4, 4)).toBe(false); // start of line 2
    expect(caretOnFirstLine(text, 10, 10)).toBe(false);
    expect(caretOnLastLine(text, 13, 13)).toBe(true);
    expect(caretOnLastLine(text, 8, 8)).toBe(true); // start of line 3
    expect(caretOnLastLine(text, 7, 7)).toBe(false); // end of line 2
    expect(caretOnLastLine(text, 0, 0)).toBe(false);
  });

  it("treats a one-line text as both, and never takes a selection", () => {
    expect(caretOnFirstLine("hello", 2, 2)).toBe(true);
    expect(caretOnLastLine("hello", 2, 2)).toBe(true);
    expect(caretOnFirstLine("hello", 0, 3)).toBe(false);
    expect(caretOnLastLine("hello", 0, 3)).toBe(false);
    expect(caretOnFirstLine("", 0, 0)).toBe(true);
  });
});

describe("the shell-style walk", () => {
  const entries = [item("newest"), item("middle"), item("oldest")];
  const typed = { text: "half typed", skill: null };

  it("goes back through the entries, stashing what was typed once", () => {
    const first = walkBack(WALK_IDLE, entries, typed);
    expect(first).toMatchObject({ kind: "entry", item: { text: "newest" } });
    const second = walkBack(first!.state, entries, { text: "newest", skill: null });
    expect(second).toMatchObject({ kind: "entry", item: { text: "middle" } });
    expect(second!.state.stash).toEqual(typed);
    const third = walkBack(second!.state, entries, typed)!;
    expect(third).toMatchObject({ item: { text: "oldest" } });
    expect(walkBack(third.state, entries, typed)).toBeNull(); // nothing older
  });

  it("comes forward, and restores the pre-walk text past the newest", () => {
    let step = walkBack(WALK_IDLE, entries, typed)!;
    step = walkBack(step.state, entries, typed)!; // middle
    const fwd = walkForward(step.state, entries)!;
    expect(fwd).toMatchObject({ kind: "entry", item: { text: "newest" } });
    const restored = walkForward(fwd.state, entries)!;
    expect(restored).toEqual({ kind: "restore", state: WALK_IDLE, stash: typed });
  });

  it("does nothing forward when no walk is under way, or with no entries", () => {
    expect(walkForward(WALK_IDLE, entries)).toBeNull();
    expect(walkBack(WALK_IDLE, [], typed)).toBeNull();
  });
});

describe("restorableSkill", () => {
  const persona = { id: "p", name: "Analyst", servers: [] } as unknown as EmployeePersona;
  const skills = [
    { id: "s1", name: "s1", display_name: "Summarise", persona_ids: ["p"], tools: [] },
  ] as unknown as EmployeeSkill[];
  const rows = invocableSkills(skills, [persona], ["p"]);

  it("returns the chip only for a skill invocable with the current selection", () => {
    expect(restorableSkill("s1", rows)).toEqual({
      id: "s1",
      displayName: "Summarise",
      personaName: "Analyst",
    });
    expect(restorableSkill("gone", rows)).toBeNull();
    expect(restorableSkill("s1", invocableSkills(skills, [persona], []))).toBeNull();
    expect(restorableSkill(null, rows)).toBeNull();
  });
});

describe("promptHistoryAnnouncement", () => {
  it("says what the list holds", () => {
    expect(promptHistoryAnnouncement(0, false, false)).toBe("No prompt matches.");
    expect(promptHistoryAnnouncement(1, false, false)).toBe("1 prompt");
    expect(promptHistoryAnnouncement(3, false, false)).toBe("3 prompts");
    expect(promptHistoryAnnouncement(3, true, false)).toBe("Loading…");
    expect(promptHistoryAnnouncement(0, false, true)).toBe("The history could not be loaded.");
  });
});
