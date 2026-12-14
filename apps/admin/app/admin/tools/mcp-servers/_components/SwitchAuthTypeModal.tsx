"use client";

import { ConfirmModal } from "@collhive/chat-ui";

interface Props {
  serverName: string;
  toType: string;
  onConfirm: () => void;
  onCancel: () => void;
}

/**
 * Built on the shared `ConfirmModal` primitive — a
 * plain two-button destructive confirm, no busy/error state of its own
 * (the caller flips local auth-type state synchronously on confirm), so
 * this is the built-in-footer mode with no extra body content beyond the
 * description.
 */
export function SwitchAuthTypeModal({ serverName, toType, onConfirm, onCancel }: Props) {
  return (
    <ConfirmModal
      title="Switch authentication type?"
      description={
        <>
          <span style={{ color: "var(--color-text-secondary)" }}>
            <strong style={{ color: "var(--color-text-primary)" }}>{serverName}</strong> is
            currently configured for OAuth. Switching to{" "}
            <strong style={{ color: "var(--color-text-primary)" }}>
              {toType === "none" ? "None" : "Static API Key"}
            </strong>{" "}
            will delete all existing employee OAuth connections to this server.
          </span>
          <br />
          <br />
          Employees will need to re-authenticate if you switch back to OAuth.
        </>
      }
      onCancel={onCancel}
      onConfirm={onConfirm}
      confirmLabel="Continue (deletes connections)"
      variant="danger"
      maxWidth={448}
    />
  );
}
