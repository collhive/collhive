"use client";

import { ApiError } from "@collhive/api-client";
import { ConfirmModal } from "@collhive/chat-ui";
import type { UserAdminResponse } from "@collhive/types";
import { useConfirmAction } from "@/app/admin/_lib/useConfirmAction";
import { useClient } from "@/lib/client";

export function DeactivateUserModal({
  user,
  onClose,
  onDeactivated,
}: {
  user: UserAdminResponse;
  onClose: () => void;
  onDeactivated: (updated: UserAdminResponse) => void;
}) {
  const client = useClient();
  const { busy, error, confirm } = useConfirmAction(() => client.admin.deactivateUser(user.id), {
    onSuccess: onDeactivated,
    fallbackMessage: "Failed to deactivate user",
    mapError: (e) =>
      e instanceof ApiError && e.status === 409
        ? e.message || "Cannot deactivate this user."
        : e instanceof Error
          ? e.message
          : "Failed to deactivate user",
  });

  return (
    <ConfirmModal
      title="Deactivate user"
      description={
        <>
          Blocks <strong style={{ color: "var(--color-text-primary)" }}>{user.email}</strong> from
          signing in and immediately revokes every outstanding session. The account is kept and can
          be reactivated later.
        </>
      }
      onCancel={onClose}
      onConfirm={confirm}
      confirmLabel="Deactivate"
      busyLabel="Deactivating…"
      busy={busy}
      variant="danger"
      maxWidth={400}
      showCloseButton
      error={error}
    />
  );
}
