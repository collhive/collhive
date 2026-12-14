"use client";

import { Search } from "lucide-react";
import { useState } from "react";

/**
 * FilterRow — the design's `.filterrow`/`.searchfield`: a horizontal, wrapping row
 * of filter controls with an optional leading search box and a
 * right-pinned result count. `children` carries any other filter
 * controls (a `SegmentedControl`, a `Select`) — this component only
 * owns the row layout and the search box, since the design's own
 * `.selectfield` is just a compact select and this file would otherwise
 * need a second exported component to render one (`lint:components`
 * forbids that; callers needing one use `Select` or a bare `<select>`
 * styled to taste).
 *
 * **Visible focus ring**: the search `<input>` set `outline-none` with nothing in its
 * place — measured `outline-style: none`, `box-shadow: none`,
 * `border-color` unchanged on focus, in EITHER theme (WCAG 2.4.7). The
 * ring now lives on the WRAPPER (the element that actually owns a
 * border/background), tracked via `useState` since — same reasoning as
 * `Btn.tsx`/`Card.tsx` — every colour here is an inline-style token
 * reference, not a class with a `:focus-within` hook. Same treatment as
 * `fieldControlStyle`'s own focus ring (`--color-accent-text` border,
 * a 2px accent-tinted shadow), applied by hand here since this wrapper
 * isn't one of `fieldControlStyle`'s own consumers.
 */
export function FilterRow({
  search,
  children,
  count,
}: {
  search?: {
    value: string;
    onChange: (value: string) => void;
    placeholder?: string;
    "aria-label": string;
    maxLength?: number;
  };
  children?: React.ReactNode;
  count?: React.ReactNode;
}) {
  const [focused, setFocused] = useState(false);
  return (
    <div className="mb-4 flex flex-wrap items-center gap-3">
      {search && (
        <div
          className="flex h-9 min-w-[200px] max-w-[320px] flex-1 items-center gap-2 rounded-none px-3"
          style={{
            background: "color-mix(in srgb, var(--color-text-primary) 3%, transparent)",
            border: focused
              ? "1px solid var(--color-accent-text)"
              : "1px solid var(--color-border-dark)",
            boxShadow: focused
              ? "0 0 0 2px color-mix(in srgb, var(--color-warm-authority) 15%, transparent)"
              : "none",
          }}
        >
          <Search size={14} style={{ color: "var(--color-text-muted)" }} className="shrink-0" />
          <input
            type="text"
            aria-label={search["aria-label"]}
            placeholder={search.placeholder}
            maxLength={search.maxLength}
            value={search.value}
            onChange={(e) => search.onChange(e.target.value)}
            onFocus={() => setFocused(true)}
            onBlur={() => setFocused(false)}
            className="w-full bg-transparent text-[13px] outline-none"
            style={{ color: "var(--color-text-primary)" }}
          />
        </div>
      )}
      {children}
      {count && (
        <span
          className="ml-auto whitespace-nowrap text-xs"
          style={{ color: "var(--color-text-muted)" }}
        >
          {count}
        </span>
      )}
    </div>
  );
}
