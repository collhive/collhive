"use client";

import type { CollHiveClient } from "@collhive/api-client";
import type { ModelChainResponse } from "@collhive/types";
import { useEffect, useSyncExternalStore } from "react";
import { useClient } from "@/lib/client";
import { createSharedResource } from "@/lib/sharedResource";

export type ChainOption = {
  id: string;
  label: string;
  /** Members in order; an empty chain adds nothing to a model list. */
  memberCount: number;
  /** Members whose model or provider is disabled (skipped at runtime). */
  unusableCount: number;
  /** The members' model ids, in order — what the chain expands to. */
  memberIds: string[];
};

async function loadAllChains(client: CollHiveClient): Promise<ChainOption[]> {
  const chains: ModelChainResponse[] = await client.admin.listModelChains();
  return chains.map((c) => ({
    id: c.id,
    label: c.name,
    memberCount: c.members.length,
    unusableCount: c.members.filter((m) => !m.usable).length,
    memberIds: c.members.map((m) => m.model_id),
  }));
}

const allChains = createSharedResource<ChainOption[]>(loadAllChains, []);

/** Invalidate the shared chain list after a chain write (or a model/provider
 * write, which changes members and their usable flags). */
export const invalidateAllChains = allChains.invalidate;

/**
 * Every model chain as a picker option — the `useAllModels`
 * counterpart `ChainSelect` reads, on the same shared store: one fetch for
 * every `ChainSelect` on the page.
 */
export function useAllChains() {
  const client = useClient();
  const snapshot = useSyncExternalStore(
    allChains.subscribe,
    allChains.getSnapshot,
    allChains.getSnapshot
  );
  useEffect(() => {
    allChains.ensure(client);
  }, [client]);
  return { options: snapshot.data, loading: snapshot.loading };
}
