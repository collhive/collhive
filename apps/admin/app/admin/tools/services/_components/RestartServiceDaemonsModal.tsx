"use client";

import { ConfirmModal } from "@collhive/chat-ui";
import type { ServiceDaemonsRestartResponse } from "@collhive/types";
import { useConfirmAction } from "@/app/admin/_lib/useConfirmAction";
import { apiErrorText } from "@/lib/apiErrorText";
import { useClient } from "@/lib/client";

export const RESTART_DAEMONS_DESCRIPTION =
  "Restart this service's daemons? A daemon CollHive gave up on is tried again, and the service's running containers end: a call running in one is lost, and the next call starts a new container with every daemon.";

/** Restart a service's daemons - a plain yes/no `ConfirmModal`, no typed input. */
export function RestartServiceDaemonsModal({
  serviceId,
  serviceName,
  onClose,
  onRestarted,
}: {
  serviceId: string;
  serviceName: string;
  onClose: () => void;
  onRestarted: (result: ServiceDaemonsRestartResponse) => void;
}) {
  const client = useClient();
  const { busy, error, confirm } = useConfirmAction(
    () => client.admin.restartServiceDaemons(serviceId),
    {
      onSuccess: onRestarted,
      fallbackMessage: "Failed to restart the daemons",
      mapError: (e) => apiErrorText(e, "Failed to restart the daemons"),
    }
  );

  return (
    <ConfirmModal
      title="Restart daemons"
      description={
        <>
          <span className="block">{RESTART_DAEMONS_DESCRIPTION}</span>
          <span className="mt-1 block text-xs" style={{ color: "var(--color-text-muted)" }}>
            {serviceName}
          </span>
        </>
      }
      onCancel={onClose}
      onConfirm={confirm}
      confirmLabel="Restart"
      busyLabel="Restarting…"
      busy={busy}
      variant="danger"
      maxWidth={420}
      showCloseButton
    >
      {error && (
        <p
          className="text-xs"
          role="alert"
          data-testid="restart-daemons-error"
          style={{ color: "var(--color-error)" }}
        >
          {error}
        </p>
      )}
    </ConfirmModal>
  );
}
