"use client";

import { ConfirmModal } from "@collhive/chat-ui";
import { useConfirmAction } from "@/app/admin/_lib/useConfirmAction";
import { apiErrorText } from "@/lib/apiErrorText";
import { useClient } from "@/lib/client";

/**
 * Delete an execution environment — a plain yes/no `ConfirmModal`. The
 * delete also removes it from every persona and security profile. While a
 * shared skill still declares one of its tools the server refuses with a
 * 409 whose `detail` names those skills; that sentence shows inline here,
 * and the modal stays open.
 */
export function DeleteEnvironmentModal({
  environment,
  onClose,
  onDeleted,
}: {
  environment: { id: string; display_name: string };
  onClose: () => void;
  onDeleted: () => void;
}) {
  const client = useClient();
  const { busy, error, confirm } = useConfirmAction(
    () => client.admin.deleteExecutionEnvironment(environment.id),
    {
      onSuccess: onDeleted,
      fallbackMessage: "Failed to delete the environment",
      mapError: (e) => apiErrorText(e, "Failed to delete the environment"),
    }
  );

  return (
    <ConfirmModal
      title="Delete environment"
      description={
        <>
          Delete{" "}
          <strong style={{ color: "var(--color-text-primary)" }}>{environment.display_name}</strong>
          ? Personas lose its tools and security profiles lose their entries for it. This cannot be
          undone.
        </>
      }
      onCancel={onClose}
      onConfirm={confirm}
      confirmLabel="Delete"
      busyLabel="Deleting…"
      busy={busy}
      variant="danger"
      maxWidth={420}
      showCloseButton
    >
      {error && (
        <p
          className="text-xs"
          role="alert"
          data-testid="delete-environment-blockers"
          style={{ color: "var(--color-error)" }}
        >
          {error}
        </p>
      )}
    </ConfirmModal>
  );
}
