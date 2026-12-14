import type { createClient } from "@collhive/api-client";
import type { ConversationSummary } from "@collhive/types";
import { useEffect, useRef, useState } from "react";
import {
  applyUserChannelFrame,
  FrameJournal,
  reapplyFrames,
  type UserChannelFrame,
} from "./conversationActivity";
import { clearConversationEntries, dropCachedConversation } from "./conversationCache";

type Client = ReturnType<typeof createClient> | null;

interface UseConversationsResult {
  conversations: ConversationSummary[];
  /** Bumped whenever the caller's conversations changed (a refetch landed or
   * one was deleted) — `useConversationGroups` refetches on it. */
  version: number;
  loading: boolean;
  refetch: () => Promise<void>;
  deleteOne: (id: string) => Promise<void>;
  deleteAll: () => Promise<void>;
  setPinned: (id: string, pinned: boolean) => Promise<void>;
  /** Rename a conversation. Optimistic: the new title shows at
   * once and is rolled back, with the error rethrown, if the server refuses. */
  rename: (id: string, title: string) => Promise<void>;
  /** Apply one frame of the user channel: a dot
   * change, a conversation seen elsewhere, a rename or generated title, a
   * deletion - in place; a conversation created on another device refetches. */
  applyUserChannelFrame: (frame: UserChannelFrame) => void;
}

export function useConversations(client: Client): UseConversationsResult {
  const [conversations, setConversations] = useState<ConversationSummary[]>([]);
  const [loading, setLoading] = useState(true);
  const [version, setVersion] = useState(0);
  // After the first successful fetch, subsequent refetch() calls update silently
  // (no skeleton flash) so the sidebar doesn't flicker on every turn completion.
  const initialLoadDoneRef = useRef(false);
  // Frames received lately: a refetch's response is brought up to date with the
  // ones that arrived while it was in flight.
  const journalRef = useRef(new FrameJournal());

  async function refetch() {
    if (!client) return;
    if (!initialLoadDoneRef.current) setLoading(true);
    const mark = journalRef.current.mark();
    try {
      const list = reapplyFrames(
        await client.listConversations({ limit: 50 }),
        journalRef.current.since(mark)
      );
      setConversations(list);
      initialLoadDoneRef.current = true;
      setVersion((n) => n + 1);
    } catch {
      // swallow — sidebar shows stale list
    } finally {
      setLoading(false);
    }
  }

  // biome-ignore lint/correctness/useExhaustiveDependencies: refetch is stable when client is stable
  useEffect(() => {
    if (!client) return;
    void refetch();
  }, [client]);

  async function deleteOne(id: string) {
    if (!client) return;
    await client.deleteConversation(id);
    dropCachedConversation(id);
    setConversations((prev) => prev.filter((c) => c.id !== id));
    setVersion((n) => n + 1);
  }

  async function deleteAll() {
    if (!client) return;
    await client.deleteAllConversations();
    clearConversationEntries();
    setConversations([]);
    setVersion((n) => n + 1);
  }

  async function setPinned(id: string, pinned: boolean) {
    if (!client) return;
    await client.patchConversation(id, { pinned });
    await refetch();
  }

  async function rename(id: string, title: string) {
    if (!client) return;
    const previous = conversations.find((c) => c.id === id)?.title ?? null;
    setConversations((prev) => prev.map((c) => (c.id === id ? { ...c, title } : c)));
    try {
      const updated = await client.patchConversation(id, { title });
      setConversations((prev) =>
        prev.map((c) => (c.id === id ? { ...c, title: updated.title ?? title } : c))
      );
      setVersion((n) => n + 1);
    } catch (err) {
      setConversations((prev) => prev.map((c) => (c.id === id ? { ...c, title: previous } : c)));
      throw err;
    }
  }

  function applyFrame(frame: UserChannelFrame) {
    if (frame.type === "conversation_added") {
      void refetch();
      return;
    }
    journalRef.current.record(frame);
    setConversations((prev) => applyUserChannelFrame(prev, frame));
    if (frame.type === "conversation_deleted") {
      dropCachedConversation(frame.conversation_id);
      setVersion((n) => n + 1);
    }
  }

  return {
    conversations,
    version,
    loading,
    refetch,
    deleteOne,
    deleteAll,
    setPinned,
    rename,
    applyUserChannelFrame: applyFrame,
  };
}
