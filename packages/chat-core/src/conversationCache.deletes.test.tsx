/**
 * A deleted conversation can no longer be painted from the cache -
 * whether the server said so (`conversation_deleted`) or this tab deleted it.
 */
import type { createClient } from "@collhive/api-client";
import type { ConversationDetail, ConversationSummary } from "@collhive/types";
import { act, renderHook, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  cacheConversationDetail,
  clearConversationCache,
  peekCachedConversation,
  setConversationCacheUser,
} from "./conversationCache";
import { useConversationGroups } from "./useConversationGroups";
import { useConversations } from "./useConversations";

function conv(id: string): ConversationSummary {
  return {
    id,
    created_at: "2026-10-01T00:00:00Z",
    last_message_at: "2026-10-01T00:00:00Z",
    message_count: 2,
    title: id,
    pinned: false,
  };
}

function seed(...ids: string[]) {
  for (const id of ids)
    cacheConversationDetail({ id, messages: [] } as unknown as ConversationDetail);
}

function fakeClient() {
  return {
    listConversations: vi.fn().mockResolvedValue([conv("a"), conv("b")]),
    listConversationGroups: vi.fn().mockResolvedValue([]),
    deleteConversation: vi.fn().mockResolvedValue(undefined),
    deleteAllConversations: vi.fn().mockResolvedValue(undefined),
    deleteConversationGroup: vi.fn().mockResolvedValue({ deleted_ids: ["a"], kept: 0 }),
  } as unknown as ReturnType<typeof createClient>;
}

let client: ReturnType<typeof createClient>;
beforeEach(() => {
  clearConversationCache();
  client = fakeClient();
});

describe("a deleted conversation is dropped from the conversation cache", () => {
  it("on a conversation_deleted frame (another tab or device)", async () => {
    seed("a", "b");
    const { result } = renderHook(() => useConversations(client));
    await waitFor(() => expect(result.current.conversations).toHaveLength(2));
    act(() =>
      result.current.applyUserChannelFrame({ type: "conversation_deleted", conversation_id: "a" })
    );
    expect(peekCachedConversation("a")).toBeNull();
    expect(peekCachedConversation("b")).not.toBeNull();
  });

  it("on the same frame seen by the grouped sidebar", async () => {
    seed("a", "b");
    const { result } = renderHook(() => useConversationGroups(client));
    act(() =>
      result.current.applyUserChannelFrame({ type: "conversation_deleted", conversation_id: "a" })
    );
    expect(peekCachedConversation("a")).toBeNull();
    expect(peekCachedConversation("b")).not.toBeNull();
  });

  it("when this tab deletes one conversation", async () => {
    seed("a", "b");
    const { result } = renderHook(() => useConversations(client));
    await waitFor(() => expect(result.current.conversations).toHaveLength(2));
    await act(async () => {
      await result.current.deleteOne("a");
    });
    expect(peekCachedConversation("a")).toBeNull();
    expect(peekCachedConversation("b")).not.toBeNull();
  });

  it("when this tab deletes every conversation", async () => {
    setConversationCacheUser("u1");
    seed("a", "b");
    const { result } = renderHook(() => useConversations(client));
    await waitFor(() => expect(result.current.conversations).toHaveLength(2));
    await act(async () => {
      await result.current.deleteAll();
    });
    expect(peekCachedConversation("a")).toBeNull();
    expect(peekCachedConversation("b")).toBeNull();
    // Whose cache it is survives: a different user later still empties it.
    seed("c");
    setConversationCacheUser("u2");
    expect(peekCachedConversation("c")).toBeNull();
  });

  it("when this tab deletes a group, for the ids the server deleted", async () => {
    seed("a", "b");
    const { result } = renderHook(() => useConversationGroups(client));
    await act(async () => {
      await result.current.deleteGroup("other", 1);
    });
    expect(peekCachedConversation("a")).toBeNull();
    expect(peekCachedConversation("b")).not.toBeNull();
  });
});
