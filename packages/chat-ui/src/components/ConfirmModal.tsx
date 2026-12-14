import { X } from "lucide-react";
import type { CSSProperties, ReactNode, RefObject } from "react";
import { useEffect, useId, useRef } from "react";

/**
 * Shared accessible confirm/action dialog.
 * Replaces the copy-pasted, non-accessible modal shape that had
 * spread to at least seven files across `packages/chat-ui` and `apps/admin`
 * (`DeleteSkillModal`, `DeleteConversationModal`, `DeleteGroupConfirmModal`,
 * `DeleteBlueprintModal`, `DeleteBlockModal`, `DeletePersonaModal`,
 * `RemoveLocalServerModal`) — none of them closed
 * on Escape (the previous shape put the Escape handler on the *backdrop*,
 * which the dialog's own `stopPropagation` made unreachable whenever focus
 * was inside the dialog — i.e. always, once anything inside got focus),
 * none trapped or restored focus.
 *
 * Two usage modes:
 *  - **Built-in footer** (the common case): pass `onConfirm`, `confirmLabel`,
 *    `variant`, `busy`, `confirmDisabled` and this component renders the
 *    Cancel/Confirm button pair itself.
 *  - **Custom footer**: pass `footer` (any content, e.g. a caller's own
 *    `Btn` components) and the built-in buttons are skipped — this is what
 *    lets non-destructive modals (`NewBlueprintModal`, `AttachAutomationModal`)
 *    reuse the same accessible shell (Escape/focus-trap/focus-restore/
 *    `aria-labelledby`+`aria-describedby`) without being forced into a
 *    literal "confirm" shape.
 *
 * Accessibility, all independent of where focus happens to be at the time:
 *  - **Escape** closes via a `document`-level, capture-phase listener (not
 *    an `onKeyDown` on the backdrop) — this fixes a real
 *    keyboard bug, not just a re-styling.
 *  - **Focus trap**: Tab/Shift+Tab cycle within the dialog's focusable
 *    elements (disabled ones excluded), also via the same capture listener —
 *    including from focus that is currently OUTSIDE the trap's own
 *    first/last pair entirely (`body`, after clicking non-focusable copy
 *    like the title/description text; or the panel's own `tabIndex={-1}`
 *    fallback below), not just from exactly the first or last element.
 * While `busy` disables every built-in button, the
 *    trap keeps running (only Escape/backdrop-close are gated on `busy`)
 *    and falls back to the panel itself (`tabIndex={-1}`)
 *    as the focus target when the focusable list is empty.
 *  - **Mount-order stack**: with two `ConfirmModal`s mounted at once, only
 *    the TOPMOST (later-mounted) instance's document listener acts — on
 *    EITHER key it handles, Escape and Tab alike (an
 *    earlier version of this gate covered Escape only, which left a
 *    non-topmost instance's Tab branch free to fight the topmost one for
 *    focus routing and pin the trap).
 *  - **Initial focus**: if something inside the dialog already has focus
 *    after mount (e.g. a child input with its own `autoFocus`), that is left
 *    alone; otherwise `initialFocusRef`, then the Cancel button, then the
 *    first focusable descendant, in that order.
 *  - **Focus restore**: the element focused immediately before the dialog
 *    opened (the "opener") is refocused on unmount.
 *  - `role="dialog"`, `aria-modal="true"`, `aria-labelledby` (title),
 *    `aria-describedby` (description, when given).
 *
 * **Layout**: the panel caps at `maxHeight: "90vh"`; the title row and
 * footer never scroll, only the description+children region does
 * (`overflow-y: auto`) — so a tall body (a long form, an unbounded list of
 * env-var rows) never pushes Save/Cancel off-screen with no way to reach
 * them. Callers that used to wrap their own
 * content in a `max-h-[65vh] overflow-y-auto` div to get this no longer
 * need to — the scroll region is now provided here, generically. The same
 * scroll region put a save/submit error at risk of scrolling out of view
 * behind an always-pinned footer — the dedicated `error` prop renders between the scroll region and the footer,
 * outside the scroll, so it can never be scrolled away from the button
 * that produced it.
 */
