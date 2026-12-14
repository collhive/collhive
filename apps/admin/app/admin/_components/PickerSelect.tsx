"use client";

import { Loader2 } from "lucide-react";
import { Field } from "./Field";

/**
 * PickerSelect — the shared shell of the admin's reference pickers: a labelled `Field`, a spinner line while the list
 * loads, then one sharp-cornered native `<select>` on the field tokens.
 * `ModelSelect` and `ChainSelect` are thin wrappers that only supply the
 * options; `ModelListEditor` renders either one per row, so they must
 * look and behave identically.
 */
export function PickerSelect({
  id,
  label,
  loading,
  loadingText,
  value,
  onChange,
  children,
  describedBy,
}: {
  id: string;
  label: string;
  loading: boolean;
  /** e.g. "Loading models…". */
  loadingText: string;
  value: string;
  onChange: (value: string) => void;
  /** The `<option>` elements. */
  children: React.ReactNode;
  /** Id(s) of a note about this choice (e.g. a list row's flag). */
  describedBy?: string;
}) {
  return (
    <Field label={label} id={id}>
      {loading ? (
        <div className="flex items-center gap-2 py-2.5">
          <Loader2
            size={13}
            className="animate-spin"
            style={{ color: "var(--color-text-muted)" }}
          />
          <span className="text-sm" style={{ color: "var(--color-text-muted)" }}>
            {loadingText}
          </span>
        </div>
      ) : (
        <select
          id={id}
          data-agent-id={id}
          aria-describedby={describedBy}
          value={value}
          onChange={(e) => onChange(e.target.value)}
          className="rounded-none px-3.5 py-2.5 text-sm text-[var(--color-text-primary)] outline-none w-full"
          style={{
            background: "color-mix(in srgb, var(--color-text-primary) 4%, transparent)",
            border: "1px solid var(--color-border-dark)",
          }}
        >
          {children}
        </select>
      )}
    </Field>
  );
}
