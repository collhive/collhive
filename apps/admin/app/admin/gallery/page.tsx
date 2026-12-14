import { notFound } from "next/navigation";
import { GalleryClient } from "./GalleryClient";

/**
 * The shared primitives gallery — dev-only, 404 everywhere else. Renders every primitive in every documented state
 * (`../_gallery/PrimitivesGallery.tsx`, via `GalleryClient.tsx`); used
 * by `apps/admin/e2e/primitives.spec.ts` (dimension/padding/radius
 * measurements) and by `contrast.spec.ts`'s existing walk (both
 * themes).
 *
 * **A real Server Component, not "use client"**: the first version of this file WAS
 * "use client", so its `notFound()` call — correct in every other way —
 * could never produce an actual HTTP 404 status. Next.js only commits a
 * response's status code during the SERVER render; a Client Component's
 * `notFound()` fires after hydration, once the browser already has a
 * `200` response in hand, so the DOM correctly ends up showing "Page not
 * found" while the network tab (and `curl`) still reads `200` — measured
 * live: `curl -o /dev/null -w '%{http_code}' /admin/gallery` returned
 * `200` pre-fix. This file now does the definitive check itself, as a
 * plain async Server Component — `notFound()` here throws BEFORE any
 * bytes go to the client, which is what makes the status line real.
 * `GalleryClient.tsx` keeps its OWN independent client-side gate as a
 * second layer (see that file's own comment for why it's kept, not
 * removed): the client race handling stays.
 *
 * Reads the backend directly (`BACKEND_URL`, the SAME env var and
 * fallback `next.config.ts`'s own `rewrites()` uses) rather than a
 * relative `/api/tenant/config` path: a relative URL has no meaning to
 * Node's `fetch` running on the server — there is no browser to resolve
 * it against, and Next's `rewrites()` proxy only intercepts BROWSER-
 * originated requests, never a Server Component's own server-side
 * `fetch` call. `cache: "no-store"` — this check must re-run on every
 * request, not memoize across them (the whole point is catching a
 * config value that can change at runtime).
 */
async function isDevAuthEnabled(): Promise<boolean> {
  const backendUrl = process.env.BACKEND_URL ?? "http://localhost:8000";
  try {
    const res = await fetch(`${backendUrl}/api/tenant/config`, { cache: "no-store" });
    if (!res.ok) return false;
    const data = await res.json();
    return data?.dev_auth_enabled === true;
  } catch {
    return false;
  }
}

export default async function GalleryPage() {
  const enabled = await isDevAuthEnabled();
  if (!enabled) {
    notFound();
    // See GalleryClient.tsx's identical pattern: `notFound()` always
    // throws in real Next.js, unwinding the render before this line —
    // the explicit `return null` is for this file's own test, whose
    // mock does NOT throw and so returns normally.
    return null;
  }
  return <GalleryClient />;
}
