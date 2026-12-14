"use client";

import { ApiError } from "@collhive/api-client";
import { ConfirmModal } from "@collhive/chat-ui";
import type { BlockResponse } from "@collhive/types";
import { useConfirmAction } from "@/app/admin/_lib/useConfirmAction";
import { useClient } from "@/lib/client";

export function DeleteBlockModal({
  block,
  onClose,
  onDeleted,
}: {
  block: BlockResponse;
  onClose: () => void;
  onDeleted: () => void;
}) {
  const client = useClient();
  const {
    busy: deleting,
    error,
    confirm,
  } = useConfirmAction(() => client.admin.deleteAutomationBlock(block.id), {
    onSuccess: onDeleted,
    fallbackMessage: "Failed to delete block",
    mapError: (e) =>
      e instanceof ApiError && e.status === 409
        ? e.message ||
          "This block is referenced by one or more automation steps and cannot be deleted."
        : e instanceof Error
          ? e.message
          : "Failed to delete block",
  });

  return (
    <ConfirmModal
      title="Delete Block"
      description={
        <>
          Are you sure you want to delete{" "}
          <strong style={{ color: "var(--color-text-primary)" }}>{block.display_name}</strong>? This
          cannot be undone.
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
          data-testid="delete-block-error"
          style={{ color: "var(--color-error)" }}
        >
          {error}
        </p>
      )}
    </ConfirmModal>
  );
}
