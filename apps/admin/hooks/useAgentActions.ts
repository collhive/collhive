"use client";

import type { AgentAction, FocusElement, NavigateTo } from "@collhive/types";
import { useRouter } from "next/navigation";
import { useCallback } from "react";
import { AGENT_NAVIGATE_EVENT, type AgentNavigateDetail } from "@/lib/agentEvents";

// How long domFocus() will keep watching the DOM for a target that hasn't
// appeared yet before giving up. A navigate_to's
// destination page mounts and fetches its own list in a useEffect that runs
// well after the WS frame carrying the next focus_element action arrives —
// this is generous enough to cover a real network round trip.
const FOCUS_WATCH_TIMEOUT_MS = 5000;

// Module-level cleanup for a pending domFocus() watcher (one at a time): a
// new navigate_to or focus_element must cancel whatever the previous one was
// still waiting on, so a stale watcher never steals focus after the fact.
let cancelPendingFocus: (() => void) | null = null;

function focusAndScroll(el: HTMLElement) {
  el.focus();
  el.scrollIntoView({ behavior: "smooth", block: "center" });
}

/**
 * True when the user is actively typing into a form control or
 * contenteditable region elsewhere on the page.
 *
 * A `focus_element` match found IMMEDIATELY is what the user just asked the
 * assistant to do — always safe to focus. But `domFocus`'s deferred
 * (`MutationObserver`) match can land up to `FOCUS_WATCH_TIMEOUT_MS` later,
 * well after the user has moved on to typing somewhere else (e.g. a page
 * search box while a just-created row's list is still loading) — stealing
 * the caret out from under a live keystroke. `document.body` itself doesn't
 * count as "editing" — it's the default `activeElement` when nothing has
 * focus.
 */
function isEditingElsewhere(): boolean {
  const active = document.activeElement;
  if (!active || active === document.body) return false;
  return active.matches("input, textarea, select, [contenteditable]");
}

/**
 * Focus the element matching `selector`, retrying until it appears.
 *
 * The target frequently doesn't exist yet when this runs: a `navigate_to`
 * action's destination page mounts and fetches its own list in a
 * `useEffect`, and the `focus_element` action for a just-created row can
 * arrive (and be dispatched) before that fetch resolves.
 * Rather than a fixed delay, this watches `document.body` for DOM mutations
 * and re-checks on every one, so it resolves as soon as the real element
 * shows up (covers any async list load, not just the one bug report), and
 * gives up silently after `FOCUS_WATCH_TIMEOUT_MS` — a missed focus is a
 * minor UX gap, never worth throwing over.
 */
function domFocus(selector: string) {
  cancelPendingFocus?.();
  cancelPendingFocus = null;

  const el = document.querySelector<HTMLElement>(selector);
  if (el) {
    focusAndScroll(el);
    return;
  }

  const observer = new MutationObserver(() => {
    const match = document.querySelector<HTMLElement>(selector);
    if (!match) return;
    // Deferred match only — an immediate match
    // above always focuses; this one arrives asynchronously and must not
    // preempt whatever the user has since started typing into. The row
    // becoming visible is still useful, so scrollIntoView always runs.
    if (isEditingElsewhere()) {
      match.scrollIntoView({ behavior: "smooth", block: "center" });
    } else {
      focusAndScroll(match);
    }
    cleanup();
  });
  observer.observe(document.body, { childList: true, subtree: true });

  const timer = setTimeout(() => {
    // Debug-level trace for a best-effort UX affordance that gave up — never
    // user-facing, never worth a warning.
    console.debug(`[useAgentActions] focus_element gave up waiting for ${selector}`);
    cleanup();
  }, FOCUS_WATCH_TIMEOUT_MS);

  const cleanup = () => {
    observer.disconnect();
    clearTimeout(timer);
    if (cancelPendingFocus === cleanup) cancelPendingFocus = null;
  };

  cancelPendingFocus = cleanup;
}

export function useAgentActions() {
  const router = useRouter();

  const execute = useCallback(
    (action: AgentAction) => {
      switch (action.action_type) {
        case "navigate_to": {
          // A new navigate_to supersedes whatever a previous focus_element
          // was still waiting on — otherwise a stale
          // watcher could steal focus on the new page after the fact.
          cancelPendingFocus?.();
          cancelPendingFocus = null;
          const { route } = action as NavigateTo;
          if (route) {
            router.push(route);
            // push() to the current route is a no-op and won't re-fetch a
            // client page's mount-effect data; broadcast so an already-mounted
            // page on `route` can reload itself. (Cross-route nav is unaffected:
            // the destination isn't mounted yet, so it just fetches on mount.)
            window.dispatchEvent(
              new CustomEvent<AgentNavigateDetail>(AGENT_NAVIGATE_EVENT, { detail: { route } })
            );
          }
          break;
        }
        case "focus_element": {
          const { selector } = action as FocusElement;
          if (selector) domFocus(selector);
          break;
        }
      }
    },
    [router]
  );

  const executeAll = useCallback(
    (actions: AgentAction[]) => {
      for (const action of actions) execute(action);
    },
    [execute]
  );

  return { execute, executeAll };
}
