"use client";

import { Check } from "lucide-react";

/** Decorative checkbox glyph shared by the Attach skills/automations panel
 * rows — the actual click/toggle semantics live on the row itself (a real
 * `<button>` when selectable), so this renders `aria-hidden`. */
export function SelectCheckbox({ checked }: { checked: boolean }) {
  return (
    <span
      aria-hidden="true"
      className="flex h-4 w-4 shrink-0 items-center justify-center rounded-none"
      style={{
        background: checked ? "var(--color-warm-authority)" : "transparent",
        border: checked ? "none" : "1px solid var(--color-border-dark)",
      }}
    >
      {checked && <Check size={10} strokeWidth={3.4} color="var(--color-on-accent)" />}
    </span>
  );
}
