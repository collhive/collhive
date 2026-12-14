"use client";

import type { CollHiveClient } from "@collhive/api-client";
import { createClient } from "@collhive/api-client";
import { useRouter } from "next/navigation";
import { useMemo, useRef } from "react";
import { useAuth } from "./auth";

export type { CollHiveClient };

// The client object is created ONCE per AuthProvider lifetime and never
// recreated — not across the auth-ready flip, and not at
// any LATER point either. It reads the token via
// `getToken()`, a stable function `useAuth()` exposes that reads a ref
// AuthProvider itself owns and writes synchronously on every token change
// (see lib/auth.tsx's `getToken` doc comment for the full mechanism and the
// regression this replaced).
//
// Deliberately absent from this file: any hook-local copy of the token —
// no `tokenRef`, no "apply the boot value exactly once" flag. A
// per-hook copy is the bug: that kind of copy (a per-hook-instance
// `bootTokenAppliedRef` that clobbered a real, later-set token back to a
// stale boot-time value the first time a NEW `useClient()` consumer's own
// `waitForAuth()` resolved — e.g. a page that first mounts after sign-in).
// `getToken`/`waitForAuth` are both stable for the life of the
// AuthProvider, so there is nothing left for this memo to react to and
// nothing left here that can go stale relative to AuthProvider's own state.
export function useClient(): CollHiveClient {
  const { getToken, clearToken, waitForAuth } = useAuth();
  const router = useRouter();

  const clearTokenRef = useRef(clearToken);
  clearTokenRef.current = clearToken;
  const routerRef = useRef(router);
  routerRef.current = router;

  return useMemo(
    () =>
      createClient({
        // Absolute origin (not "") so the admin agent WebSocket gets a proper
        // ws://origin/ws/admin/agent URL — the WebSocket constructor needs an
        // absolute ws:// scheme, unlike relative fetch()es. HTTP is unaffected:
        // same origin, still proxied to the backend via the /api rewrite.
        // Mirrors apps/web's adapter. (WS "Not connected" fix.)
        baseUrl:
          process.env.NEXT_PUBLIC_API_URL ??
          (typeof window !== "undefined" ? window.location.origin : ""),
        // Read fresh, at the moment each request actually fires — never
        // captured ahead of time. See lib/auth.tsx.
        getToken,
        // Awaits only READINESS (has the boot-time localStorage read
        // happened yet?) — conveys no value. `getToken()` above is what
        // supplies the actual token, every time, at request time.
        waitForAuth,
        onUnauthorized: () => {
          clearTokenRef.current();
          routerRef.current.push("/admin/login");
        },
      }),
    [getToken, waitForAuth]
  );
}
