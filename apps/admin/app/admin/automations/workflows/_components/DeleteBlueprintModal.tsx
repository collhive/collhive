"use client";

import { ConfirmModal } from "@collhive/chat-ui";
import type { BlueprintAdminListItem } from "@collhive/types";

import { useConfirmAction } from "@/app/admin/_lib/useConfirmAction";
import { useClient } from "@/lib/client";

/**
 * Delete confirm — 409 while instances exist is EXPLAINED, not a bare
 * failure: `delete_blueprint` refuses with a
 * message naming exactly how many users currently have it enabled
 * (`backend/services/automation_blueprints_admin.py::delete_blueprint`) —
 * this modal surfaces that message verbatim, mirroring
 * `DeletePersonaModal`'s own 409-explained pattern. Built on the shared
 * `useConfirmAction` state machine (jscpd close-out) — see
 * that hook's own header comment. `ApiError.message` already carries the
 * backend's own explanation, so no special-casing is needed here beyond
 * the default `mapError`.
 */
export function DeleteBlueprintModal({
  blueprint,
  onClose,
  onDeleted,
}: {
  blueprint: BlueprintAdminListItem;
  onClose: () => void;
  onDeleted: () => void;
}) {
  const client = useClient();
  const {
    busy: deleting,
    error,
    confirm,
  } = useConfirmAction(() => client.admin.deleteBlueprint(blueprint.id), {
    onSuccess: onDeleted,
    fallbackMessage: "Failed to delete blueprint",
  });

  return (
    <ConfirmModal
      title="Delete Blueprint"
      description={
        <>
          Are you sure you want to delete{" "}
          <strong style={{ color: "var(--color-text-primary)" }}>{blueprint.display_name}</strong>?
          This cannot be undone.
        </>
      }
      onCancel={onClose}
      onConfirm={confirm}
      confirmLabel="Delete"
      busyLabel="Deleting…"
      busy={deleting}
      variant="danger"
      maxWidth={384}
      showCloseButton
    >
      {error && (
        <p
          className="text-xs"
          data-testid="delete-blueprint-error"
          style={{ color: "var(--color-error)" }}
        >
          {error}
        </p>
      )}
    </ConfirmModal>
  );
}
