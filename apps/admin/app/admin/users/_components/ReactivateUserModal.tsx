"use client";

import { ConfirmModal } from "@collhive/chat-ui";
import type { UserAdminResponse } from "@collhive/types";
import { useConfirmAction } from "@/app/admin/_lib/useConfirmAction";
import { useClient } from "@/lib/client";

export function ReactivateUserModal({
  user,
  onClose,
  onReactivated,
}: {
  user: UserAdminResponse;
  onClose: () => void;
  onReactivated: (updated: UserAdminResponse) => void;
}) {
  const client = useClient();
  const { busy, error, confirm } = useConfirmAction(() => client.admin.reactivateUser(user.id), {
    onSuccess: onReactivated,
    fallbackMessage: "Failed to reactivate user",
  });

  return (
    <ConfirmModal
      title="Reactivate user"
      description={
        <>
          Restores <strong style={{ color: "var(--color-text-primary)" }}>{user.email}</strong>'s
          ability to sign in.
        </>
      }
      onCancel={onClose}
      onConfirm={confirm}
      confirmLabel="Reactivate"
      busyLabel="Reactivating…"
      busy={busy}
      variant="primary"
      maxWidth={400}
      showCloseButton
      error={error}
    />
  );
}
