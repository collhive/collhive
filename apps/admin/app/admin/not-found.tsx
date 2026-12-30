import { Compass } from "lucide-react";
import Link from "next/link";

// This boundary renders when `notFound()` is thrown from within the /admin
// segment tree — which any admin page can do directly, and which
// app/admin/[...catchAll]/page.tsx does unconditionally for every otherwise-
// unmatched /admin/* URL (a stale link, a removed route, a typo'd bookmark).
// The catch-all is load-bearing: a segment-level not-found.tsx does NOT by
// itself catch an unmatched URL — an unmatched URL never enters this
// segment's tree at all, so without the catch-all it falls through to
// Next's built-in ROOT 404 (this repo has no app/not-found.tsx), rendered
// outside app/admin/layout.tsx entirely: no sidebar, no way back. Placed at
// this segment (not the app root) so this file renders wrapped by that
// layout's sidebar/shell instead. (the catch-all is required:
// a segment-level not-found.tsx alone does not do this).
export default function AdminNotFound() {
  return (
    <div className="flex flex-1 flex-col items-center justify-center gap-4 overflow-y-auto p-4 sm:p-8 text-center">
      <Compass size={32} style={{ color: "var(--color-text-muted)" }} />
      <div>
        <h1 className="text-lg font-semibold text-[var(--color-text-primary)]">Page not found</h1>
        <p className="mt-1 text-sm" style={{ color: "var(--color-text-secondary)" }}>
          There's nothing here. The page may have moved, or the link you followed is out of date.
        </p>
      </div>
      <Link
        href="/admin"
        className="mt-2 flex items-center gap-1.5 rounded-none px-3.5 py-2 text-xs font-semibold uppercase tracking-wider transition-opacity"
        style={{
          background: "var(--color-warm-authority)",
          color: "var(--color-on-accent)",
        }}
      >
        Back to Overview
      </Link>
    </div>
  );
}
