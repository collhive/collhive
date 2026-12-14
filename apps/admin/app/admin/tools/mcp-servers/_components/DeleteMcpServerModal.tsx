"use client";

import { ConfirmModal } from "@collhive/chat-ui";
import type { McpServerResponse } from "@collhive/types";
import { useConfirmAction } from "@/app/admin/_lib/useConfirmAction";
import { useClient } from "@/lib/client";

/**
 * A ConfirmModal for native/unknown-kind MCP server delete — local delete is already
 * confirmed (`RemoveLocalServerModal`) and wrapper has no delete action
 * here, but native/unknown-kind delete had NO confirmation at all before
 * this: `McpServersPageInner`'s old `deleteServer` called
 * `client.admin.deleteMcpServer` directly on a bare click. "Confirmations
 * stay modal" — nothing typed, so a `ConfirmModal` is right. Built on the
 * shared `useConfirmAction` state machine (jscpd close-out).
 */
export function DeleteMcpServerModal({
  server,
  onClose,
  onDeleted,
}: {
  server: McpServerResponse;
  onClose: () => void;
  onDeleted: () => void;
}) {
  const client = useClient();
  const {
    busy: deleting,
    error,
    confirm,
  } = useConfirmAction(() => client.admin.deleteMcpServer(server.id), {
    onSuccess: onDeleted,
    fallbackMessage: "Failed to delete server",
    mapError: (e) => {
      const msg = e instanceof Error ? e.message : "Failed to delete server";
      return msg.toLowerCase().includes("skill")
        ? "This server cannot be deleted because skills still use it. Reassign or delete those skills first."
        : msg;
    },
  });

  return (
    <ConfirmModal
      title="Delete MCP Server"
      description={
        <>
          Are you sure you want to delete{" "}
          <strong style={{ color: "var(--color-text-primary)" }}>{server.display_name}</strong>?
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
        <p className="text-xs" style={{ color: "var(--color-error)" }}>
          {error}
        </p>
      )}
    </ConfirmModal>
  );
}
