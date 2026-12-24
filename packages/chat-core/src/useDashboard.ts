import type { createClient } from "@collhive/api-client";
import type { DashboardOut } from "@collhive/types";
import { useEffect, useRef, useState } from "react";

type Client = ReturnType<typeof createClient> | null;

/** A burst of frames (a turn's end moves several dots) is one read. */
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
}

/**
 * `GET /api/dashboard`, read once on mount and again whenever the chat is told
 * something changed. The chat feeds it the user-channel frames the sidebar dots
 * already use, so the dashboard moves with them without polling.
 */
export function useDashboard(client: Client): UseDashboardResult {
  const [data, setData] = useState<DashboardOut | null>(null);
  const [loading, setLoading] = useState(true);
  const timerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  // A response of an older request never replaces a newer one.
  const requestRef = useRef(0);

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
      void refetch();
    }, DASHBOARD_REFETCH_DELAY_MS);
  }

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

  return { data, loading, refetch, noteChange };
}
