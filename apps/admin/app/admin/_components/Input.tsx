"use client";

import { useState } from "react";
import { Field } from "./Field";
import { fieldControlStyle } from "./fieldControlStyle";

/**
 * Input — extended to the design's `.field input`: sharp corners, the focus ring (border → `--color-accent-text`,
 * a 2px accent-tinted shadow) and the error state (border/shadow →
 * `--color-error`), plus the design's `.field .helper`/`.field .errortext`
 * lines — all via the shared `Field`/`fieldControlStyle` this file now
 * composes instead of duplicating its own label markup.
 *
 * **Backward compatible**: `label`/`id` stay required, every native
 * `<input>` prop still spreads straight through, and an earlier call site
 * that passes neither `error` nor `helper` renders identically in every
 * way the design doesn't touch (the DOM gained a `Field` wrapper instead
 * of a hand-rolled one, but the visible label-above-input shape and its
 * `htmlFor`/`id` pairing are unchanged).
 */
export function Input({
  label,
  id,
  error,
  helper,
  labelAccessory,
  onFocus,
  onBlur,
  ...props
}: {
  label: string;
  id: string;
  /** Error message — renders in `--color-error` and switches the input to its error border/shadow. */
  error?: string;
  /** Helper copy below the input — hidden when `error` is set. */
  helper?: string;
  /** Beside the label (see `Field`). */
  labelAccessory?: React.ReactNode;
} & React.InputHTMLAttributes<HTMLInputElement>) {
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
      labelAccessory={labelAccessory}
    >
      <input
        id={id}
        data-agent-id={id}
        aria-invalid={error ? true : undefined}
        aria-describedby={errorId ?? helperId}
        style={fieldControlStyle({ focused, error: Boolean(error) })}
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
