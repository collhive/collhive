"use client";

import { Paperclip } from "lucide-react";

/** The Assistant composer's attach control: a paperclip over a hidden file input. */
export function AttachButton({
  onFiles,
  disabled,
}: {
  onFiles: (files: File[]) => void;
  disabled?: boolean;
}) {
  return (
    <label
      title="Attach files"
      className="flex h-7 w-7 shrink-0 cursor-pointer items-center justify-center rounded-none focus-within:outline focus-within:outline-1"
      style={{ color: "var(--color-text-muted)", opacity: disabled ? 0.4 : 1 }}
    >
      <Paperclip size={14} aria-hidden="true" />
      <input
        type="file"
        multiple
        disabled={disabled}
        aria-label="Attach files"
        className="sr-only"
        onChange={(e) => {
          const picked = Array.from(e.target.files ?? []);
          // So the same file can be attached again after it was taken back.
          e.target.value = "";
          if (picked.length > 0) onFiles(picked);
        }}
      />
    </label>
  );
}
