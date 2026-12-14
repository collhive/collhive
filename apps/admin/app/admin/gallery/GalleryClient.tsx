"use client";

import { notFound } from "next/navigation";
import { useEffect, useState } from "react";
import { PrimitivesGallery } from "../_gallery/PrimitivesGallery";

/**
 * The shared primitives gallery's CLIENT-side gate. The real, request-blocking gate is now
 * `page.tsx`'s own async Server Component — a Server Component's
 * `notFound()` resolves BEFORE any response is sent, which is what
 * actually makes `curl` see a `404` status line instead of the `200`
 * this file's own client-only check could ever produce (confirmed live:
 * `curl -o /dev/null -w '%{http_code}' /admin/gallery` returned `200`
 * pre-fix even with the gate correctly rendering "Page not found" in the
 * browser). This component is kept as a SECOND, independent layer —
 * defense in depth for a future caller that renders `PrimitivesGallery`
 * from somewhere the server gate doesn't cover, and because the gate
 * itself was sound: only the missing status code was the problem.
 *
 * The gate does its own `fetch("/api/tenant/config")` rather than
 * reusing `lib/oidc.tsx`'s `useDevAuthEnabled()`: that hook's context
 * defaults `devAuthEnabled` to `false` during the initial fetch, with no
 * separate "still loading" signal exposed — calling `notFound()` on that
 * transient `false` would 404 a real dev-bypass-enabled backend for the
 * instant before its own fetch resolves. This file tracks its own
 * three-state status instead, and only calls `notFound()` once the
 * request has actually resolved to `false` (or failed) — see the
 * `loading` branch below, which intentionally renders nothing rather
 * than either the gallery or a 404 while the check is in flight.
 */
export function GalleryClient() {
  const [status, setStatus] = useState<"loading" | "allowed" | "blocked">("loading");

  useEffect(() => {
    let cancelled = false;
    fetch("/api/tenant/config")
      .then((res) => (res.ok ? res.json() : null))
      .then((data) => {
        if (cancelled) return;
        setStatus(data?.dev_auth_enabled === true ? "allowed" : "blocked");
      })
      .catch(() => {
        if (!cancelled) setStatus("blocked");
      });
    return () => {
      cancelled = true;
    };
  }, []);

  if (status === "loading") return null;
  if (status === "blocked") {
    notFound();
    // `notFound()` always throws in real Next.js, unwinding the render
    // before this line — the explicit `return null` is for this file's
    // own test, whose mock (`vi.fn()`, matching `[...catchAll]/
    // page.test.tsx`'s own pattern) does NOT throw and so returns
    // normally: without this line the component would fall through and
    // render the gallery anyway on the very next statement, defeating
    // the gate for the one caller (the test) that can't rely on the
    // real throw.
    return null;
  }
  return <PrimitivesGallery />;
}
