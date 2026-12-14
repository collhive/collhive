import type { createClient } from "@collhive/api-client";
import type { ConversationGroup, DeleteGroupResult } from "@collhive/types";
import { useEffect, useRef, useState } from "react";
import {
  applyUserChannelFrame,
  FrameJournal,
  reapplyFrames,
  type UserChannelFrame,
} from "./conversationActivity";
import { dropCachedConversation } from "./conversationCache";

type Client = ReturnType<typeof createClient> | null;

/** Rows a collapsed group shows (the former "Recent conversations" count);
 * must match the server's `CONVERSATION_GROUP_DEFAULT_LIMIT`. */
export const CONVERSATION_GROUP_COLLAPSED_COUNT = 10;
/** Rows "Show all" loads per page as the list is scrolled. */
export const CONVERSATION_GROUP_PAGE_SIZE = 50;
const REFRESH_PAGE_MAX = 100;

interface UseConversationGroupsResult {
  groups: ConversationGroup[];
  loading: boolean;
  /** Keys of the groups currently expanded ("Show all"). */
  expanded: ReadonlySet<string>;
  /** Keys with a page request in flight. */
  loadingMore: ReadonlySet<string>;
  refetch: () => Promise<void>;
  /** "Show all": expand in place and load the next page. */
  expand: (key: string) => Promise<void>;
  /** "Show less": collapse (the loaded rows are kept, only the view shrinks). */
  collapse: (key: string) => void;
  /** Load the next page of an expanded group (infinite scroll). */
  loadMore: (key: string) => Promise<void>;
  /** Delete the group's conversations except pinned ones and automation run
   * logs; resolves to what the server removed. */
  deleteGroup: (key: string, expectedCount?: number) => Promise<DeleteGroupResult | null>;
  /** Show a conversation's new title in every group at once (an
   * optimistic rename); a failed rename is undone by `refetch`. */
  setTitleLocal: (conversationId: string, title: string) => void;
  /** Apply one frame of the user channel to every
   * group: a dot change, a conversation seen elsewhere, a rename or generated
   * title, a deletion. (A conversation created on another device is the
   * caller's refetch: `version` moves.) */
  applyUserChannelFrame: (frame: UserChannelFrame) => void;
}

/**
 * The sidebar's persona-partitioned conversation groups — `GET /api/conversations/groups`. Each
 * group holds
 * its first page; "Show all" (`expand`) appends 50 at a time through the
 * keyset cursor. `version` is bumped by `useConversations` whenever the
 * caller's conversations changed (a turn completed, a pin, a delete), which
 * refetches the groups; an expanded group is reloaded to the depth it had
 * (up to 100 rows) so a pin or a new turn does not collapse it.
 */
