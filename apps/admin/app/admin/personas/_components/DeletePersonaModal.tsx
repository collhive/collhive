"use client";

import { ApiError } from "@collhive/api-client";
import { ConfirmModal } from "@collhive/chat-ui";
import type { PersonaListItem } from "@collhive/types";

import { useConfirmAction } from "@/app/admin/_lib/useConfirmAction";
import { useClient } from "@/lib/client";

export function DeletePersonaModal({
  persona,
  onClose,
  onDeleted,
}: {
  persona: PersonaListItem;
  onClose: () => void;
  onDeleted: () => void;
}) {
  const client = useClient();
  const {
    busy: deleting,
    error,
    confirm,
  } = useConfirmAction(() => client.admin.deletePersona(persona.id), {
    onSuccess: onDeleted,
    fallbackMessage: "Failed to delete persona",
    mapError: (e) =>
      e instanceof ApiError && e.status === 409
        ? e.message ||
          "This persona's backing group still owns skills directly and cannot be deleted."
        : e instanceof Error
          ? e.message
          : "Failed to delete persona",
  });

  return (
    <ConfirmModal
      title="Delete Persona"
      description={
        <>
          Are you sure you want to delete{" "}
          <strong style={{ color: "var(--color-text-primary)" }}>{persona.name}</strong>? This
          cannot be undone. Attached skills stay in the shared library.
          {(persona.employee_automation_count ?? 0) > 0 && (
            // A count only — never names or owners.
            <span data-testid="delete-persona-employee-automations">
              {" "}
              This also deletes {persona.employee_automation_count} employee{" "}
              {persona.employee_automation_count === 1 ? "automation" : "automations"}.
            </span>
          )}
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
        <p
          className="text-xs"
          data-testid="delete-persona-error"
          style={{ color: "var(--color-error)" }}
        >
          {error}
        </p>
      )}
    </ConfirmModal>
  );
}
