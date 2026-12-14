"use client";

import { ConfirmModal } from "@collhive/chat-ui";
import type { BackendSchemasSkillsSkillResponse } from "@collhive/types";
import { useConfirmAction } from "@/app/admin/_lib/useConfirmAction";
import { useClient } from "@/lib/client";

/**
 * A yes/no confirm for deleting a skill — closes a real gap: the skill-edit panel's Delete button used to call `deleteSkill`
 * directly, with no confirmation at all. Built on the shared
 * `useConfirmAction` state machine (jscpd close-out) —
 * see that hook's own header comment.
 */
export function DeleteSkillModal({
  skill,
  onClose,
  onDeleted,
}: {
  skill: BackendSchemasSkillsSkillResponse;
  onClose: () => void;
  onDeleted: () => void;
}) {
  const client = useClient();
  const {
    busy: deleting,
    error,
    confirm,
  } = useConfirmAction(() => client.admin.deleteSkill(skill.id), {
    onSuccess: onDeleted,
    fallbackMessage: "Failed to delete skill",
  });

  return (
    <ConfirmModal
      title="Delete skill"
      description={
        <>
          Are you sure you want to delete{" "}
          <strong style={{ color: "var(--color-text-primary)" }}>{skill.display_name}</strong>? This
          cannot be undone.
        </>
      }
      onCancel={onClose}
      onConfirm={confirm}
      confirmLabel="Delete"
      busyLabel="Deleting…"
      busy={deleting}
      variant="danger"
      maxWidth={400}
      showCloseButton
      error={error}
    />
  );
}
