"use client";

import { ApiError } from "@collhive/api-client";
import { ConfirmModal } from "@collhive/chat-ui";
import type { SetupLinkResult, UserAdminResponse } from "@collhive/types";
import { useState } from "react";
import { useClient } from "@/lib/client";

/**
 * Reset-credential confirm. A plain confirmation — default
 * `dismissOnBackdrop` (true) is fine, there's nothing typed to lose.
 */
export function ResetCredentialModal({
  user,
  onClose,
  onReset,
}: {
  user: UserAdminResponse;
  onClose: () => void;
  onReset: (result: SetupLinkResult) => void;
}) {
  const client = useClient();
  const [resetting, setResetting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function confirm() {
    setResetting(true);
    setError(null);
    try {
      const result = await client.admin.resetUserCredential(user.id);
      onReset(result);
    } catch (e) {
      if (e instanceof ApiError) {
        setError(e.message || "Failed to reset credential");
      } else {
        setError(e instanceof Error ? e.message : "Failed to reset credential");
      }
    } finally {
      setResetting(false);
    }
  }

  return (
    <ConfirmModal
      title="Reset credential"
      description={
        <>
          Clears <strong style={{ color: "var(--color-text-primary)" }}>{user.email}</strong>'s
          current password and immediately signs them out of every session. A new one-time setup
          link will be shown once — you'll need to hand it to them.
        </>
      }
      onCancel={onClose}
      onConfirm={confirm}
      confirmLabel="Reset"
      busyLabel="Resetting…"
      busy={resetting}
      variant="primary"
      maxWidth={400}
      showCloseButton
      error={error}
    />
  );
}
