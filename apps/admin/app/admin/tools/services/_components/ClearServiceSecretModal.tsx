"use client";

import { ConfirmModal } from "@collhive/chat-ui";
import { useConfirmAction } from "@/app/admin/_lib/useConfirmAction";
import { useClient } from "@/lib/client";
import { serviceErrorText } from "@/lib/services";

/** Clear a secret - a plain yes/no `ConfirmModal`. Calls that read it fail until it is set again. */
export function ClearServiceSecretModal({
  serviceId,
  name,
  onClose,
  onCleared,
}: {
  serviceId: string;
  name: string;
  onClose: () => void;
  onCleared: () => void;
}) {
  const client = useClient();
  const { busy, error, confirm } = useConfirmAction(
    () => client.admin.clearServiceSecret(serviceId, name),
    {
      onSuccess: onCleared,
      fallbackMessage: "Failed to clear the secret",
      mapError: (e) => serviceErrorText(e, "Failed to clear the secret"),
    }
  );
  return (
    <ConfirmModal
      title={`Clear ${name}`}
      description={`Clear ${name}? Calls that read it will fail until you set it again.`}
      onCancel={onClose}
      onConfirm={confirm}
      confirmLabel="Clear"
      busyLabel="Clearing…"
      busy={busy}
      variant="danger"
      maxWidth={420}
      showCloseButton
    >
      {error && (
        <p className="text-xs" role="alert" style={{ color: "var(--color-error)" }}>
          {error}
        </p>
      )}
    </ConfirmModal>
  );
}
