import ConfirmModal from "./ConfirmModal";

interface Props {
  onConfirm: () => void;
  onCancel: () => void;
}

export default function DeleteConversationModal({ onConfirm, onCancel }: Props) {
  return (
    <ConfirmModal
      title="Delete this conversation?"
      description="This can't be undone."
      onCancel={onCancel}
      onConfirm={onConfirm}
      confirmLabel="Delete"
      variant="danger"
    />
  );
}
