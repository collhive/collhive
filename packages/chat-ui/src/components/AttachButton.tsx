import { FilePlus } from "lucide-react";
import type React from "react";
import { useRef } from "react";

// Accepted MIME types for the file picker — mirrors ATTACHMENT_ALLOWED_MIME_TYPES in
// imageAttachmentLimits.ts (images + documents).
const ACCEPT = [
  "image/png",
  "image/jpeg",
  "image/webp",
  "image/gif",
  "application/pdf",
  "text/plain",
  "text/csv",
  "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
  "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
  "text/html",
  "text/markdown",
  "application/msword",
  "application/vnd.ms-excel",
].join(",");

interface Props {
  onFiles: (files: FileList) => void;
  disabled?: boolean;
  /**
   * Any file type may be picked (a persona in play has an execution
   * environment); otherwise the model-readable list above.
   */
  acceptAny?: boolean;
}

export default function AttachButton({ onFiles, disabled = false, acceptAny = false }: Props) {
  const fileInputRef = useRef<HTMLInputElement>(null);

  function handleClick() {
    fileInputRef.current?.click();
  }

  function handleChange(e: React.ChangeEvent<HTMLInputElement>) {
    const files = e.target.files;
    if (files && files.length > 0) {
      onFiles(files);
    }
    // Reset the input so the same file can be re-selected
    e.target.value = "";
  }

  return (
    <>
      <input
        ref={fileInputRef}
        type="file"
        accept={acceptAny ? undefined : ACCEPT}
        multiple
        style={{ display: "none" }}
        onChange={handleChange}
        aria-hidden="true"
        tabIndex={-1}
      />
      <button
        type="button"
        onClick={handleClick}
        disabled={disabled}
        aria-label="Attach file"
        title="Attach file"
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
          fontSize: 16,
          transition: "color 0.15s, border-color 0.15s",
          opacity: disabled ? 0.5 : 1,
        }}
      >
        <FilePlus size={16} strokeWidth={1.8} aria-hidden="true" />
      </button>
    </>
  );
}