export interface ConfirmModalProps {
  /** Dialog title — always rendered, wired to `aria-labelledby`. */
  title: ReactNode;
  /** Supporting copy directly under the title — wired to `aria-describedby`. */
  description?: ReactNode;
  /** Extra body content below the description (an input, an error message, a list). */
  children?: ReactNode;
  onCancel: () => void;
  /** Required unless `footer` is given. */
  onConfirm?: () => void;
  confirmLabel?: string;
  cancelLabel?: string;
  /** "danger" (default) uses the error color; "primary" uses the accent/gold color. */
  variant?: "danger" | "primary";
  /** Disables the built-in Confirm button (and Cancel, when `busyBlocksClose`); shows `busyLabel`. */
  busy?: boolean;
  busyLabel?: string;
  /** Disables just the Confirm button (e.g. a type-to-confirm gate). */
  confirmDisabled?: boolean;
  /** Replaces the built-in Cancel/Confirm footer entirely. */
  footer?: ReactNode;
  /** Shows an "X" close button in the header, wired to `onCancel`. */
  showCloseButton?: boolean;
  /** Focus this element on mount instead of the default (Cancel, or the first focusable). */
  initialFocusRef?: RefObject<HTMLElement | null>;
  /** Dialog panel max-width in px. Defaults to 340 (the original chat-ui width). */
  maxWidth?: number;
  /**
   * Whether a backdrop click dismisses the dialog. Default `true` (standard
   * modal UX, and what every migrated destructive confirm relies on).
   * Gates the backdrop ONLY — Escape has its own independent gate,
   * `dismissOnEscape` below (before that prop
   * existed, Escape was NOT gate-able by callers at all, which is why
   * `SetupLinkModal`'s `dismissOnBackdrop={false}` alone did not stop
   * Escape from discarding a one-time link). Set `false` on form dialogs
   * that hold typed input, where a stray click beside the panel would
   * otherwise silently discard unsaved work (see UX.md).
   */
  dismissOnBackdrop?: boolean;
  /**
   * Whether Escape dismisses the dialog. Default `true` (standard modal
   * UX). Independent of `dismissOnBackdrop` — a dialog can gate one, both,
   * or neither. Set `false` for a dialog whose content is a one-time
   * secret/link that must not vanish on a reflexive Escape press — `SetupLinkModal` sets both this and
   * `dismissOnBackdrop` to `false`, leaving only the explicit close
   * button/`Done` action as a way out. Still subject to `busyBlocksClose`
   * below, same as the backdrop.
   */
  dismissOnEscape?: boolean;
  /**
   * Whether `busy` also disables Escape, the backdrop click, and the
   * header "X" close button. Default `true` — the common case, where a
   * mutating request in flight shouldn't be abandoned mid-way by a stray
   * dismissal. Set `false` for a dialog whose in-flight request must stay
   * dismissible even while busy (e.g. a network call to a
   * customer-supplied URL that can hang) — `busy` then disables only the
   * built-in Confirm button.
   */
  busyBlocksClose?: boolean;
  /**
   * Save/submit error, rendered between the scroll region and the footer
   * — always visible, never inside the scrolling body (the
   * scroll region made every caller's own trailing
   * `{error && …}` block, if left inside `children`, liable to scroll out
   * of view under an always-pinned Save button). Prefer this over
   * embedding an error in a custom `footer` by hand.
   */
  error?: ReactNode;
}

const FOCUSABLE_SELECTOR =
  'button:not([disabled]), [href], input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])';

function focusablesIn(el: HTMLElement): HTMLElement[] {
  return Array.from(el.querySelectorAll<HTMLElement>(FOCUSABLE_SELECTOR));
}

