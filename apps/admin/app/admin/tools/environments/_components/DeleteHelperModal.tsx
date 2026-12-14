"use client";

import { ConfirmModal } from "@collhive/chat-ui";
import type { EnvironmentHelperSummary } from "@collhive/types";
import { useConfirmAction } from "@/app/admin/_lib/useConfirmAction";
import { apiErrorText } from "@/lib/apiErrorText";
import { useClient } from "@/lib/client";

/**
 * Delete one user's saved helper — a plain yes/no `ConfirmModal`,
 * no typed input. It names the helper, its owner and persona. A running
 * session keeps its copy until the owner's next call; later sessions no
 * longer have it. A helper already gone (404) counts as deleted.
 */
export function DeleteHelperModal({
  environmentId,
  helper,
  onClose,
  onDeleted,
}: {
  environmentId: string;
  helper: Pick<EnvironmentHelperSummary, "id" | "name" | "user" | "persona">;
  onClose: () => void;
  onDeleted: () => void;
}) {
  const client = useClient();
  const { busy, error, confirm } = useConfirmAction(
    async () => {
      try {
        await client.admin.deleteEnvironmentHelper(environmentId, helper.id);
      } catch (e) {
        if ((e as { status?: unknown } | null)?.status === 404) return;
        throw e;
      }
    },
    {
      onSuccess: onDeleted,
      fallbackMessage: "Failed to delete the helper",
      mapError: (e) => apiErrorText(e, "Failed to delete the helper"),
    }
  );

  return (
    <ConfirmModal
      title="Delete helper"
      description={
        <>
          <span className="block">
            Delete{" "}
            <strong className="font-mono" style={{ color: "var(--color-text-primary)" }}>
              {helper.name}
            </strong>
            ? The model will no longer find it in new sessions; a running session keeps its copy
            until its next call.
          </span>
          <span className="mt-1 block text-xs" style={{ color: "var(--color-text-muted)" }}>
            {helper.user.display_name} · {helper.persona.name}
          </span>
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
        <p
          className="text-xs"
          role="alert"
          data-testid="delete-helper-error"
          style={{ color: "var(--color-error)" }}
        >
          {error}
        </p>
      )}
    </ConfirmModal>
  );
}
