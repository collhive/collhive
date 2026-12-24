import type { createClient } from "@collhive/api-client";
import type { DashboardOut } from "@collhive/types";
import { useEffect, useRef, useState } from "react";

type Client = ReturnType<typeof createClient> | null;

/** A throttle: the first change starts one read this long after it, and every change
 * meanwhile rides on it (a turn's end moves several dots at once). */
export const DASHBOARD_REFETCH_DELAY_MS = 400;

interface UseDashboardResult {
  data: DashboardOut | null;
  loading: boolean;
  /** Read now. */
  refetch: () => Promise<void>;
  /**
   * Something the dashboard shows changed (a frame of the user channel, the
   * persona list): read again shortly. No timer of its own - only what the
   * sidebar's own frames announce.
   */
  noteChange: () => void;
  /** A rename or a generated title: patched in place, no read. */
  patchTitle: (conversationId: string, title: string) => void;
}

/**
 * `GET /api/dashboard`, read once on mount and again whenever the chat is told
 * something changed. The chat feeds it the user-channel frames the sidebar dots
 * already use, so the dashboard moves with them without polling.
 *
 * While *hold* is true (a turn of this chat is in flight) a due read waits: it
 * costs the backend's event loop the same CPU the turn's closing frames need, which
 * delayed the moment the composer can send again. It runs once the hold ends.
 */
export function useDashboard(client: Client, hold = false): UseDashboardResult {
  const [data, setData] = useState<DashboardOut | null>(null);
  const [loading, setLoading] = useState(true);
  const timerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  // A response of an older request never replaces a newer one.
  const requestRef = useRef(0);
  const holdRef = useRef(hold);
  holdRef.current = hold;
  // A read came due while held.
  const deferredRef = useRef(false);

  async function refetch() {
    if (!client) return;
    const mine = ++requestRef.current;
    try {
      const next = await client.getDashboard();
      if (mine === requestRef.current) setData(next);
    } catch {
      // Keep what is shown; the next change reads again.
    } finally {
      if (mine === requestRef.current) setLoading(false);
    }
  }

  function noteChange() {
    if (!client || timerRef.current !== null) return;
    timerRef.current = setTimeout(() => {
      timerRef.current = null;
      if (holdRef.current) {
        deferredRef.current = true;
        return;
      }
      void refetch();
    }, DASHBOARD_REFETCH_DELAY_MS);
  }

  function patchTitle(conversationId: string, title: string) {
    setData((prev) =>
      prev === null
        ? prev
        : {
            ...prev,
            conversations: prev.conversations.map((row) =>
              row.conversation.id === conversationId
                ? { ...row, conversation: { ...row.conversation, title } }
                : row
            ),
          }
    );
  }

  // biome-ignore lint/correctness/useExhaustiveDependencies: noteChange only reads refs
  useEffect(() => {
    if (!hold && deferredRef.current) {
      deferredRef.current = false;
      noteChange();
    }
  }, [hold]);

  // biome-ignore lint/correctness/useExhaustiveDependencies: refetch is stable when client is stable
  useEffect(() => {
    if (!client) return;
    void refetch();
    return () => {
      if (timerRef.current !== null) {
        clearTimeout(timerRef.current);
        timerRef.current = null;
      }
    };
  }, [client]);

  return { data, loading, refetch, noteChange, patchTitle };
}
