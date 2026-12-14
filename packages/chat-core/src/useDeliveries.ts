import type { createClient } from "@collhive/api-client";
import type { AutomationDeliveryOut } from "@collhive/types";
import { useEffect, useState } from "react";

type Client = ReturnType<typeof createClient> | null;

interface UseDeliveriesResult {
  deliveries: AutomationDeliveryOut[];
  loading: boolean;
  refetch: () => Promise<void>;
}

/**
 * The caller's own chat-bound run deliveries, newest first — feeds `DeliveryThreadStrip` only (the sidebar's Deliveries section is gone).
 * Mirrors `usePersonas`/`useSkills`'s shape exactly, shared across web,
 * electron, and (and the parked mobile app).
 *
 * `limit` — passed straight through to
 * `GET /api/automations/deliveries?limit=`, server default 20
 * (`AUTOMATION_DELIVERIES_DEFAULT_LIMIT`). `ChatScreen.tsx` requests the
 * server MAX (`AUTOMATION_DELIVERIES_MAX_LIMIT`, 100) for the SAME list
 * this hook returns, because it uses it to match the currently OPEN
 * conversation against a delivery for the thread strip — the lookup
 * silently misses for anything older than the fetched page. Left
 * optional (server default) rather than hardcoded here so a future,
 * genuinely list-only consumer isn't forced to over-fetch.
 */
export function useDeliveries(client: Client, opts: { limit?: number } = {}): UseDeliveriesResult {
  const [deliveries, setDeliveries] = useState<AutomationDeliveryOut[]>([]);
  const [loading, setLoading] = useState(true);
  const { limit } = opts;

  async function refetch() {
    if (!client) return;
    setLoading(true);
    try {
      const list = await client.listAutomationDeliveries(
        limit === undefined ? undefined : { limit }
      );
      setDeliveries(list);
    } catch {
      // swallow — the sidebar shows no deliveries until retried
    } finally {
      setLoading(false);
    }
  }

  // biome-ignore lint/correctness/useExhaustiveDependencies: refetch is stable when client/limit are stable
  useEffect(() => {
    if (!client) return;
    void refetch();
  }, [client, limit]);

  return { deliveries, loading, refetch };
}
