/**
 * A short, human relative-time string ("2 minutes ago", "1 day ago") —
 * extracted from `apps/admin/app/admin/page.tsx` (`next build`'s own
 * page-export contract check): a `page.tsx`
 * module may only export the specific fields Next's App Router recognizes
 * (`default`, `generateMetadata`, …) — a plain named export like this one
 * fails `next build`'s TypeScript pass with "is not a valid Page export
 * field," a check `vitest` never runs and so never caught this while the
 * function lived inline in the page module.
 */
export function relativeTime(iso: string): string {
  const deltaMs = Date.now() - new Date(iso).getTime();
  const minutes = Math.round(deltaMs / 60_000);
  if (minutes < 1) return "just now";
  if (minutes < 60) return `${minutes} minute${minutes === 1 ? "" : "s"} ago`;
  const hours = Math.round(minutes / 60);
  if (hours < 24) return `${hours} hour${hours === 1 ? "" : "s"} ago`;
  const days = Math.round(hours / 24);
  return `${days} day${days === 1 ? "" : "s"} ago`;
}
