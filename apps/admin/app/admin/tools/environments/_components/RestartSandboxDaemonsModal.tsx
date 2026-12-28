"use client";

import { ConfirmModal } from "@collhive/chat-ui";
import type { EnvironmentSessionDaemonsRestarted } from "@collhive/types";
import { useConfirmAction } from "@/app/admin/_lib/useConfirmAction";
import { apiErrorText } from "@/lib/apiErrorText";
import { useClient } from "@/lib/client";
import { RESTART_SANDBOX_DAEMONS_DESCRIPTION } from "@/lib/runningSandboxes";

/**
 * Restart a running sandbox's background processes - a plain yes/no `ConfirmModal`, no typed
 * input. The sandbox, its files and the commands running stay; the server's own sentence is shown
 * when it refuses (the sandbox ended, or has no background processes).
 */
export function RestartSandboxDaemonsModal({
  sessionId,
  caption,
  onClose,
  onRestarted,
}: {
  sessionId: string;
  /** What names the sandbox under the question (environment, user, start time). */
  caption: string;
  onClose: () => void;
  onRestarted: (result: EnvironmentSessionDaemonsRestarted) => void;
}) {
  const client = useClient();
  const { busy, error, confirm } = useConfirmAction(
    () => client.admin.restartEnvironmentSessionDaemons(sessionId),
    {
      onSuccess: onRestarted,
      fallbackMessage: "Failed to restart the background processes",
      mapError: (e) => apiErrorText(e, "Failed to restart the background processes"),
    }
  );

  return (
    <ConfirmModal
      title="Restart background processes"
      description={
        <>
          <span className="block">{RESTART_SANDBOX_DAEMONS_DESCRIPTION}</span>
          <span className="mt-1 block text-xs" style={{ color: "var(--color-text-muted)" }}>
            {caption}
          </span>
        </>
      }
      onCancel={onClose}
      onConfirm={confirm}
      confirmLabel="Restart"
      busyLabel="Restarting…"
      busy={busy}
      variant="danger"
      maxWidth={420}
      showCloseButton
    >
      {error && (
        <p
          className="text-xs"
          role="alert"
          data-testid="restart-sandbox-daemons-error"
          style={{ color: "var(--color-error)" }}
        >
          {error}
        </p>
      )}
    </ConfirmModal>
  );
}
