"use client";

import { useEffect, useRef } from "react";

const FOCUSABLE_SELECTOR =
  'button:not([disabled]), [href], input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])';

function focusableWithin(root: HTMLElement): HTMLElement[] {
  return Array.from(root.querySelectorAll<HTMLElement>(FOCUSABLE_SELECTOR));
}

/**
 * Focus management for an inline surface that replaces a modal —
 * InlineEditorBand/InlineRevealBand/InlinePanel — mirroring what a real dialog's own focus-trap machinery
 * does (`ConfirmModal`, `packages/chat-ui`), scaled down for a
 * single-level inline region rather than a full-page overlay:
 *
 *  - On mount, focuses the first focusable control inside `initialFocusRef`
 *    if given (falls back to `containerRef`'s own first control otherwise)
 *    — `InlinePanel` passes its CONTENT wrapper here, not the whole
 *    section, so the panel's header `Close` button (which renders BEFORE
 *    the content in DOM order, for its own top-right layout) doesn't win
 *    "first focusable" over the actual field the admin is there to edit.
 *  - While mounted, Tab/Shift+Tab WRAP within `containerRef` (the whole
 *    surface, header included) instead of leaking focus out to the rest
 *    of the page.
 *  - Escape calls the CURRENT `onEscape` (typically the surface's own
 *    Cancel/Close/Done handler) — read through a ref updated every
 *    render, so a later render's fresh closure (e.g. one that captures
 *    updated form state) is what actually runs, not whatever `onEscape`
 *    identity happened to exist at mount.
 *
 * The mount-time focus + the keydown listener are set up once per
 * `contentReady` VALUE (not truly empty deps — see that param's own doc) — re-running them on every
 * `onEscape` identity change would re-focus the first control on every
 * keystroke inside the band, which is its own bug; `contentReady`
 * defaults to `true` and never changes for the vast majority of callers,
 * so this is a no-op extension for them.
 *
 * Returning focus to whatever TRIGGERED the surface (a row's kebab, a
 * "Change" button) is deliberately NOT this hook's job — by the time this
 * effect can read `document.activeElement`, the trigger may already have
 * lost focus (e.g. `RowMenu`'s own trigger stays mounted, but the menu
 * ITEM that was clicked unmounts immediately, and a browser moves focus
 * to `<body>` when the focused element is removed, not back to the
 * trigger). The caller — which knows the actual opener, not just "focus
 * was somewhere" — restores it explicitly (see `rowMenuTriggerId`).
 */
export function useInlineFocusTrap(
  containerRef: React.RefObject<HTMLElement | null>,
  onEscape?: () => void,
  initialFocusRef?: React.RefObject<HTMLElement | null>,
  /**
   * An async panel (Edit wrapper/
   * Test operation/Refresh spec — anything whose content is a loading
   * spinner at MOUNT time, before its own data arrives) used to take
   * initial focus on the panel header's own `Close` button, since
   * `focusableWithin(initialFocusRef)[0]` was `undefined` at that instant
   * and the fallback to the container's first focusable control won
   * instead — precisely the case this hook's own docstring says it
   * avoids. Defaults to `true` (every existing caller's behaviour is
   * unchanged): when `false`, the mount-time focus step is skipped
   * entirely rather than falling back to `Close`; passing `true` once
   * the real content exists re-runs this effect (still just a single
   * empty-deps-shaped setup each time, not a re-render loop) and focuses
   * it then. Combine with `key={someIdentityThatChangesPerPanel}` on the
   * caller's own top-level element for the OTHER half of the async-panel bug — React
   * reusing the same component instance across two different panel
   * *kinds* on one row (e.g. Test operation -> Refresh spec) never
   * remounts, so this effect never reruns at all without a fresh key.
   */
  contentReady: boolean = true,
  /**
   * False for a surface nested in another trapped one (the
   * refresh panel inside the model band): Tab then flows on to the outer
   * surface's own controls instead of wrapping inside the inner one. Escape
   * is unaffected.
   */
  trapTab: boolean = true,
  /** A selector for the control that takes initial focus, instead of the first focusable one. */
  initialFocusSelector?: string
) {
  const onEscapeRef = useRef(onEscape);
  onEscapeRef.current = onEscape;

  // biome-ignore lint/correctness/useExhaustiveDependencies: containerRef/initialFocusRef are stable ref objects (their .current is read once per run, deliberately not tracked); onEscape is read through onEscapeRef so its identity deliberately doesn't re-run mount-time setup. contentReady IS tracked (see the param's own doc) — this is the one intentional exception to "empty deps" the file's header comment describes.
  useEffect(() => {
    const container = containerRef.current;
    if (!container) return;

    if (contentReady) {
      const initialTarget =
        (initialFocusSelector && container.querySelector<HTMLElement>(initialFocusSelector)) ||
        (initialFocusRef?.current && focusableWithin(initialFocusRef.current)[0]) ||
        focusableWithin(container)[0];
      initialTarget?.focus();
    }

    function onKeyDown(e: KeyboardEvent) {
      if (e.key === "Escape") {
        e.stopPropagation();
        onEscapeRef.current?.();
        return;
      }
      if (e.key !== "Tab" || !trapTab) return;
      const items = focusableWithin(container as HTMLElement);
      if (items.length === 0) return;
      const first = items[0];
      const last = items[items.length - 1];
      if (e.shiftKey && document.activeElement === first) {
        e.preventDefault();
        last.focus();
      } else if (!e.shiftKey && document.activeElement === last) {
        e.preventDefault();
        first.focus();
      }
    }

    container.addEventListener("keydown", onKeyDown);
    return () => container.removeEventListener("keydown", onKeyDown);
  }, [contentReady]);
}
