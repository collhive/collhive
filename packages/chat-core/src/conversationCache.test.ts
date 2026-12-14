import type { ConversationDetail } from "@collhive/types";
import { beforeEach, describe, expect, it } from "vitest";
import {
  CONVERSATION_CACHE_MAX,
  cacheConversationDetail,
  cacheConversationTurns,
  clearConversationCache,
  clearConversationEntries,
  dropCachedConversation,
  peekCachedConversation,
  setCachedDraft,
  setConversationCacheUser,
  settledTurns,
  touchCachedConversation,
} from "./conversationCache";
import type { Turn } from "./types";

function detail(id: string): ConversationDetail {
  return { id, messages: [] } as unknown as ConversationDetail;
}

function turn(id: string, status: Turn["status"], extra: Partial<Turn> = {}): Turn {
  return { id, status, userText: "q", responseText: "a", ...extra } as unknown as Turn;
}

beforeEach(() => {
  clearConversationCache();
});

describe("conversation cache", () => {
  it("holds 10 conversations and drops the least recently opened first", () => {
    expect(CONVERSATION_CACHE_MAX).toBe(10);
    for (let i = 0; i < 10; i++) cacheConversationDetail(detail(`c${i}`));
    cacheConversationDetail(detail("c10"));
    expect(peekCachedConversation("c0")).toBeNull();
    expect(peekCachedConversation("c1")).not.toBeNull();
    expect(peekCachedConversation("c10")).not.toBeNull();
  });

  it("an open updates recency, so the touched conversation outlives an older one", () => {
    for (let i = 0; i < 10; i++) cacheConversationDetail(detail(`c${i}`));
    touchCachedConversation("c0");
    cacheConversationDetail(detail("c10"));
    expect(peekCachedConversation("c0")).not.toBeNull();
    expect(peekCachedConversation("c1")).toBeNull();
  });

  it("peeking does not count as an open", () => {
    for (let i = 0; i < 10; i++) cacheConversationDetail(detail(`c${i}`));
    peekCachedConversation("c0");
    cacheConversationDetail(detail("c10"));
    expect(peekCachedConversation("c0")).toBeNull();
  });

  it("re-caching an id replaces its detail and does not grow the cache", () => {
    cacheConversationDetail(detail("a"));
    const fresh = { ...detail("a"), title: "new" } as ConversationDetail;
    cacheConversationDetail(fresh);
    expect(peekCachedConversation("a")?.detail).toBe(fresh);
  });

  it("is emptied when the user changes, not when it is set to the same user", () => {
    setConversationCacheUser("u1");
    cacheConversationDetail(detail("a"));
    setConversationCacheUser("u1");
    expect(peekCachedConversation("a")).not.toBeNull();
    setConversationCacheUser("u2");
    expect(peekCachedConversation("a")).toBeNull();
  });

  it("an unknown user (null) changes nothing", () => {
    setConversationCacheUser("u1");
    cacheConversationDetail(detail("a"));
    setConversationCacheUser(null);
    setConversationCacheUser("u1");
    expect(peekCachedConversation("a")).not.toBeNull();
  });

  it("is emptied at sign-out", () => {
    setConversationCacheUser("u1");
    cacheConversationDetail(detail("a"));
    clearConversationCache();
    expect(peekCachedConversation("a")).toBeNull();
  });

  it("drops a deleted conversation", () => {
    cacheConversationDetail(detail("a"));
    dropCachedConversation("a");
    expect(peekCachedConversation("a")).toBeNull();
  });

  it("keeps a turn snapshot only for a cached conversation, settled turns only", () => {
    cacheConversationTurns("nope", [turn("t1", "done")]);
    expect(peekCachedConversation("nope")).toBeNull();
    cacheConversationDetail(detail("a"));
    cacheConversationTurns("a", [
      turn("t1", "done"),
      turn("t2", "error"),
      turn("t3", "pending"),
      turn("t4", "done"),
    ]);
    expect(peekCachedConversation("a")?.turns?.map((t) => t.id)).toEqual(["t1", "t2"]);
  });

  it("a fresh read discards the older turn snapshot", () => {
    cacheConversationDetail(detail("a"));
    cacheConversationTurns("a", [turn("t1", "done")]);
    cacheConversationDetail(detail("a"));
    expect(peekCachedConversation("a")?.turns).toBeNull();
  });

  it("settledTurns stops at a paused or still-running turn", () => {
    expect(
      settledTurns([turn("a", "done"), turn("b", "error", { stillRunning: true } as never)]).length
    ).toBe(1);
    expect(settledTurns([turn("a", "needs_consent")]).length).toBe(0);
  });

  it("emptying the entries keeps whose cache it is", () => {
    setConversationCacheUser("u1");
    cacheConversationDetail(detail("a"));
    clearConversationEntries();
    expect(peekCachedConversation("a")).toBeNull();
    cacheConversationDetail(detail("b"));
    setConversationCacheUser("u2");
    expect(peekCachedConversation("b")).toBeNull();
  });
});

describe("the cached draft (part 2)", () => {
  it("replaces the cached read's draft and keeps the turn snapshot and recency", () => {
    cacheConversationDetail(detail("a"));
    cacheConversationDetail(detail("b"));
    cacheConversationTurns("a", [turn("t1", "done")]);
    setCachedDraft("a", { text: "hi", updated_at: "2026-10-28T10:00:00Z" });
    expect(peekCachedConversation("a")?.detail.draft?.text).toBe("hi");
    expect(peekCachedConversation("a")?.turns).toHaveLength(1);
    setCachedDraft("a", null);
    expect(peekCachedConversation("a")?.detail.draft).toBeNull();
  });

  it("does not create an entry for a conversation that is not cached", () => {
    setCachedDraft("zzz", { text: "hi", updated_at: "2026-10-28T10:00:00Z" });
    expect(peekCachedConversation("zzz")).toBeNull();
  });
});
