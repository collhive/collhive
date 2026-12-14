"use client";

import { useState } from "react";
import { Field } from "./Field";
import { fieldControlStyle } from "./fieldControlStyle";

/**
 * Select — the design's `.field select`: identical base/
 * focus/error triad to `Input`/`Textarea` via `fieldControlStyle`. New
 * primitive — the three pre-existing raw `<select>` usages inside `Field`
 * (`PlatformTab.tsx`/`ChatDataTab.tsx`/`IdentitySsoTab.tsx`) render their
 * own `<option>`s directly and are left as-is (page migration is separate
 * from this component); this component is for new call sites, taking its
 * options as plain `<option>` children exactly like a native select.
 */
export function Select({
  label,
  id,
  error,
  helper,
  children,
  onFocus,
  onBlur,
  "aria-describedby": describedBy,
  ...props
}: {
  label: string;
  id: string;
  error?: string;
  helper?: string;
  children: React.ReactNode;
} & React.SelectHTMLAttributes<HTMLSelectElement>) {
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
      <select
        id={id}
        data-agent-id={id}
        aria-invalid={error ? true : undefined}
        aria-describedby={[errorId ?? helperId, describedBy].filter(Boolean).join(" ") || undefined}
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
      >
        {children}
      </select>
    </Field>
  );
}
