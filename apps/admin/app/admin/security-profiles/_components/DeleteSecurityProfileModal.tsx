"use client";

import { ConfirmModal } from "@collhive/chat-ui";
import type { SecurityProfileListItem } from "@collhive/types";
import { useConfirmAction } from "@/app/admin/_lib/useConfirmAction";
import { useClient } from "@/lib/client";

/** Yes/no confirm for deleting a security profile. */
export function DeleteSecurityProfileModal({
  profile,
  onClose,
  onDeleted,
}: {
  profile: SecurityProfileListItem;
  onClose: () => void;
  onDeleted: () => void;
}) {
  const client = useClient();
  const { busy, error, confirm } = useConfirmAction(
    () => client.admin.deleteSecurityProfile(profile.id),
    { onSuccess: onDeleted, fallbackMessage: "Failed to delete the security profile" }
  );
  const users = profile.user_count;
  return (
    <ConfirmModal
      title="Delete security profile"
      description={
        <>
          Delete <strong style={{ color: "var(--color-text-primary)" }}>{profile.name}</strong>?
          {users > 0
            ? ` Its ${users === 1 ? "user is" : `${users} users are`} left with no profile — nothing narrowed.`
            : " No user has it."}
        </>
      }
      onCancel={onClose}
      onConfirm={confirm}
      confirmLabel="Delete"
      busyLabel="Deleting…"
      busy={busy}
      variant="danger"
      maxWidth={384}
      showCloseButton
    >
      {error && (
        <p className="text-xs" style={{ color: "var(--color-error)" }}>
          {error}
        </p>
      )}
    </ConfirmModal>
  );
}