// Mount-order stack (carried over):
// Each mounted ConfirmModal pushes its own identity here on
// mount and pops it on unmount, so the LAST entry is always whichever
// instance is currently topmost (later-mounted == rendered later in the
// DOM == visually on top, since every instance shares the same z-index).
// The keydown listener below is a document-level, capture-phase listener
// registered by EVERY mounted instance — `stopImmediatePropagation` alone
// only ever guaranteed exactly one of them reacts, not which one:
// capture-phase listeners on the same node run in REGISTRATION order, so
// stopImmediatePropagation on its own always acted on the FIRST-mounted
// (outermost) modal, never the topmost. Gating on this stack instead means
// only the topmost instance's listener actually acts; the rest no-op and
// let the event fall through to it.
const modalStack: symbol[] = [];

export default function ConfirmModal({
  title,
  description,
  children,
  onCancel,
  onConfirm,
  confirmLabel = "Confirm",
  cancelLabel = "Cancel",
  variant = "danger",
  busy = false,
  busyLabel,
  confirmDisabled = false,
  footer,
  showCloseButton = false,
  initialFocusRef,
  maxWidth = 340,
  dismissOnBackdrop = true,
  dismissOnEscape = true,
  busyBlocksClose = true,
  error,
}: ConfirmModalProps) {
  const titleId = useId();
  const descId = useId();
  const dialogRef = useRef<HTMLDivElement>(null);
  const cancelRef = useRef<HTMLButtonElement>(null);
  // Stable per-instance identity for the mount-order stack — a Symbol
  // rather than useId's string so it can't collide with anything, and
  // created once (lazy ref init) rather than on every render.
  const stackIdRef = useRef<symbol | null>(null);
  if (stackIdRef.current === null) stackIdRef.current = Symbol("ConfirmModal");

  // Whether `busy` currently blocks dismissal — Escape, the backdrop
  // click, and the header close button all share this one gate.
  const dismissBlocked = busy && busyBlocksClose;

  // Register this instance on the mount-order stack (see `modalStack`'s
  // own comment above) so the keydown handler below can tell whether it's
  // topmost.
  useEffect(() => {
    const id = stackIdRef.current as symbol;
    modalStack.push(id);
    return () => {
      const idx = modalStack.indexOf(id);
      if (idx !== -1) modalStack.splice(idx, 1);
    };
  }, []);

  // Focus restore: remember what had focus when the dialog opened (the
  // "opener"), and give it focus back on unmount — captured once, at mount.
  useEffect(() => {
    const opener = document.activeElement;
    return () => {
      if (opener instanceof HTMLElement && document.body.contains(opener)) {
        opener.focus();
      }
    };
  }, []);

  // Initial focus. Runs after the opener capture above so it doesn't race
  // it (both are mount-time effects; order is declaration order).
  // biome-ignore lint/correctness/useExhaustiveDependencies: deliberately mount-once — re-focusing on every ref-identity change would fight the user
  useEffect(() => {
    const dialog = dialogRef.current;
    if (!dialog) return;
    const active = document.activeElement;
    if (active instanceof HTMLElement && dialog.contains(active)) {
      // A child (e.g. a form input with its own `autoFocus`) already has
      // focus — React applies DOM `autoFocus` before effects run, so this
      // check is reliable, not a race.
      return;
    }
    const target = initialFocusRef?.current ?? cancelRef.current ?? focusablesIn(dialog)[0];
    target?.focus();
  }, []);

  // Escape-to-close + focus trap. Deliberately a `document`-level,
  // capture-phase listener rather than an `onKeyDown` on the backdrop —
  // the bug this replaces put Escape on the backdrop, which never fired
  // once focus was inside the dialog (the dialog's own `stopPropagation`
  // blocked the bubble). A capture-phase document listener works
  // regardless of what inside the dialog currently has focus.
  useEffect(() => {
    function onKeyDown(e: KeyboardEvent) {
      // Only the TOPMOST modal (the last entry on `modalStack`) reacts —
      // to EITHER key this listener handles. Hoisted above both the
      // Escape and the Tab branches: an earlier
      // version gated Escape only, so with two stacked ConfirmModals the
      // non-topmost instance's listener still ran first on Tab, saw focus
      // outside its own dialog, and force-routed it back to itself —
      // pinning the trap so the topmost dialog's own Tab handling never
      // got a turn. A non-topmost instance now just returns here — no
      // close, no focus routing, no stopImmediatePropagation — so the
      // event falls through to whichever instance (mounted later) is
      // actually topmost.
      if (modalStack[modalStack.length - 1] !== stackIdRef.current) return;
      if (e.key === "Escape") {
        // Escape and the backdrop click share the SAME busy-gate — see
        // `dismissBlocked` above — but each has
        // its OWN independent dismiss-gate on top of that
        // (`dismissOnEscape` here, `dismissOnBackdrop` on the backdrop's
        // own handler below). The Tab trap below
        // is NOT gated on either: it must keep running even while every
        // button is disabled, or a keyboard user mid-
        // request is focused on nothing and one Tab away from the page
        // behind the modal.
        if (dismissBlocked || !dismissOnEscape) return;
        // `stopImmediatePropagation`, not `stopPropagation`: with two `ConfirmModal`s mounted at once, `stopPropagation`
        // still lets every OTHER capture-phase listener on this same
        // `document` node run, so one Escape closes every open modal, not
        // just the topmost. `stopImmediatePropagation` stops sibling
        // listeners on this node too.
        e.stopImmediatePropagation();
        onCancel();
        return;
      }
      if (e.key !== "Tab") return;
      const dialog = dialogRef.current;
      if (!dialog) return;
      const list = focusablesIn(dialog);
      if (list.length === 0) {
        // Every focusable is disabled (busy) — the panel's own
        // `tabIndex={-1}` is the fallback focus target,
        // so at least something inside the dialog holds focus instead of
        // `body`.
        e.preventDefault();
        dialog.focus();
        return;
      }
      const first = list[0];
      const last = list[list.length - 1];
      const active = document.activeElement;
      if (active === last && !e.shiftKey) {
        e.preventDefault();
        first.focus();
      } else if (active === first && e.shiftKey) {
        e.preventDefault();
        last.focus();
      } else if (!(active instanceof Node) || !dialog.contains(active) || active === dialog) {
        // Focus is somewhere the trap above doesn't already handle —
        // `body` (e.g. after clicking the dialog's own title/description
        // text, which isn't focusable), the panel's own
        // `tabIndex={-1}` fallback, or anything else outside the
        // focusable list. Route straight to first/last rather than let
        // the browser's default tab order carry focus past the dialog.
        e.preventDefault();
        (e.shiftKey ? last : first).focus();
      }
    }
    document.addEventListener("keydown", onKeyDown, true);
    return () => document.removeEventListener("keydown", onKeyDown, true);
  }, [dismissBlocked, dismissOnEscape, onCancel]);

  // `.btn.danger`:
  // the admin dialog footer ("Cancel ghost + primary/
  // danger") draws its danger Confirm
  // button OUTLINED — transparent fill, `--color-error` text, a
  // low-alpha error border — not this component's pre-existing solid
  // red fill. That is a real, visible SHAPE change (not just a colour-
  // token swap), so — same "keep apps/web/apps/desktop unchanged" rule
  // as the panel radius above — it is gated behind its own CSS vars,
  // each falling back to this component's ORIGINAL solid-fill values;
  // only `apps/admin/app/globals.css` overrides them to the
  // outline shape. `primary`'s fallback fixes a real bug in the process:
  // the original literal was `--color-ink`, which FLIPS with the theme
  // (near-black in dark, near-white in light) — fine for web/desktop
  // (always dark, never set `data-theme`) but ~2:1 on the solid gold
  // fill in the admin's light theme wherever `variant="primary"` is used
  // (`ReactivateUserModal.tsx`/`ResetCredentialModal.tsx` both are —
  // see `Btn.tsx`'s identical fix for the fuller account of this bug
  // class). The fallback here is still the literal `--color-ink` value
  // (dark, unconditionally, since web/desktop never flip) — pixel-
  // identical to before for them — while admin's override points at
  // `--color-on-accent`, the token fixed dark ink in BOTH themes.
  const confirmBackground =
    variant === "danger"
      ? "var(--confirm-modal-danger-bg, var(--color-error))"
      : "var(--color-warm-authority)";
  const confirmTextColor =
    variant === "danger"
      ? "var(--confirm-modal-danger-color, var(--color-text-primary))"
      : "var(--confirm-modal-primary-color, var(--color-ink))";
  // `--confirm-modal-primary-border`: the PRIMARY branch used to be a bare, ungated
  // `"1px solid transparent"` literal — NOT the same as this
  // component's earlier literal, `"none"`, despite rendering the same
  // colour: a `1px solid <transparent>` border still occupies a layout
  // pixel, `none` doesn't. Measured live in apps/web (no admin caller
  // reaches `variant="primary"` today, so nothing there had ever
  // exercised this): the button grew 30px -> 32px tall. Gated the same
  // way as the danger button's own border now.
  const confirmBorder =
    variant === "danger"
      ? "var(--confirm-modal-danger-border, none)"
      : "var(--confirm-modal-primary-border, none)";

  // `var(--confirm-modal-button-radius, 6px)` — same fallback idiom as
  // the panel's own `borderRadius` above, applied to the footer buttons:
  // the admin `.btn` is sharp-cornered everywhere, including inside a
  // dialog (footer: "Cancel ghost + primary/danger"); apps/web/apps/desktop never define
  // this var and so keep the original 6px, unchanged.
  const buttonRadius = "var(--confirm-modal-button-radius, 6px)";

  const cancelButtonStyle: CSSProperties = {
    background: "transparent",
    border: "1px solid var(--color-border-dark)",
    borderRadius: buttonRadius,
    padding: "6px 14px",
    fontSize: 12,
    fontWeight: 600,
    color: "var(--color-text-secondary)",
    cursor: dismissBlocked ? "default" : "pointer",
    opacity: dismissBlocked ? 0.6 : 1,
  };

  const confirmButtonStyle: CSSProperties = {
    background: confirmBackground,
    border: confirmBorder,
    borderRadius: buttonRadius,
    padding: "6px 14px",
    fontSize: 12,
    fontWeight: 600,
    color: confirmTextColor,
    cursor: busy || confirmDisabled ? "default" : "pointer",
    opacity: busy || confirmDisabled ? 0.5 : 1,
    transition: "background 0.15s",
  };

  return (
    // biome-ignore lint/a11y/noStaticElementInteractions: backdrop click-to-close is standard modal UX; Escape/focus-trap are handled at the document level, not here.
    <div
      role="presentation"
      style={{
        position: "fixed",
        inset: 0,
        background: "rgba(0,0,0,0.6)",
        display: "flex",
        alignItems: "center",
        justifyContent: "center",
        zIndex: 1000,
      }}
      onClick={() => {
        if (dismissBlocked) return;
        if (!dismissOnBackdrop) return;
        onCancel();
      }}
    >
      {/* biome-ignore lint/a11y/useKeyWithClickEvents: onClick here only stops propagation to the backdrop — it is not an interactive action needing a keyboard equivalent. */}
      <div
        ref={dialogRef}
        role="dialog"
        aria-modal="true"
        aria-labelledby={titleId}
        aria-describedby={description ? descId : undefined}
        // Focus fallback when every real control is disabled (busy) — see
        // the Tab-trap handler's `list.length === 0` branch. `-1` keeps it out of the normal tab order otherwise.
        tabIndex={-1}
        onClick={(e) => e.stopPropagation()}
        style={{
          // --color-surface-elevated, with a --color-slate FALLBACK, not
          // a bare --color-slate (caught
          // by the widened contrast walk: any admin dialog built
          // on this shared component, e.g. AddProviderModal, renders
          // unreadable in the admin's light theme, since --color-slate
          // is a fixed dark literal in BOTH themes by design
          // (packages/brand/src/tokens.css's own header comment) — wrong
          // for apps/admin, which theme-switches. --color-surface-
          // elevated is the token already used for every other popover
          // surface (globals.css's own `select option` fix); it flips correctly for
          // admin's light theme (panel text clears 4.5:1+ against it in
          // both explicit themes). The CSS fallback is load-bearing, not decorative:
          // apps/web imports packages/brand/src/tokens.css directly, so
          // it already defines --color-surface-elevated and is
          // unaffected either way — but apps/desktop hand-duplicates its
          // own token subset in apps/desktop/src/renderer/globals.css
          // (a known, deliberately-unresolved divergence — see that
          // file's own comment) and did not
          // define --color-surface-elevated. Without the fallback, every ConfirmModal-based dialog on
          // desktop (DeleteConversationModal, DeleteSkillModal,
          // ConversationsSidebar, TokensPanel, …) would resolve `var()`
          // to nothing and render a transparent panel over the chat.
          // --color-surface-elevated is also added to desktop's own
          // token file, so desktop's
          // dialogs render from the real token rather than leaning on
          // the fallback going forward; the fallback stays as defence
          // for any consumer that hasn't picked that up yet.
          background: "var(--color-surface-elevated, var(--color-slate))",
          border: "1px solid var(--color-border-dark)",
          // `var(--confirm-modal-radius, 10px)`, not a
          // literal 10 — the restyled admin dialog
          // wants sharp
          // corners, but `radius: 0` is not itself a colour token, and
          // this component is shared by apps/web/apps/desktop, which
          // must render UNCHANGED (neither ever sets `--confirm-modal-
          // radius`, so they keep this literal's own 10px fallback —
          // same "CSS variable with a fallback" idiom used for the
          // panel background above, applied here to a shape property
          // instead of a colour one). Only `apps/admin/app/globals.css`
          // defines `--confirm-modal-radius: 0px` (unconditionally, not
          // per-theme — sharp corners apply in both dark and
          // light for admin).
          borderRadius: "var(--confirm-modal-radius, 10px)",
          padding: 24,
          width: "100%",
          maxWidth,
          maxHeight: "90vh",
          display: "flex",
          flexDirection: "column",
          gap: 16,
          overflow: "hidden",
        }}
      >
        <div
          style={{
            display: "flex",
            alignItems: "flex-start",
            justifyContent: "space-between",
            gap: 12,
          }}
        >
          <div
            id={titleId}
            style={{ fontSize: 14, fontWeight: 600, color: "var(--color-text-primary)" }}
          >
            {title}
          </div>
          {showCloseButton && (
            <button
              type="button"
              onClick={onCancel}
              disabled={dismissBlocked}
              aria-label="Close"
              style={{
                background: "none",
                border: "none",
                padding: 0,
                cursor: dismissBlocked ? "default" : "pointer",
                color: "var(--color-text-muted)",
                lineHeight: 1,
              }}
            >
              <X size={14} aria-hidden="true" />
            </button>
          )}
        </div>

        {/*
         * Scroll region: everything between the (fixed) title row above
         * and the (fixed) footer below. `minHeight: 0` is load-bearing —
         * without it, a flex child in a column flex container refuses to
         * shrink below its content size, so `overflow-y: auto` would never
         * actually engage and a tall body would push the footer past the
         * panel's own `maxHeight: 90vh` instead of scrolling internally.
         */}
        <div
          data-testid="confirm-modal-body"
          style={{
            display: "flex",
            flexDirection: "column",
            gap: 16,
            overflowY: "auto",
            minHeight: 0,
          }}
        >
          {description && (
            <div
              id={descId}
              style={{ fontSize: 12, color: "var(--color-text-muted)", lineHeight: 1.6 }}
            >
              {description}
            </div>
          )}

          {children}
        </div>

        {error && (
          <p
            data-testid="confirm-modal-error"
            style={{ fontSize: 12, color: "var(--color-error)", margin: 0 }}
          >
            {error}
          </p>
        )}

        {footer ?? (
          <div style={{ display: "flex", gap: 8, justifyContent: "flex-end" }}>
            <button
              ref={cancelRef}
              type="button"
              onClick={onCancel}
              disabled={dismissBlocked}
              style={cancelButtonStyle}
            >
              {cancelLabel}
            </button>
            <button
              type="button"
              onClick={onConfirm}
              disabled={busy || confirmDisabled}
              style={confirmButtonStyle}
            >
              {busy ? (busyLabel ?? `${confirmLabel}…`) : confirmLabel}
            </button>
          </div>
        )}
      </div>
    </div>
  );
}
