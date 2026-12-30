/**
 * Tests for localUserSettings — pure localStorage-backed settings helpers.
 */
import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  clearComposerTexts,
  clearSetting,
  dropComposerText,
  getComposerText,
  getDeliveryStripCollapsed,
  getLastConversation,
  getPersonaCardSection,
  getSetting,
  NEW_CHAT_REMEMBERED,
  setComposerText,
  setComposerUser,
  setDeliveryStripCollapsed,
  setLastConversation,
  setPersonaCardSection,
  setSetting,
} from "./localUserSettings";

describe("localUserSettings", () => {
  beforeEach(() => {
    localStorage.clear();
  });

  it("returns undefined for a key that has never been set", () => {
    expect(getSetting("detailedView")).toBeUndefined();
    expect(getSetting("sidebarCollapsed")).toBeUndefined();
    expect(getSetting("debugView")).toBeUndefined();
  });

  it("stores and retrieves a boolean value", () => {
    setSetting("detailedView", true);
    expect(getSetting("detailedView")).toBe(true);

    setSetting("detailedView", false);
    expect(getSetting("detailedView")).toBe(false);
  });

  it("stores and retrieves multiple independent keys", () => {
    setSetting("detailedView", true);
    setSetting("sidebarCollapsed", false);
    setSetting("debugView", true);

    expect(getSetting("detailedView")).toBe(true);
    expect(getSetting("sidebarCollapsed")).toBe(false);
    expect(getSetting("debugView")).toBe(true);
  });

  it("updating one key does not affect others", () => {
    setSetting("detailedView", true);
    setSetting("sidebarCollapsed", false);

    setSetting("detailedView", false);

    expect(getSetting("detailedView")).toBe(false);
    expect(getSetting("sidebarCollapsed")).toBe(false);
  });

  it("clearSetting removes a specific key without touching others", () => {
    setSetting("detailedView", true);
    setSetting("sidebarCollapsed", true);

    clearSetting("detailedView");

    expect(getSetting("detailedView")).toBeUndefined();
    expect(getSetting("sidebarCollapsed")).toBe(true);
  });

  it("clearSetting is a no-op on a key that was never set", () => {
    expect(() => clearSetting("debugView")).not.toThrow();
    expect(getSetting("debugView")).toBeUndefined();
  });

  it("getSetting returns undefined if localStorage contains invalid JSON", () => {
    localStorage.setItem("collhive.user-settings", "NOT_VALID_JSON{{{");
    expect(getSetting("detailedView")).toBeUndefined();
  });

  describe("composer text", () => {
    beforeEach(() => {
      setComposerUser("u1");
    });

    it("keeps text per conversation and under a New-chat key", () => {
      setComposerText("a", "one");
      setComposerText("b", "two");
      setComposerText(null, "new");
      expect(getComposerText("a")).toBe("one");
      expect(getComposerText("b")).toBe("two");
      expect(getComposerText(null)).toBe("new");
      expect(getComposerText("c")).toBe("");
    });

    it("empty text removes the entry, and the setting once none is left", () => {
      setComposerText("a", "one");
      setComposerText("b", "two");
      setComposerText("a", "");
      expect(getSetting("composerText")).toEqual({ u1: { b: "two" } });
      setComposerText("b", "");
      expect(getSetting("composerText")).toBeUndefined();
    });

    it("drops a deleted conversation's entry only", () => {
      setComposerText("a", "one");
      setComposerText("b", "two");
      dropComposerText("a");
      expect(getComposerText("a")).toBe("");
      expect(getComposerText("b")).toBe("two");
    });

    it("leaves the other settings alone", () => {
      setSetting("detailedView", true);
      setComposerText("a", "one");
      setComposerText("a", "");
      expect(getSetting("detailedView")).toBe(true);
    });

    it("without localStorage (React Native) still keeps the text for the life of the app", () => {
      const original = Object.getOwnPropertyDescriptor(
        window,
        "localStorage"
      ) as PropertyDescriptor;
      Object.defineProperty(window, "localStorage", { configurable: true, value: undefined });
      try {
        setComposerText("a", "one");
        expect(getComposerText("a")).toBe("one");
        dropComposerText("a");
        expect(getComposerText("a")).toBe("");
      } finally {
        Object.defineProperty(window, "localStorage", original);
      }
    });

    it("never shows one user's text to another on the same storage", () => {
      setComposerUser("A");
      setComposerText(null, "A's new chat text");
      setComposerText("conv-1", "A's draft");
      setComposerUser("B");
      expect(getComposerText(null)).toBe("");
      expect(getComposerText("conv-1")).toBe("");
      setComposerText(null, "B's text");
      setComposerUser("A");
      expect(getComposerText(null)).toBe("A's new chat text");
      expect(getComposerText("conv-1")).toBe("A's draft");
    });

    it("keeps and reads nothing until the user is known", () => {
      setComposerUser(null);
      setComposerText("a", "one");
      expect(getComposerText("a")).toBe("");
      expect(getSetting("composerText")).toBeUndefined();
    });

    it("sign-out clears the signed-in user's entries, and only theirs", () => {
      setComposerUser("A");
      setComposerText("a", "A text");
      setComposerUser("B");
      setComposerText("a", "B text");
      setComposerUser("A");
      clearComposerTexts();
      expect(getComposerText("a")).toBe("");
      expect(JSON.stringify(getSetting("composerText"))).not.toContain("A text");
      setComposerUser("B");
      expect(getComposerText("a")).toBe("B text");
    });

    it("keeps the text in memory for the session when storage refuses the write (quota)", () => {
      const spy = vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
        throw new DOMException("full", "QuotaExceededError");
      });
      setComposerText("a", "one");
      setComposerText("b", "two");
      expect(getComposerText("a")).toBe("one");
      expect(getComposerText("b")).toBe("two");
      setComposerText("a", "");
      expect(getComposerText("a")).toBe("");
      expect(getComposerText("b")).toBe("two");
      spy.mockRestore();
      // Storage works again: the next write goes there and reads follow it.
      setComposerText("c", "three");
      expect(getSetting("composerText")).toEqual({ u1: { b: "two", c: "three" } });
    });

    it("ignores a malformed stored value", () => {
      localStorage.setItem(
        "collhive.user-settings",
        JSON.stringify({ composerText: { u1: "oops" } })
      );
      expect(getComposerText("a")).toBe("");
    });
  });
});

