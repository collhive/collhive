import { SAVE_DRAFT_LABEL } from "@collhive/chat-core";
import { BookmarkPlus } from "lucide-react";

/**
 * The composer row's "Save as draft" icon button, next to Send. The caller shows it only in an open conversation with text typed.
 */
interface Props {
  onSave: () => void;
}

export default function SaveDraftButton({ onSave }: Props) {
  return (
    <button
      type="button"
      data-testid="save-draft"
      onClick={onSave}
      aria-label={SAVE_DRAFT_LABEL}
      title={SAVE_DRAFT_LABEL}
      style={{
        width: 36,
        height: 36,
        flexShrink: 0,
        border: "1px solid var(--color-border-dark)",
        background: "transparent",
        color: "var(--color-text-primary)",
        cursor: "pointer",
        display: "flex",
        alignItems: "center",
        justifyContent: "center",
        flexDirection: "column",
      }}
    >
      <BookmarkPlus size={16} strokeWidth={2} aria-hidden="true" />
    </button>
  );
}
