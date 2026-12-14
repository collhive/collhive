"use client";

import type {
  AgentAction,
  FocusElement,
  HighlightElement,
  NavigateTo,
  OpenDrawer,
  PrefillField,
} from "@collhive/types";
import { useRouter } from "next/navigation";
import { useCallback } from "react";
import { AGENT_NAVIGATE_EVENT, type AgentNavigateDetail } from "@/lib/agentEvents";

// CSS custom properties resolve fine in plain imperative
// `element.style.X = "..."` assignments too — no React/JSX needed — so
// this module uses the SAME tokens as everywhere else
// (this file lives under apps/admin/hooks, outside the
// original check-colors.cjs's app/lib-only scope, so its literal
// rgba(200,171,107,*) triples went unswept until the check was widened).
// GOLD is the accent FILL — right for the highlight ring below (a
// decorative emphasis border, the same job `.navitem.active`'s
// border-left does with the same token). GOLD_TEXT is the accent used AS
// foreground text (the callout's label) — needs `--color-accent-text`,
// not the fill, for the same reason every other "gold text" site in this
// PR does.
const GOLD = "var(--color-warm-authority)";
const GOLD_TEXT = "var(--color-accent-text)";
const GOLD_BORDER = "var(--color-border-accent)";
const HIGHLIGHT_DURATION_MS = 3000;
// How long domFocus() will keep watching the DOM for a target that hasn't
// appeared yet before giving up. A navigate_to's
// destination page mounts and fetches its own list in a useEffect that runs
// well after the WS frame carrying the next focus_element action arrives —
// this is generous enough to cover a real network round trip.
const FOCUS_WATCH_TIMEOUT_MS = 5000;

// Module-level cleanup so any new highlight/action dismisses the previous one.
let cleanupHighlight: (() => void) | null = null;

function domHighlight(selector: string) {
  // Dismiss previous highlight immediately
  cleanupHighlight?.();
  cleanupHighlight = null;

  const el = document.querySelector<HTMLElement>(selector);
  if (!el) return;

  // Gold ring via inline style (doesn't conflict with Tailwind)
  const prevOutline = el.style.outline;
  const prevOutlineOffset = el.style.outlineOffset;
  el.style.outline = `2px solid ${GOLD}`;
  el.style.outlineOffset = "2px";

  // Callout label — floating div pointing at the element
  const rect = el.getBoundingClientRect();
  const callout = document.createElement("div");
  const label = selector.replace(/\[data-agent-id="([^"]+)"\]/, "$1").replace(/^#/, "");

  // Position above the element; flip below if too close to top
  const top = rect.top > 44 ? rect.top - 36 : rect.bottom + 6;
  callout.style.cssText = [
    "position:fixed",
    `top:${top}px`,
    `left:${Math.max(8, rect.left)}px`,
    "background:color-mix(in srgb, var(--color-warm-authority) 15%, transparent)",
    `border:1px solid ${GOLD_BORDER}`,
    `color:${GOLD_TEXT}`,
    "font:500 11px/1.5 'JetBrains Mono',ui-monospace,monospace",
    "padding:3px 10px",
    "border-radius:6px",
    "pointer-events:none",
    "white-space:nowrap",
    "z-index:9999",
    "transition:opacity 150ms",
  ].join(";");
  callout.textContent = `▶ ${label}`;
  document.body.appendChild(callout);

  const cleanup = () => {
    el.style.outline = prevOutline;
    el.style.outlineOffset = prevOutlineOffset;
    callout.remove();
    if (cleanupHighlight === cleanup) cleanupHighlight = null;
  };

  cleanupHighlight = cleanup;
  const timer = setTimeout(cleanup, HIGHLIGHT_DURATION_MS);

  // Return cleanup so callers can dismiss immediately on next action
  return () => {
    clearTimeout(timer);
    cleanup();
  };
}

// Module-level cleanup for a pending domFocus() watcher, mirroring cleanupHighlight's
// single-pending-thing-at-a-time shape: a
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

function domPrefill(fieldId: string, value: unknown) {
  const el = document.querySelector<HTMLInputElement | HTMLTextAreaElement | HTMLSelectElement>(
    `[data-agent-id="${fieldId}"], #${fieldId}`
  );
  if (!el) return;
  const nativeInputSetter = Object.getOwnPropertyDescriptor(
    Object.getPrototypeOf(el),
    "value"
  )?.set;
  if (nativeInputSetter) {
    nativeInputSetter.call(el, String(value ?? ""));
    el.dispatchEvent(new Event("input", { bubbles: true }));
    el.dispatchEvent(new Event("change", { bubbles: true }));
  }
}

/** Callbacks for actions that require React-level state (drawers). */
export interface AgentActionCallbacks {
  onOpenDrawer?: (drawerId: string) => void;
  onPrefillField?: (fieldId: string, value: unknown) => void;
}

export function useAgentActions(callbacks?: AgentActionCallbacks) {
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
        case "highlight_element": {
          const { selector } = action as HighlightElement;
          if (selector) domHighlight(selector);
          break;
        }
        case "focus_element": {
          // Dismiss any active highlight when focus action runs
          cleanupHighlight?.();
          const { selector } = action as FocusElement;
          if (selector) domFocus(selector);
          break;
        }
        case "open_drawer": {
          const { drawer_id } = action as OpenDrawer;
          if (drawer_id) callbacks?.onOpenDrawer?.(drawer_id);
          break;
        }
        case "prefill_field": {
          // Dismiss active highlight so the newly filled field is the focus
          cleanupHighlight?.();
          const { field_id, value } = action as PrefillField;
          if (field_id != null) {
            domPrefill(field_id, value);
            callbacks?.onPrefillField?.(field_id, value);
          }
          break;
        }
      }
    },
    [router, callbacks]
  );

  const executeAll = useCallback(
    (actions: AgentAction[]) => {
      for (const action of actions) execute(action);
    },
    [execute]
  );

  return { execute, executeAll };
}
