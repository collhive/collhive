"use client";

import { ConfirmModal } from "@collhive/chat-ui";
import type { ServiceResponse } from "@collhive/types";
import { useConfirmAction } from "@/app/admin/_lib/useConfirmAction";
import { apiErrorText } from "@/lib/apiErrorText";
import { useClient } from "@/lib/client";
import { storageBytesText } from "@/lib/services";

/**
 * Delete a service's stored data - a plain yes/no `ConfirmModal` that says how much is stored
 * (the runner's last measurement). The server stops the service's warm containers first and
 * the next call starts with an empty folder; if the runner cannot do it now (409) its sentence
 * shows inline and the modal stays open. On success the service is read again so the usage
 * the page shows is the new one.
 */
export function DeleteServiceStorageModal({
  service,
  onClose,
  onDeleted,
}: {
  service: ServiceResponse;
  onClose: () => void;
  onDeleted: (service: ServiceResponse) => void;
}) {
  const client = useClient();
  const used = service.storage_used_bytes;
  const { busy, error, confirm } = useConfirmAction(
    async () => {
      await client.admin.deleteServiceStorage(service.id);
      return client.admin.getService(service.id);
    },
    {
      onSuccess: onDeleted,
      fallbackMessage: "Failed to delete the stored data",
      mapError: (e) => apiErrorText(e, "Failed to delete the stored data"),
    }
  );

  return (
    <ConfirmModal
      title="Delete stored data"
      description={
        <>
          Delete everything{" "}
          <strong style={{ color: "var(--color-text-primary)" }}>{service.display_name}</strong>{" "}
          stored ({used == null ? "size not measured yet" : storageBytesText(used)} of{" "}
          {service.storage_size_mb} MB)? Its running containers are stopped, so a call in progress
          is lost, and its next call starts with an empty folder. This cannot be undone.
        </>
      }
      onCancel={onClose}
      onConfirm={confirm}
      confirmLabel="Delete stored data"
      busyLabel="Deleting…"
      busy={busy}
      variant="danger"
      maxWidth={440}
      showCloseButton
    >
      {error && (
        <p
          className="text-xs"
          role="alert"
          data-testid="delete-service-storage-error"
          style={{ color: "var(--color-error)" }}
        >
          {error}
        </p>
      )}
    </ConfirmModal>
  );
}
