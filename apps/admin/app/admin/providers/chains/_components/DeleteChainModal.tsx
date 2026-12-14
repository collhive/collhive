"use client";

import { ConfirmModal } from "@collhive/chat-ui";
import type { ModelChainResponse, ModelChainUsage } from "@collhive/types";
import { useState } from "react";
import { apiErrorText } from "@/lib/apiErrorText";
import { useClient } from "@/lib/client";
import { deleteRefusalUsages } from "./chainErrors";

/**
 * The yes/no delete confirm for one chain — nothing
 * typed, so a `ConfirmModal` is right. A refusal because the chain is in
 * use is NOT shown here: `onRefused` hands the usages to the page, which
 * closes this dialog and lists them inline on the chain's own card.
 * Any other failure stays in the dialog.
 */
export function DeleteChainModal({
  chain,
  onClose,
  onDeleted,
  onRefused,
}: {
  chain: ModelChainResponse;
  onClose: () => void;
  onDeleted: () => void;
  onRefused: (usages: ModelChainUsage[]) => void;
}) {
  const client = useClient();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function confirm() {
    setBusy(true);
    setError(null);
    try {
      await client.admin.deleteModelChain(chain.id);
      onDeleted();
    } catch (e) {
      const usages = deleteRefusalUsages(e);
      if (usages) {
        onRefused(usages);
        return;
      }
      setError(apiErrorText(e, "Failed to delete chain"));
    } finally {
      setBusy(false);
    }
  }

  return (
    <ConfirmModal
      title="Delete chain"
      description={
        <>
          Delete the chain{" "}
          <strong style={{ color: "var(--color-text-primary)" }}>{chain.name}</strong>? Its models
          are not affected. This cannot be undone.
        </>
      }
      onCancel={onClose}
      onConfirm={confirm}
      confirmLabel="Delete"
      busyLabel="Deleting…"
      busy={busy}
      variant="danger"
      maxWidth={420}
      showCloseButton
    >
      {error && (
        <p className="mt-3 text-xs" role="alert" style={{ color: "var(--color-error)" }}>
          {error}
        </p>
      )}
    </ConfirmModal>
  );
}
