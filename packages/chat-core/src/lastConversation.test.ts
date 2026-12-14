import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  forgetLastConversation,
  NEW_CHAT_REMEMBERED,
  readLastConversation,
  rememberLastConversation,
} from "./lastConversation";
import { getLastConversation, setLastConversation } from "./localUserSettings";

describe("lastConversation", () => {
  beforeEach(() => localStorage.clear());

  it("web path: remembers an id, New chat as the marker, and forgets", async () => {
    rememberLastConversation({}, "u1", "c1");
    expect(await readLastConversation({}, "u1")).toBe("c1");
    rememberLastConversation({}, "u1", null);
    expect(await readLastConversation({}, "u1")).toBe(NEW_CHAT_REMEMBERED);
    forgetLastConversation({}, "u1");
    expect(await readLastConversation({}, "u1")).toBeNull();
  });

  it("reads and writes nothing until the user is known", async () => {
    setLastConversation("u1", "c1");
    expect(await readLastConversation({}, null)).toBeNull();
    rememberLastConversation({}, null, "c2");
    forgetLastConversation({}, null);
    expect(getLastConversation("u1")).toBe("c1");
    expect(localStorage.getItem("collhive.user-settings")).not.toContain("c2");
  });

  it("uses the adapter's methods instead of local storage when it has them", async () => {
    const getLastConversationId = vi.fn().mockResolvedValue("c7");
    const setLastConversationId = vi.fn().mockResolvedValue(undefined);
    const adapter = { getLastConversationId, setLastConversationId };
    expect(await readLastConversation(adapter, "u1")).toBe("c7");
    expect(getLastConversationId).toHaveBeenCalledWith("u1");
    rememberLastConversation(adapter, "u1", "c8");
    rememberLastConversation(adapter, "u1", null);
    forgetLastConversation(adapter, "u1");
    expect(setLastConversationId.mock.calls).toEqual([
      ["u1", "c8"],
      ["u1", NEW_CHAT_REMEMBERED],
      ["u1", null],
    ]);
    expect(localStorage.getItem("collhive.user-settings")).toBeNull();
  });

  it("a failing adapter read or write is not an error", async () => {
    const adapter = {
      getLastConversationId: vi.fn().mockRejectedValue(new Error("x")),
      setLastConversationId: vi.fn().mockRejectedValue(new Error("x")),
    };
    expect(await readLastConversation(adapter, "u1")).toBeNull();
    expect(() => rememberLastConversation(adapter, "u1", "c")).not.toThrow();
  });
});
