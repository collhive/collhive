"use client";

import { ConfirmModal } from "@collhive/chat-ui";

/**
 * Leaving the YAML view for the form: the browser cannot read YAML into the form, so the
 * edited YAML is dropped. A plain two-button confirm (no typed input).
 */
export function DiscardYamlEditsModal({
  onConfirm,
  onCancel,
}: {
  onConfirm: () => void;
  onCancel: () => void;
}) {
  return (
    <ConfirmModal
      title="Discard your YAML edits?"
      description="The form cannot read YAML, so it shows the last form state and the YAML you edited (or loaded from a version) is dropped. Stay on the YAML view to keep it."
      onCancel={onCancel}
      onConfirm={onConfirm}
      confirmLabel="Discard and show the form"
      variant="danger"
      maxWidth={448}
    />
  );
}
