"use client";

import { ConfirmModal } from "@collhive/chat-ui";
import type { LocalMcpServerResponse } from "@collhive/types";

import { useConfirmAction } from "@/app/admin/_lib/useConfirmAction";
import { useClient } from "@/lib/client";

export function RemoveLocalServerModal({
  server,
  onClose,
  onDeleted,
}: {
  server: LocalMcpServerResponse;
  onClose: () => void;
  onDeleted: () => void;
}) {
  const client = useClient();
  const {
    busy: deleting,
    error,
    confirm,
  } = useConfirmAction(() => client.admin.deleteLocalMcpServer(server.id), {
    onSuccess: onDeleted,
    fallbackMessage: "Failed to delete server",
    mapError: (e) => {
      const msg = e instanceof Error ? e.message : "Failed to delete server";
      return msg.includes("409") ||
        msg.toLowerCase().includes("skill") ||
        msg.toLowerCase().includes("in use")
        ? "This server cannot be deleted because skills are still assigned to it. Remove those skills first."
        : msg;
    },
  });

  return (
    <ConfirmModal
      title="Remove Local MCP Server"
      description={
        <>
          Are you sure you want to remove{" "}
          <strong style={{ color: "var(--color-text-primary)" }}>{server.display_name}</strong>?
          This cannot be undone.
        </>
      }
      onCancel={onClose}
      onConfirm={confirm}
      confirmLabel="Remove"
      busyLabel="Removing…"
      busy={deleting}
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
