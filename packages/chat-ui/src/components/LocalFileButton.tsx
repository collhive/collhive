import { FolderOpen } from "lucide-react";

interface Props {
  /** Invoked on click. Should open the native file picker and insert the path. */
  onPickFile: () => void;
  disabled?: boolean;
}

/**
 * Electron-only button that triggers a native file-open dialog so the user can
 * insert a file's absolute path into the message composer as plain text.
 *
 * Rendered only when the platform adapter exposes `pickLocalFile` (Electron).
 * Does NOT upload anything — path insertion happens in the parent's onPickFile
 * handler. Distinct from AttachButton, which uploads files for AI vision.
 */
export default function LocalFileButton({ onPickFile, disabled = false }: Props) {
  return (
    <button
      type="button"
      onClick={onPickFile}
      disabled={disabled}
      aria-label="Insert local file path"
      title="Reference a local file (for tools)"
      style={{
        width: 36,
        height: 36,
        flexShrink: 0,
        border: "1px solid var(--color-border-dark)",
        background: "transparent",
        color: disabled
          ? "color-mix(in srgb, var(--color-text-primary) 20%, transparent)"
          : "var(--color-text-secondary)",
        cursor: disabled ? "default" : "pointer",
        display: "flex",
        alignItems: "center",
        justifyContent: "center",
        transition: "color 0.15s, border-color 0.15s",
        opacity: disabled ? 0.5 : 1,
      }}
    >
      <FolderOpen size={16} />
    </button>
  );
}
