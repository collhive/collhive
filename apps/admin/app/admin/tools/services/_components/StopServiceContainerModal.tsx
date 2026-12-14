"use client";

import { ConfirmModal } from "@collhive/chat-ui";
import type { ServiceContainerSummary } from "@collhive/types";
import { useConfirmAction } from "@/app/admin/_lib/useConfirmAction";
import { apiErrorText } from "@/lib/apiErrorText";
import { useClient } from "@/lib/client";
import { versionLabel } from "@/lib/services";

export const STOP_CONTAINER_DESCRIPTION =
  "Stop this container? A call running in it is lost; the next call starts a new one.";

/**
 * Stop a service's warm container - a plain yes/no `ConfirmModal`, no typed
 * input. A container that already ended counts as stopped (the server
 * answers `stopped: false`, or 404 once it is gone), so the list just
 * refreshes.
 */
export function StopServiceContainerModal({
  container,
  onClose,
  onStopped,
}: {
  container: Pick<ServiceContainerSummary, "id" | "service" | "revision_number">;
  onClose: () => void;
  onStopped: () => void;
}) {
  const client = useClient();
  const { busy, error, confirm } = useConfirmAction(
    async () => {
      try {
        await client.admin.stopServiceContainer(container.id);
      } catch (e) {
        if ((e as { status?: unknown } | null)?.status === 404) return;
        throw e;
      }
    },
    {
      onSuccess: onStopped,
      fallbackMessage: "Failed to stop the container",
      mapError: (e) => apiErrorText(e, "Failed to stop the container"),
    }
  );

  return (
    <ConfirmModal
      title="Stop container"
      description={
        <>
          <span className="block">{STOP_CONTAINER_DESCRIPTION}</span>
          <span className="mt-1 block text-xs" style={{ color: "var(--color-text-muted)" }}>
            {container.service.display_name}
            {container.revision_number != null && ` · ${versionLabel(container.revision_number)}`}
          </span>
        </>
      }
      onCancel={onClose}
      onConfirm={confirm}
      confirmLabel="Stop"
      busyLabel="Stopping…"
      busy={busy}
      variant="danger"
      maxWidth={420}
      showCloseButton
    >
      {error && (
        <p
          className="text-xs"
          role="alert"
          data-testid="stop-container-error"
          style={{ color: "var(--color-error)" }}
        >
          {error}
        </p>
      )}
    </ConfirmModal>
  );
}
