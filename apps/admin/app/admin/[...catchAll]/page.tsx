import { notFound } from "next/navigation";

// Catches any URL under /admin/* that doesn't match a real page (a stale
// link, a removed route, a typo'd bookmark) and routes it to Next's
// nearest not-found boundary: app/admin/not-found.tsx, rendered inside
// app/admin/layout.tsx's sidebar/shell.
//
// This file exists because a segment-level not-found.tsx does NOT, by
// itself, catch an unmatched URL — the App
// Router only reaches a segment's not-found.tsx when notFound() is thrown
// from *within* that segment's own render tree, or when a request matches
// a segment already but a dynamic child is missing. A URL with no matching
// page anywhere never enters the /admin segment tree at all, so it falls
// through to the ROOT not-found (Next's built-in default, since this repo
// has no app/not-found.tsx) — verified by curling a build of this app pre-
// fix: /admin/connections came back as Next's generic "404: This page
// could not be found." page, with no AdminLayout markers in the SSR HTML.
// This catch-all closes that gap: it IS a real match for any otherwise-
// unmatched /admin/* URL, so its render — call notFound() — happens inside
// the /admin segment tree, which is what makes app/admin/not-found.tsx the
// boundary that resolves it.
//
// Cannot shadow a real route: Next.js always prefers a literal segment
// (e.g. app/admin/users/page.tsx) over a catch-all when both could match,
// and the next.config.ts redirects (/admin/skills, /admin/automations) are
// applied before filesystem route matching, so
// they fire first too. Checked against every existing /admin/* page
// and all three redirects.
export default function AdminCatchAll() {
  notFound();
}
