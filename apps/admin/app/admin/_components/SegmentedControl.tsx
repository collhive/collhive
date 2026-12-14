"use client";

import { useId, useRef } from "react";

/**
 * SegmentedControl — the design's `.segmented`/`.seg`: a single-select group of
 * segments (e.g. "All / Local / SSO"), 36px tall, sharp corners, the
 * active segment in `--color-accent-text` on a 12% warm-authority wash.
 * New primitive — no pre-existing segmented control in the admin.
 *
 * ARIA: `role="radiogroup"` over `role="radio"` segments (a single-select
 * group, not a set of independent toggles or a tab panel switch) — Left/
 * Right and Up/Down arrows move focus AND selection between segments,
 * matching the native `<input type="radio">` keyboard model, since none
 * of these is a real radio input.
 *
 * **Focus by ref, `useId()`-scoped ids**: the first version moved focus via
 * `document.getElementById(\`seg-${value}\`)\`, with the id minted from
 * the OPTION VALUE alone — two `SegmentedControl`s on one page sharing
 * an option value (`"all"`, `"active"`, `"enabled"` are all plausible on
 * the list pages this is built for) collide: arrow keys in the SECOND
 * control would focus the FIRST control's segment while `onChange`
 * still updates the second, and duplicate DOM ids are an accessibility/
 * HTML-validity violation on their own regardless. Fixed the same way
 * `RowMenu.tsx` already does it: an array of refs (no ids needed for
 * focus at all — `useId()` still names each button's own `id`
 * uniquely, for anything that wants a stable per-instance selector, but
 * nothing here reads it back via `getElementById`).
 */
export function SegmentedControl<T extends string>({
  options,
  value,
  onChange,
  "aria-label": ariaLabel,
  "aria-describedby": ariaDescribedBy,
}: {
  options: readonly { value: T; label: string }[];
  value: T;
  onChange: (value: T) => void;
  "aria-label": string;
  /** Id(s) of a note about the choice (e.g. a list row's flag). */
  "aria-describedby"?: string;
}) {
  const instanceId = useId();
  const itemRefs = useRef<(HTMLButtonElement | null)[]>([]);

  function moveTo(delta: 1 | -1, fromIndex: number) {
    const nextIndex = (fromIndex + delta + options.length) % options.length;
    onChange(options[nextIndex].value);
    itemRefs.current[nextIndex]?.focus();
  }

  return (
    <div
      role="radiogroup"
      aria-label={ariaLabel}
      aria-describedby={ariaDescribedBy}
      className="inline-flex h-9 overflow-hidden rounded-none"
      style={{
        border: "1px solid var(--color-border-dark)",
        background: "color-mix(in srgb, var(--color-text-primary) 2%, transparent)",
      }}
    >
      {options.map((opt, i) => {
        const active = opt.value === value;
        return (
          // biome-ignore lint/a11y/useSemanticElements: a real <input type="radio"> can't carry this control's own box/label layout and Tailwind styling the way the WAI-ARIA APG's "custom radio group" pattern (a button with role="radio"/aria-checked/roving tabindex, exactly what's implemented here) is designed for.
          <button
            key={opt.value}
            id={`${instanceId}-seg-${opt.value}`}
            ref={(el) => {
              itemRefs.current[i] = el;
            }}
            type="button"
            role="radio"
            aria-checked={active}
            tabIndex={active ? 0 : -1}
            onClick={() => onChange(opt.value)}
            onKeyDown={(e) => {
              if (e.key === "ArrowRight" || e.key === "ArrowDown") {
                e.preventDefault();
                moveTo(1, i);
              } else if (e.key === "ArrowLeft" || e.key === "ArrowUp") {
                e.preventDefault();
                moveTo(-1, i);
              }
            }}
            className="flex items-center px-3 text-xs font-medium"
            style={{
              borderRight: i < options.length - 1 ? "1px solid var(--color-border-dark)" : "none",
              color: active ? "var(--color-accent-text)" : "var(--color-text-secondary)",
              background: active
                ? "color-mix(in srgb, var(--color-warm-authority) 12%, transparent)"
                : "transparent",
            }}
          >
            {opt.label}
          </button>
        );
      })}
    </div>
  );
}
