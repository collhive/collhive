"use client";

import { ConfirmModal } from "@collhive/chat-ui";

/** Try it on a tool that is not marked read-only: a plain yes/no confirm (no typed input). */
export function ConfirmTryRunModal({
  toolName,
  onCancel,
  onConfirm,
}: {
  toolName: string;
  onCancel: () => void;
  onConfirm: () => void;
}) {
  return (
    <ConfirmModal
      title={`Run ${toolName}`}
      description="This tool is not marked read-only. Try it runs it for real, as you, against the real system."
      onCancel={onCancel}
      onConfirm={onConfirm}
      confirmLabel="Run it"
      busy={false}
      maxWidth={420}
      showCloseButton
    />
  );
}
