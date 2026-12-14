import type { createClient } from "@collhive/api-client";
import type { EmployeePersonaHistory } from "@collhive/types";
import { useEffect, useState } from "react";

type Client = ReturnType<typeof createClient> | null;

interface UsePersonaHistoryResult {
  history: EmployeePersonaHistory | null;
  loading: boolean;
  /** True when the most recent fetch attempt failed — the caller renders
   * an error state with a retry action, never the empty-state text, which would misreport "no history"
   * for what is actually "couldn't ask." Reset to `false` the instant a
   * new fetch (a `refetch()` call, including the user's own retry, or any
   * dependency-driven refetch) starts. */
  error: boolean;
  refetch: () => Promise<void>;
}

/**
 * The persona track record — backs the
 * "History" section on the expanded Workforce persona card. Mirrors
 * `useDeliveries`/`usePersonas`'s shape, with two differences:
 *
 *   - `personaId` is nullable — passing `null` (no persona currently
 *     expanded) clears any stale history and fetches nothing. The card
 *     that owns this hook is only ever mounted for the CURRENTLY expanded
 *     persona (`WorkforceSection`'s accordion), so simply calling this
 *     hook from that card already gives "lazy-fetched when the card
 *     expands" for free — no separate expand/collapse wiring needed here.
 *   - `refreshToken` (bump it to force exactly one refetch) lets the
 *     caller invalidate the cached history on an event this hook has no
 *     way to observe itself. The live bump sites are
 *     `ChatScreen.tsx`'s `onConversationCreated` (a new conversation may
 *     have just pinned the currently-expanded persona) and a run settling in `AutomationsScreen` / `AutomationInstanceScreen`
 *     (via the `pollAutomationRunUntilTerminal` hook-up). Those two had
 *     been removed because both screens
 *     then replaced the sidebar tree, so this hook's owner was unmounted
 *     while either callback could fire; they open in the main panel now
 *     and the sidebar stays live, so the bump reaches the card again.
 */
export function usePersonaHistory(
  client: Client,
  personaId: string | null,
  refreshToken = 0
): UsePersonaHistoryResult {
  const [history, setHistory] = useState<EmployeePersonaHistory | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState(false);

  async function refetch() {
    if (!client || !personaId) return;
    setLoading(true);
    setError(false);
    try {
      const result = await client.getPersonaHistory(personaId);
      setHistory(result);
    } catch {
      setError(true);
    } finally {
      setLoading(false);
    }
  }

  // biome-ignore lint/correctness/useExhaustiveDependencies: refetch is stable when client/personaId are stable
  useEffect(() => {
    if (!client || !personaId) {
      setHistory(null);
      setError(false);
      return;
    }
    void refetch();
  }, [client, personaId, refreshToken]);

  return { history, loading, error, refetch };
}
