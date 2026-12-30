"use client";

import { useState } from "react";
import { Field } from "@/app/admin/_components/Field";
import { fieldControlStyle } from "@/app/admin/_components/fieldControlStyle";

/**
 * The service's code: a plain monospace `<textarea>` (no code-editor
 * library), no wrapping (long lines scroll sideways), no spell check. Tab
 * keeps the browser's default behaviour, so keyboard users are never
 * trapped in it. `textareaRef` lets the page select a line an error names.
 */
export function ServiceCodeEditor({
  id,
  label,
  value,
  onChange,
  textareaRef,
  error,
  helper,
  rows = 28,
}: {
  id: string;
  label: string;
  value: string;
  onChange: (value: string) => void;
  textareaRef?: React.Ref<HTMLTextAreaElement>;
  error?: string;
  helper?: string;
  rows?: number;
}) {
  const [focused, setFocused] = useState(false);
  const errorId = error ? `${id}-error` : undefined;
  const helperId = helper && !error ? `${id}-help` : undefined;
  return (
    <Field
      label={label}
      id={id}
      error={error}
      helper={helper}
      errorId={errorId}
      helperId={helperId}
    >
      <textarea
        id={id}
        data-agent-id={id}
        ref={textareaRef}
        rows={rows}
        wrap="off"
        spellCheck={false}
        autoCapitalize="off"
        autoCorrect="off"
        value={value}
        aria-invalid={error ? true : undefined}
        aria-describedby={errorId ?? helperId}
        onChange={(e) => onChange(e.target.value)}
        onFocus={() => setFocused(true)}
        onBlur={() => setFocused(false)}
        className="w-full max-w-full font-mono"
        style={{
          ...fieldControlStyle({ focused, error: Boolean(error), multiline: true }),
          fontFamily: "ui-monospace, SFMono-Regular, Menlo, Consolas, monospace",
          fontSize: 12,
          lineHeight: 1.55,
          whiteSpace: "pre",
          overflowX: "auto",
          resize: "vertical",
          tabSize: 4,
        }}
      />
    </Field>
  );
}
