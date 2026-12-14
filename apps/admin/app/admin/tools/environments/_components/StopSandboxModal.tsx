"use client";

import { ConfirmModal } from "@collhive/chat-ui";
import type { EnvironmentSessionSummary } from "@collhive/types";
import { useConfirmAction } from "@/app/admin/_lib/useConfirmAction";
import { apiErrorText } from "@/lib/apiErrorText";
import { useClient } from "@/lib/client";
import {
  SESSION_NOT_FOUND_DETAIL,
  STOP_SANDBOX_DESCRIPTION,
  STOP_UNAVAILABLE_MESSAGE,
  startedTime,
} from "@/lib/runningSandboxes";

/**
 * Stop a running sandbox — a plain yes/no `ConfirmModal`,
 * no typed input. It names the environment, the user and the start time. The
 * server ends the session and deletes the sandbox; a session that already
 * ended or vanished (the server's "session not found" 404) counts as stopped,
 * so the list simply refreshes. A 404 without that detail is a missing route
 * and is shown as an error.
 */
export function StopSandboxModal({
  session,
  onClose,
  onStopped,
}: {
  session: Pick<EnvironmentSessionSummary, "id" | "environment" | "user" | "started_at">;
  onClose: () => void;
  onStopped: () => void;
}) {
  const client = useClient();
  const { busy, error, confirm } = useConfirmAction(
    async () => {
      try {
        await client.admin.stopEnvironmentSession(session.id);
      } catch (e) {
        const err = e as { status?: unknown; detail?: unknown } | null;
        if (err && err.status === 404) {
          // The server's own "session not found": it ended or was removed
          // meanwhile, which is what Stop wanted. Any other 404 is a missing
          // route (an older backend): say so instead of claiming success.
          if (err.detail === SESSION_NOT_FOUND_DETAIL) return;
          throw new Error(STOP_UNAVAILABLE_MESSAGE);
        }
        throw e;
      }
    },
    {
      onSuccess: onStopped,
      fallbackMessage: "Failed to stop the sandbox",
      mapError: (e) => apiErrorText(e, "Failed to stop the sandbox"),
    }
  );

  return (
    <ConfirmModal
      title="Stop sandbox"
      description={
        <>
          <span className="block">{STOP_SANDBOX_DESCRIPTION}</span>
          <span className="mt-1 block text-xs" style={{ color: "var(--color-text-muted)" }}>
            {session.environment.display_name} · {session.user.display_name} · started{" "}
            {startedTime(session.started_at)}
          </span>
        </>
      }
      onCancel={onClose}
      onConfirm={confirm}
      confirmLabel="Stop"
      busyLabel="Stopping…"
      busy={busy}
      variant="danger"
      maxWidth={420}
      showCloseButton
    >
      {error && (
        <p
          className="text-xs"
          role="alert"
          data-testid="stop-sandbox-error"
          style={{ color: "var(--color-error)" }}
        >
          {error}
        </p>
      )}
    </ConfirmModal>
  );
}
