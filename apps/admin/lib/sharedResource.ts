import { AGENT_NAVIGATE_EVENT } from "./agentEvents";
import type { CollHiveClient } from "./client";

/**
 * One fetch shared by every consumer of a page-wide reference list (issue
 * the reuse requirement): `useAllModels` (every
 * `ModelSelect`) and `useAllChains` (every `ChainSelect`). Many
 * pickers on one page share it; without this each picker re-fetched the providers
 * and every provider's models.
 *
 * **Why a module-level store, not a context provider.** The pickers are
 * rendered by many pages (Models, persona editor/new, the skill form, the
 * Chains tab, every `ModelSetting`'s list) and by their tests, none of which
 * mount a common provider below `AuthProvider`; a provider would have to be
 * wired into the admin layout AND every test harness, and a picker rendered
 * outside it would silently fall back to its own fetch — the bug again.
 * A module-level store needs no wiring: every hook instance in the tab
 * subscribes to the same `useSyncExternalStore` snapshot.
 *
 * **Freshness — stale-while-revalidate:**
 * - **on mount:** whenever the first consumer mounts (no picker was mounted
 *   before), the list is revalidated in the background while the cached
 *   copy keeps rendering. So opening a picker always shows current data —
 *   including changes made in another tab, by another admin, or by an
 *   Admin Assistant tool that does not navigate (the model write tools
 *   don't). Consumers mounting together share that one load;
 * - **explicit:** the pages that write models/providers (`/admin/providers`,
 *   `/admin/providers/new`) or chains (the Chains tab) call the resource's
 *   `invalidate()` after each write; mounted consumers refetch at once and
 *   keep showing the previous list meanwhile (no spinner flash, no remount
 *   of a focused `<select>`);
 * - an `AGENT_NAVIGATE_EVENT` (the Admin Assistant's navigation after a
 *   write that navigates) invalidates every resource too;
 * - **a failed load is never treated as fresh:** the next mount or
 *   `ensure` retries it.
 *
 * Once loaded, a newly mounted consumer gets the data synchronously on its
 * first render — which is what lets `OrderedListEditor` focus a just-added
 * row's picker immediately.
 *
 * Tests: `resetSharedResourcesForTests()` (run before every admin test by
 * `apps/admin/vitest.setup.admin.ts`) drops all cached data, so one test's
 * fetch mock never leaks into the next.
 */
export interface SharedSnapshot<T> {
  data: T;
  /** True until the first load has finished (success or failure). */
  loading: boolean;
}

export interface SharedResource<T> {
  subscribe: (listener: () => void) => () => void;
  getSnapshot: () => SharedSnapshot<T>;
  /** Start the load if nothing is loaded or loading (idempotent). */
  ensure: (client: CollHiveClient) => void;
  /** Drop the cached data's freshness; mounted consumers refetch now. */
  invalidate: () => void;
}

const registry = new Set<{ reset: () => void; invalidate: () => void }>();

export function createSharedResource<T>(
  load: (client: CollHiveClient) => Promise<T>,
  empty: T
): SharedResource<T> {
  let snapshot: SharedSnapshot<T> = { data: empty, loading: true };
  let fresh = false;
  let inflight = false;
  let generation = 0;
  let lastClient: CollHiveClient | null = null;
  const listeners = new Set<() => void>();

  const emit = () => {
    for (const l of listeners) l();
  };

  function ensure(client: CollHiveClient) {
    lastClient = client;
    if (fresh || inflight) return;
    inflight = true;
    const gen = generation;
    load(client)
      .then(
        (data) => {
          if (gen !== generation) return;
          snapshot = { data, loading: false };
          // Only a SUCCESSFUL load is fresh: a failed one is retried by the
          // next mount or `ensure`, never kept for the life of the tab.
          fresh = true;
        },
        () => {
          if (gen !== generation) return;
          // Keep whatever was shown before; callers render gracefully.
          snapshot = { data: snapshot.data, loading: false };
        }
      )
      .finally(() => {
        if (gen !== generation) return;
        inflight = false;
        emit();
      });
  }

  function invalidate() {
    generation += 1;
    fresh = false;
    inflight = false;
    if (listeners.size > 0 && lastClient) ensure(lastClient);
  }

  function reset() {
    generation += 1;
    fresh = false;
    inflight = false;
    lastClient = null;
    snapshot = { data: empty, loading: true };
  }

  registry.add({ reset, invalidate });

  return {
    subscribe: (listener) => {
      // Stale-while-revalidate: the first consumer to mount (0 -> 1) marks
      // the list stale, so its `ensure` refetches in the background while
      // the cached data keeps rendering synchronously. Pickers mounting
      // alongside it (or later, while one is still mounted) share that
      // one load.
      if (listeners.size === 0) fresh = false;
      listeners.add(listener);
      return () => {
        listeners.delete(listener);
      };
    },
    getSnapshot: () => snapshot,
    ensure,
    invalidate,
  };
}

/** Invalidate every shared resource (on an Admin Assistant navigation). */
export function invalidateAllSharedResources() {
  for (const r of registry) r.invalidate();
}

/** Test-only: forget every cached list. */
export function resetSharedResourcesForTests() {
  for (const r of registry) r.reset();
}

if (typeof window !== "undefined") {
  window.addEventListener(AGENT_NAVIGATE_EVENT, invalidateAllSharedResources);
}