describe("persona card sections", () => {
  beforeEach(() => {
    localStorage.clear();
  });

  it("starts at the defaults: Recent conversations, Automations and Skills all open", () => {
    expect(getPersonaCardSection("p1", "recent")).toBe(true);
    expect(getPersonaCardSection("p1", "automations")).toBe(true);
    expect(getPersonaCardSection("p1", "skills")).toBe(true);
  });

  it("stores only a change from the default, per persona", () => {
    setPersonaCardSection("p1", "skills", false);
    setPersonaCardSection("p1", "automations", false);
    expect(getSetting("personaCardSections")).toEqual({
      p1: { skills: false, automations: false },
    });
    expect(getPersonaCardSection("p1", "skills")).toBe(false);
    expect(getPersonaCardSection("p1", "automations")).toBe(false);
    expect(getPersonaCardSection("p1", "recent")).toBe(true);
    expect(getPersonaCardSection("p2", "skills")).toBe(true);
  });

  it("returning to the default drops the entry, and the persona's record when empty", () => {
    setPersonaCardSection("p1", "skills", false);
    setPersonaCardSection("p1", "skills", true);
    expect(getSetting("personaCardSections")).toBeUndefined();
    setPersonaCardSection("p1", "recent", false);
    setPersonaCardSection("p2", "recent", false);
    setPersonaCardSection("p1", "recent", true);
    expect(getSetting("personaCardSections")).toEqual({ p2: { recent: false } });
  });

  it("treats unreadable stored values as the default", () => {
    localStorage.setItem(
      "collhive.user-settings",
      JSON.stringify({ personaCardSections: { p1: "nope", p2: { skills: "x", recent: 1 } } })
    );
    expect(getPersonaCardSection("p1", "skills")).toBe(true);
    expect(getPersonaCardSection("p2", "skills")).toBe(true);
    expect(getPersonaCardSection("p2", "recent")).toBe(true);
    localStorage.setItem("collhive.user-settings", JSON.stringify({ personaCardSections: 5 }));
    expect(getPersonaCardSection("p1", "automations")).toBe(true);
    setPersonaCardSection("p1", "automations", false);
    expect(getPersonaCardSection("p1", "automations")).toBe(false);
  });

  it("leaves other settings alone", () => {
    setSetting("debugView", true);
    setPersonaCardSection("p1", "skills", false);
    expect(getSetting("debugView")).toBe(true);
  });

  describe("last conversation", () => {
    it("is keyed by user: another user never reads it", () => {
      setLastConversation("u1", "conv-1");
      expect(getLastConversation("u1")).toBe("conv-1");
      expect(getLastConversation("u2")).toBeNull();
      setLastConversation("u2", NEW_CHAT_REMEMBERED);
      expect(getLastConversation("u1")).toBe("conv-1");
      expect(getLastConversation("u2")).toBe(NEW_CHAT_REMEMBERED);
    });

    it("null forgets one user's entry, and the setting once none is left", () => {
      setLastConversation("u1", "a");
      setLastConversation("u2", "b");
      setLastConversation("u1", null);
      expect(getSetting("lastConversation")).toEqual({ u2: "b" });
      setLastConversation("u2", null);
      expect(getSetting("lastConversation")).toBeUndefined();
    });

    it("reads nothing from a malformed value and leaves other settings alone", () => {
      setSetting("detailedView", true);
      setLastConversation("u1", "a");
      expect(getSetting("detailedView")).toBe(true);
      localStorage.setItem("collhive.user-settings", '{"lastConversation":{"u1":5}}');
      expect(getLastConversation("u1")).toBeNull();
    });
  });
});

describe("delivery strip collapse", () => {
  beforeEach(() => {
    localStorage.clear();
  });

  it("is undefined until a choice is made", () => {
    expect(getDeliveryStripCollapsed()).toBeUndefined();
  });

  it("stores true and false, keeping other settings", () => {
    setSetting("sidebarCollapsed", true);
    setDeliveryStripCollapsed(true);
    expect(getDeliveryStripCollapsed()).toBe(true);
    setDeliveryStripCollapsed(false);
    expect(getDeliveryStripCollapsed()).toBe(false);
    expect(getSetting("sidebarCollapsed")).toBe(true);
  });

  it("ignores a stored value that is not a boolean", () => {
    localStorage.setItem(
      "collhive.user-settings",
      JSON.stringify({ deliveryStripCollapsed: "yes" })
    );
    expect(getDeliveryStripCollapsed()).toBeUndefined();
  });
});
