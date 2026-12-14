import type { createClient } from "@collhive/api-client";
import type { EmployeePersona } from "@collhive/types";
import { useEffect, useRef, useState } from "react";

type Client = ReturnType<typeof createClient> | null;

interface UsePersonasResult {
  personas: EmployeePersona[];
  loading: boolean;
  /** `silent` keeps `loading` false: a refresh behind a list already on
   * screen (a turn changed it) must not flash a loading state. */
  refetch: (opts?: { silent?: boolean }) => Promise<void>;
}

/**
 * The personas the caller may select for conversation routing — backs the "Start a conversation — choose who to talk to"
 * selector. This is exactly the caller's persona
 * CONNECTIONS, in picker order — the only source of access. Mirrors `useConversations`/`useMyTokens`'s shape exactly, shared
 * across web, electron, and (once lands) mobile.
 */
export function usePersonas(client: Client): UsePersonasResult {
  const [personas, setPersonas] = useState<EmployeePersona[]>([]);
  const [loading, setLoading] = useState(true);
  // Reads can overlap (a refetch behind an open screen while another lands):
  // only the newest one's answer is kept, so an older response that arrives
  // late never overwrites a newer list.
  const requestSeq = useRef(0);

  async function refetch(opts?: { silent?: boolean }) {
    if (!client) return;
    const seq = ++requestSeq.current;
    if (opts?.silent !== true) setLoading(true);
    try {
      const list = await client.listPersonas();
      if (seq === requestSeq.current) setPersonas(list);
    } catch {
      // swallow — the selector shows its empty state until retried
    } finally {
      if (seq === requestSeq.current) setLoading(false);
    }
  }

  // biome-ignore lint/correctness/useExhaustiveDependencies: refetch is stable when client is stable
  useEffect(() => {
    if (!client) return;
    void refetch();
  }, [client]);

  return { personas, loading, refetch };
}
