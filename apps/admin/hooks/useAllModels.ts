"use client";

import type { CollHiveClient } from "@collhive/api-client";
import type { ModelResponse, ProviderResponse } from "@collhive/types";
import { useEffect, useSyncExternalStore } from "react";
import { useClient } from "@/lib/client";
import { createSharedResource } from "@/lib/sharedResource";

export type ModelOption = {
  id: string;
  label: string;
  /** The model's own flag. */
  enabled: boolean;
  /** Its provider's flag — a model of a disabled provider is skipped at
   * runtime too (`ModelListEditor` flags both). */
  providerEnabled: boolean;
};

async function loadAllModels(client: CollHiveClient): Promise<ModelOption[]> {
  const providers: ProviderResponse[] = await client.admin.listProviders();
  const settled = await Promise.allSettled(
    providers.map((p) =>
      client.admin.listModels(p.id).then((models: ModelResponse[]) =>
        models.map((m) => ({
          id: m.id,
          label: `${p.name} / ${m.display_name}`,
          enabled: m.enabled,
          // A response without the flag counts as enabled.
          providerEnabled: p.enabled !== false,
        }))
      )
    )
  );
  return settled.flatMap((r) => (r.status === "fulfilled" ? r.value : []));
}

const allModels = createSharedResource<ModelOption[]>(loadAllModels, []);

/**
 * Invalidate the shared model list after a model or provider write — every mounted `ModelSelect` refetches once.
 */
export const invalidateAllModels = allModels.invalidate;

/**
 * Every model of every provider as a picker option, labelled
 * "<provider> / <model>". ONE shared fetch for every caller on the page
 * (`lib/sharedResource.ts`): a page with twenty `ModelSelect`s loads the
 * list once, and a picker mounted after the load renders it synchronously.
 */
export function useAllModels() {
  const client = useClient();
  const snapshot = useSyncExternalStore(
    allModels.subscribe,
    allModels.getSnapshot,
    allModels.getSnapshot
  );
  useEffect(() => {
    allModels.ensure(client);
  }, [client]);
  return { options: snapshot.data, loading: snapshot.loading };
}
