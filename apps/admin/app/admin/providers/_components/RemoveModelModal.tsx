"use client";

import type { ModelResponse } from "@collhive/types";
import { useClient } from "@/lib/client";
import { EntityDeleteBlockersModal } from "./EntityDeleteBlockersModal";

/**
 * Thin wrapper over the shared `EntityDeleteBlockersModal`
 * (jscpd close-out; see that component's own header comment for why
 * this and `RemoveProviderModal` were extracted from one shared shape
 * instead of two hand-rolled clones).
 */
export function RemoveModelModal({
  model,
  providerId,
  onClose,
  onRemoved,
}: {
  model: ModelResponse;
  providerId: string;
  onClose: () => void;
  onRemoved: (modelId: string) => void;
}) {
  const client = useClient();
  return (
    <EntityDeleteBlockersModal
      titleText="Remove model"
      description={
        <>
          Remove{" "}
          <span className="font-semibold text-[var(--color-text-primary)]">
            {model.display_name}
          </span>
          ? This cannot be undone.
        </>
      }
      auditHistoryNote="This model has been used in past tool calls. Disable it instead of deleting."
      impactFn={() => client.admin.getModelDeleteImpact(providerId, model.id)}
      deleteFn={() => client.admin.deleteModel(providerId, model.id)}
      onClose={onClose}
      onRemoved={() => onRemoved(model.id)}
    />
  );
}
