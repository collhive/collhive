"use client";

import type { ProviderResponse } from "@collhive/types";
import { useClient } from "@/lib/client";
import { EntityDeleteBlockersModal } from "./EntityDeleteBlockersModal";

/**
 * Thin wrapper over the shared `EntityDeleteBlockersModal` (jscpd
 * close-out; see that component's own header comment for why
 * this and `RemoveModelModal` were extracted from one shared shape
 * instead of two hand-rolled clones).
 */
export function RemoveProviderModal({
  provider,
  onClose,
  onRemoved,
}: {
  provider: ProviderResponse;
  onClose: () => void;
  onRemoved: () => void;
}) {
  const client = useClient();
  return (
    <EntityDeleteBlockersModal
      titleText="Remove provider"
      description={
        <>
          Remove{" "}
          <span className="font-semibold text-[var(--color-text-primary)]">{provider.name}</span>?
          This will also remove all its models and the API key. This cannot be undone.
        </>
      }
      auditHistoryNote="This provider has been used in past tool calls. Disable it instead of deleting."
      impactFn={() => client.admin.getProviderDeleteImpact(provider.id)}
      deleteFn={() => client.admin.deleteProvider(provider.id)}
      onClose={onClose}
      onRemoved={onRemoved}
    />
  );
}