export function useConversationGroups(client: Client, version = 0): UseConversationGroupsResult {
  const [groups, setGroups] = useState<ConversationGroup[]>([]);
  const [loading, setLoading] = useState(true);
  const [expanded, setExpanded] = useState<ReadonlySet<string>>(new Set());
  const [loadingMore, setLoadingMore] = useState<ReadonlySet<string>>(new Set());
  const groupsRef = useRef(groups);
  groupsRef.current = groups;
  const expandedRef = useRef(expanded);
  expandedRef.current = expanded;
  const inFlightRef = useRef(new Set<string>());
  const initialLoadDoneRef = useRef(false);
  // Drops a response that a newer refetch has overtaken.
  const generationRef = useRef(0);
  // Frames received lately, re-applied to a response that was read while they
  // arrived.
  const journalRef = useRef(new FrameJournal());

  async function refetch() {
    if (!client) return;
    const generation = ++generationRef.current;
    const mark = journalRef.current.mark();
    if (!initialLoadDoneRef.current) setLoading(true);
    try {
      const fresh = await client.listConversationGroups({
        limit: CONVERSATION_GROUP_COLLAPSED_COUNT,
      });
      const deepened = await Promise.all(
        fresh.map(async (group) => {
          if (!expandedRef.current.has(group.key)) return group;
          // A first page is every pin PLUS `limit` unpinned rows, so the depth to
          // reload is the loaded rows minus the pins - counting them would grow
          // the group by its pins on every refetch.
          const rows = groupsRef.current.find((g) => g.key === group.key)?.conversations ?? [];
          // In a persona group the first page also carries automation result
          // threads and run logs that ride along outside the page size; counting them would deepen the group by that many each refetch.
          const personaGroup = group.kind === "persona";
          const unpinnedLoaded = rows.filter(
            (c) =>
              !c.pinned &&
              !(personaGroup && (c.is_monitoring === true || c.automation_run_id != null))
          ).length;
          const limit = Math.min(
            REFRESH_PAGE_MAX,
            Math.max(unpinnedLoaded, CONVERSATION_GROUP_PAGE_SIZE)
          );
          const page = await client.getConversationGroupPage(group.key, { limit });
          return { ...group, conversations: page.conversations, next_cursor: page.next_cursor };
        })
      );
      if (generation !== generationRef.current) return;
      const frames = journalRef.current.since(mark);
      setGroups(
        frames.length === 0
          ? deepened
          : deepened.map((g) => ({ ...g, conversations: reapplyFrames(g.conversations, frames) }))
      );
      // A group that emptied out can no longer be expanded.
      const keys = new Set(deepened.map((g) => g.key));
      setExpanded((prev) => new Set([...prev].filter((k) => keys.has(k))));
      initialLoadDoneRef.current = true;
    } catch {
      // swallow — the sidebar keeps its last groups
    } finally {
      if (generation === generationRef.current) setLoading(false);
    }
  }

  // biome-ignore lint/correctness/useExhaustiveDependencies: refetch is stable when client is stable
  useEffect(() => {
    if (!client) return;
    void refetch();
  }, [client, version]);

  async function loadMore(key: string) {
    if (!client || inFlightRef.current.has(key)) return;
    const group = groupsRef.current.find((g) => g.key === key);
    if (!group?.next_cursor) return;
    inFlightRef.current.add(key);
    setLoadingMore((prev) => new Set(prev).add(key));
    try {
      const page = await client.getConversationGroupPage(key, {
        cursor: group.next_cursor,
        limit: CONVERSATION_GROUP_PAGE_SIZE,
      });
      setGroups((prev) =>
        prev.map((g) => {
          if (g.key !== key) return g;
          const known = new Set(g.conversations.map((c) => c.id));
          return {
            ...g,
            conversations: [
              ...g.conversations,
              ...page.conversations.filter((c) => !known.has(c.id)),
            ],
            next_cursor: page.next_cursor,
          };
        })
      );
    } catch {
      // swallow — the "Show all" scroll simply stops; a later scroll retries
    } finally {
      inFlightRef.current.delete(key);
      setLoadingMore((prev) => {
        const next = new Set(prev);
        next.delete(key);
        return next;
      });
    }
  }

  async function expand(key: string) {
    setExpanded((prev) => new Set(prev).add(key));
    await loadMore(key);
  }

  function collapse(key: string) {
    setExpanded((prev) => {
      const next = new Set(prev);
      next.delete(key);
      return next;
    });
  }

  async function deleteGroup(key: string, expectedCount?: number) {
    if (!client) return null;
    const result = await client.deleteConversationGroup(key, expectedCount);
    for (const id of result.deleted_ids) dropCachedConversation(id);
    await refetch();
    return result;
  }

  function setTitleLocal(conversationId: string, title: string) {
    setGroups((prev) =>
      prev.map((g) => ({
        ...g,
        conversations: g.conversations.map((c) => (c.id === conversationId ? { ...c, title } : c)),
      }))
    );
  }

  function applyFrame(frame: UserChannelFrame) {
    if (frame.type === "conversation_added") return;
    if (frame.type === "conversation_deleted") dropCachedConversation(frame.conversation_id);
    journalRef.current.record(frame);
    setGroups((prev) => {
      let changed = false;
      const next = prev
        .map((g) => {
          const conversations = applyUserChannelFrame(g.conversations, frame);
          if (conversations === g.conversations) return g;
          changed = true;
          return { ...g, conversations };
        })
        .filter(
          (g) =>
            frame.type !== "conversation_deleted" || g.conversations.length > 0 || !!g.next_cursor
        );
      return changed ? next : prev;
    });
  }

  return {
    groups,
    loading,
    expanded,
    loadingMore,
    refetch,
    expand,
    collapse,
    loadMore,
    deleteGroup,
    setTitleLocal,
    applyUserChannelFrame: applyFrame,
  };
}
