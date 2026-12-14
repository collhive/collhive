"use client";

import { useState } from "react";
import { Field } from "./Field";
import { fieldControlStyle } from "./fieldControlStyle";

/**
 * Textarea — the design's `.field textarea`: same base/
 * focus/error triad as `Input`, but `height: auto`, `12px 12px` padding,
 * `resize: none` and `line-height: 1.5` (the design's own three
 * exceptions for a multi-line control) via `fieldControlStyle`'s
 * `multiline` flag. New primitive — no pre-existing `Textarea` to stay
 * backward compatible with (`grep` before writing confirmed no admin
 * page had one; every textarea today is a bare native element).
 */
export function Textarea({
  label,
  id,
  error,
  helper,
  onFocus,
  onBlur,
  ...props
}: {
  label: string;
  id: string;
  error?: string;
  helper?: string;
} & React.TextareaHTMLAttributes<HTMLTextAreaElement>) {
  const [focused, setFocused] = useState(false);
  const errorId = error ? `${id}-error` : undefined;
  return (
    <Field label={label} id={id} error={error} helper={helper} errorId={errorId}>
      <textarea
        id={id}
        data-agent-id={id}
        aria-invalid={error ? true : undefined}
        aria-describedby={errorId}
        style={fieldControlStyle({ focused, error: Boolean(error), multiline: true })}
        onFocus={(e) => {
          setFocused(true);
          onFocus?.(e);
        }}
        onBlur={(e) => {
          setFocused(false);
          onBlur?.(e);
        }}
        {...props}
      />
    </Field>
  );
}
