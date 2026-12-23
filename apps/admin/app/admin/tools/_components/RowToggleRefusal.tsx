"use client";

import Link from "next/link";
import type { ToggleRefusal } from "./useRowEnabledToggle";

/**
 * Under a tools-list row: why Enable (or Disable) from the row menu was
 * refused. The sentence is the server's own, the same one the record's edit
 * page shows; *link*, when the refusal maps to a place that fixes it (a tab,
 * or the edit page), takes the admin there.
 */
export function RowToggleRefusal({
  id,
  refusal,
  link,
  onDismiss,
}: {
  id: string;
  refusal: ToggleRefusal;
  link: { href: string; label: string } | null;
  onDismiss: () => void;
}) {
  return (
    <div
      role="alert"
      data-agent-id={`row-toggle-refusal-${id}`}
      className="flex flex-wrap items-center gap-x-3 gap-y-1 px-4 py-2 text-xs"
      style={{ color: "var(--color-error)" }}
    >
      <span>{refusal.message}</span>
      {link && (
        <Link
          href={link.href}
          data-agent-id={`row-toggle-refusal-link-${id}`}
          className="underline"
        >
          {link.label}
        </Link>
      )}
      <button
        type="button"
        className="underline"
        data-agent-id={`row-toggle-refusal-dismiss-${id}`}
        onClick={onDismiss}
      >
        Dismiss
      </button>
    </div>
  );
}
