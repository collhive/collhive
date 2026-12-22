"use client";

import { ConfirmModal } from "@collhive/chat-ui";

/**
 * The confirm before a tools list's row menu turns a service, environment or
 * MCP server off: employees lose its tools at once, so it asks first.
 */
export function DisableToolModal({
  name,
  onCancel,
  onConfirm,
}: {
  name: string;
  onCancel: () => void;
  onConfirm: () => void;
}) {
  return (
    <ConfirmModal
      title="Disable"
      description={
        <>
          Disable <strong style={{ color: "var(--color-text-primary)" }}>«{name}»</strong>?
          Employees lose its tools right away.
        </>
      }
      onCancel={onCancel}
      onConfirm={onConfirm}
      confirmLabel="Disable"
      variant="danger"
      maxWidth={420}
      showCloseButton
    />
  );
}
