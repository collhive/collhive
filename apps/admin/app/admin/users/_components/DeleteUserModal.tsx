"use client";

import { ApiError } from "@collhive/api-client";
import { ConfirmModal } from "@collhive/chat-ui";
import type { UserAdminResponse } from "@collhive/types";
import { useConfirmAction } from "@/app/admin/_lib/useConfirmAction";
import { useClient } from "@/lib/client";

export function DeleteUserModal({
  user,
  onClose,
  onDeleted,
}: {
  user: UserAdminResponse;
  onClose: () => void;
  onDeleted: () => void;
}) {
  const client = useClient();
  const {
    busy: deleting,
    error,
    confirm,
  } = useConfirmAction(() => client.admin.deleteUser(user.id), {
    onSuccess: onDeleted,
    fallbackMessage: "Failed to delete user",
    mapError: (e) =>
      e instanceof ApiError && e.status === 409
        ? e.message || "This user has recorded activity and cannot be deleted — deactivate instead."
        : e instanceof Error
          ? e.message
          : "Failed to delete user",
  });

  return (
    <ConfirmModal
      title="Delete user"
      description={
        <>
          Are you sure you want to delete{" "}
          <strong style={{ color: "var(--color-text-primary)" }}>{user.email}</strong>? This cannot
          be undone. Only succeeds when the user has no recorded activity elsewhere — deactivate
          instead if this fails.
        </>
      }
      onCancel={onClose}
      onConfirm={confirm}
      confirmLabel="Delete"
      busyLabel="Deleting…"
      busy={deleting}
      variant="danger"
      maxWidth={400}
      showCloseButton
      error={error}
    />
  );
}
