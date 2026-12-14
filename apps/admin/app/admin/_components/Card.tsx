"use client";

import { useState } from "react";

/**
 * Card — the design's `.card`/`.chead`: a bordered panel with an optional header row (an
 * uppercase title plus a right-aligned action/link) and a hover state
 * (border + shadow, tracked via `useState` — see `Btn.tsx`'s own header
 * comment for why this file uses that instead of a CSS `:hover` class).
 * New primitive — pages keep their own hand-rolled card markup until
 * they are migrated onto this one.
 */
export function Card({
  header,
  hoverable = false,
  children,
}: {
  header?: { title: React.ReactNode; action?: React.ReactNode };
  hoverable?: boolean;
  children?: React.ReactNode;
}) {
  const [hovered, setHovered] = useState(false);
  return (
    // biome-ignore lint/a11y/noStaticElementInteractions: a pointer-only hover affordance (border/shadow), not a keyboard interaction — the card itself carries no click handler.
    <div
      onMouseEnter={() => hoverable && setHovered(true)}
      onMouseLeave={() => hoverable && setHovered(false)}
      className="rounded-none p-4"
      style={{
        background: "color-mix(in srgb, var(--color-text-primary) 3%, transparent)",
        border: `1px solid ${
          hovered
            ? "color-mix(in srgb, var(--color-text-primary) 14%, transparent)"
            : "var(--color-border-dark)"
        }`,
        boxShadow: hovered ? "0 2px 10px rgba(0, 0, 0, 0.25)" : "none",
        transition: "border-color 0.15s, box-shadow 0.15s",
      }}
    >
      {header && (
        <div className="mb-3 flex items-center gap-2">
          <span
            className="text-xs font-semibold uppercase"
            style={{ letterSpacing: "0.04em", color: "var(--color-text-secondary)" }}
          >
            {header.title}
          </span>
          {header.action && (
            <span className="ml-auto text-[11px]" style={{ color: "var(--color-accent-text)" }}>
              {header.action}
            </span>
          )}
        </div>
      )}
      {children}
    </div>
  );
}
