"use client";

import { ConfirmModal } from "@collhive/chat-ui";
import type { ServiceSessionSummary } from "@collhive/types";
import { useConfirmAction } from "@/app/admin/_lib/useConfirmAction";
import { apiErrorText } from "@/lib/apiErrorText";
import { useClient } from "@/lib/client";

export const END_SESSION_DESCRIPTION =
  "End this employee's process? A call running in it finishes first; their next call starts a new one.";

/** The employee a kept process serves, as the list names them. */
export function sessionEmployee(s: Pick<ServiceSessionSummary, "user">): string {
  return s.user
    ? `${s.user.display_name} (${s.user.email})`
    : "an employee who is no longer listed";
}

/**
 * End one kept-open process of a service - a plain yes/no `ConfirmModal`, no typed input. A
 * process that already ended counts as ended (the server answers `ended: false`, or 404 once
 * the service is gone), so the list just refreshes.
 */
export function EndServiceSessionModal({
  serviceId,
  session,
  onClose,
  onEnded,
}: {
  serviceId: string;
  session: ServiceSessionSummary;
  onClose: () => void;
  onEnded: () => void;
}) {
  const client = useClient();
  const { busy, error, confirm } = useConfirmAction(
    async () => {
      try {
        await client.admin.endServiceSession(serviceId, session.id);
      } catch (e) {
        if ((e as { status?: unknown } | null)?.status === 404) return;
        throw e;
      }
    },
    {
      onSuccess: onEnded,
      fallbackMessage: "Failed to end the process",
      mapError: (e) => apiErrorText(e, "Failed to end the process"),
    }
  );

  return (
    <ConfirmModal
      title="End process"
      description={
        <>
          <span className="block">{END_SESSION_DESCRIPTION}</span>
          <span className="mt-1 block text-xs" style={{ color: "var(--color-text-muted)" }}>
            {sessionEmployee(session)}
          </span>
        </>
      }
      onCancel={onClose}
      onConfirm={confirm}
      confirmLabel="End"
      busyLabel="Ending…"
      busy={busy}
      variant="danger"
      maxWidth={420}
      showCloseButton
    >
      {error && (
        <p
          className="text-xs"
          role="alert"
          data-testid="end-session-error"
          style={{ color: "var(--color-error)" }}
        >
          {error}
        </p>
      )}
    </ConfirmModal>
  );
}
