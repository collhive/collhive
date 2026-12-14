"use client";

import { usePathname } from "next/navigation";
import { useEffect, useRef } from "react";
import { AGENT_NAVIGATE_EVENT, type AgentNavigateDetail } from "@/lib/agentEvents";

/**
 * Reload a page's data when the admin assistant navigates to the page's own
 * route while the admin is already on it.
 *
 * `router.push(route)` to the CURRENT route is a no-op in the App Router, so
 * a client page's mount-effect fetch never re-runs when the assistant
 * creates/updates something and then `navigate_to`s here — the new row (or
 * changed config) never appears without a manual refresh. `navigate_to`'s
 * handler (`useAgentActions.ts`) broadcasts `AGENT_NAVIGATE_EVENT` on every
 * navigation specifically so an already-mounted page can reload itself; this
 * hook is the one place that subscribes to it (extracted from
 * `automations/blocks/AutomationsPageInner.tsx`, the only page that had this
 * wired before, into a shared hook so the other six assistant destinations
 * don't each reimplement it).
 *
 * `reload` is read through a ref so the subscription doesn't need to be torn
 * down and recreated whenever the caller's `reload` identity changes across
 * renders — only `pathname` changing does that (which happens only on a real
 * route change, not a same-route navigate).
 */
export function useAgentNavigateReload(reload: () => void | Promise<void>): void {
  const pathname = usePathname();
  const reloadRef = useRef(reload);
  reloadRef.current = reload;

  useEffect(() => {
    function onAgentNavigate(e: Event) {
      const detail = (e as CustomEvent<AgentNavigateDetail>).detail;
      // The route may carry a query (`/admin/models?tab=guard`):
      // a same-PAGE navigate reloads whatever the query selects.
      if (detail?.route?.split(/[?#]/)[0] === pathname) {
        // Callers pass their existing mount-effect loader, which several
        // pages call bare (no `.catch`) because their own mount `useEffect`
        // is the thing that swallows the rejection. Swallow it here too, so
        // every caller gets the same "best-effort reload, never throw"
        // behavior regardless of whether its `load` does.
        Promise.resolve(reloadRef.current()).catch(() => {});
      }
    }
    window.addEventListener(AGENT_NAVIGATE_EVENT, onAgentNavigate);
    return () => window.removeEventListener(AGENT_NAVIGATE_EVENT, onAgentNavigate);
  }, [pathname]);
}
