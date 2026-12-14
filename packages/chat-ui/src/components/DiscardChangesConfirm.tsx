import ConfirmModal from "./ConfirmModal";

/**
 * "Discard changes?" — shown when the employee leaves a screen that is open in
 * the chat panel (Teach a skill, the automation composer, an instance's Edit
 * form) with unsaved edits, by any way out: a conversation, New chat, another
 * screen, a settings-menu item. Discard goes where they clicked;
 * Keep editing stays.
 */
interface Props {
  onDiscard: () => void;
  onKeepEditing: () => void;
}

export default function DiscardChangesConfirm({ onDiscard, onKeepEditing }: Props) {
  return (
    <ConfirmModal
      title="Discard changes?"
      description="You have unsaved changes on this screen. If you leave now they are lost."
      onCancel={onKeepEditing}
      onConfirm={onDiscard}
      cancelLabel="Keep editing"
      confirmLabel="Discard"
      variant="danger"
    />
  );
}
