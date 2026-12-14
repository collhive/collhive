import ConfirmModal from "./ConfirmModal";

/**
 * Confirm-delete for a personal skill —
 * deletion is irreversible, so this is the one deliberate modal exception
 * to the design's "no modals" posture (mirrors the admin Blocks editor's own
 * `DeleteBlockModal`). Built on the shared `ConfirmModal` primitive —
 * previously a verbatim, non-accessible clone of `DeleteConversationModal`.
 */
interface Props {
  skillName: string;
  onConfirm: () => void;
  onCancel: () => void;
  deleting: boolean;
  /** How many of the caller's own automations run this skill. */
  automationCount?: number;
}

export default function DeleteSkillModal({
  skillName,
  onConfirm,
  onCancel,
  deleting,
  automationCount = 0,
}: Props) {
  return (
    <ConfirmModal
      title={`Delete "${skillName}"?`}
      description={
        automationCount > 0
          ? `Used by ${automationCount} of your automations. This can't be undone. Any conversation or automation using it will lose access; a step that runs it stays, marked broken, until you replace or remove it.`
          : "This can't be undone. Any conversation or automation using it will lose access."
      }
      onCancel={onCancel}
      onConfirm={onConfirm}
      confirmLabel="Delete"
      busyLabel="Deleting…"
      busy={deleting}
      variant="danger"
    />
  );
}
