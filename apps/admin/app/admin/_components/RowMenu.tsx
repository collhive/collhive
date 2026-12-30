"use client";

import { MoreVertical } from "lucide-react";
import { useEffect, useId, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { focusNextTabbableAfter } from "./tabOrder";
import { useAnchorRect, useCloseOnAnchorScroll } from "./useAnchorRect";

/**
 * RowMenu — the design's `.kebab`/`.kebabmenu`: a per-row overflow menu,
 * 28px trigger, 172px popover on `--color-surface-elevated`, an optional
 * separator before a `danger`-styled item (the design's own "Change role
 * / Deactivate / — / Delete" example).
 *
 * The popover is portalled to `document.body` and placed `fixed` beside its trigger
 * (right edges aligned, kept inside the viewport, flipped above when there is no room
 * below), because a table's scroll frame (`DataTable`) clips whatever is positioned
 * inside it.
 *
 * Full keyboard support, the standard `menu`/`menuitem` pattern (not a
 * native `<select>` or `ConfirmModal`'s own focus-trap machinery — this
 * is a lighter-weight, single-level popup):
 *  - **Trigger**: `ArrowDown`/`Enter`/`Space` opens and focuses the first
 *    item; `ArrowUp` opens and focuses the last.
 *  - **Open menu**: `ArrowDown`/`ArrowUp` move focus (wrapping), `Home`/
 *    `End` jump to the first/last item, `Escape` closes and returns
 *    focus to the trigger, `Enter`/`Space` activates the focused item
 *    (closing the menu first, so the item's own `onSelect` — e.g.
 *    opening a `ConfirmModal` — doesn't race the menu's own unmount).
 *  - **Outside click**: closes without activating anything (a
 *    `mousedown` listener, document-level, only while open).
 *  - **Disabled items follow the APG "disabled menu item" pattern, not
 *    a native `disabled` button** (a real regression the native-`disabled` version had: a disabled
 *    `<button disabled>` is unfocusable in every real browser, so
 *    Arrow/Home/End skipped right over it and a screen-reader user
 *    could never even discover WHY an item was unavailable; jsdom
 *    doesn't reproduce that — it happily focuses a disabled button —
 *    which is exactly how the bug shipped unnoticed through this
 *    primitive's own jsdom unit tests). A disabled item instead stays a
 *    plain, focusable `role="menuitem"` button: `aria-disabled="true"`
 *    (not the `disabled` attribute), its reason exposed BOTH as a
 *    `title` tooltip (mouse) and via `aria-describedby` pointing at a
 *    visually-hidden span carrying the same text (screen reader);
 *    Arrow/Home/End visit it exactly like any other item; activating it
 *    (click, or Enter/Space while focused — both funnel through the
 *    same `onClick`) is a no-op — neither `onSelect` fires nor does the
 *    menu close.
 */
export interface RowMenuItem {
  label: string;
  onSelect: () => void;
  danger?: boolean;
  icon?: React.ReactNode;
  /** Renders the design's `.sep` divider immediately above this item. */
  separatorBefore?: boolean;
  /**
   * Disables this item (e.g. "Reset credential" when local sign-in is off
   * workspace-wide) — rendered as
   * `aria-disabled="true"` on a still-FOCUSABLE button (APG's
   * disabled-menu-item pattern, not a native
   * `disabled` button — see this file's own header doc for why). Its
   * `onSelect` never fires and the menu never closes on activation, but
   * Tab/Arrow/Home/End all still reach it like any other item. Additive
   * — omitted, every existing caller is unaffected.
   */
  disabled?: boolean;
  /**
   * The reason shown as this item's `title` tooltip AND as its `aria-describedby` text while `disabled`
   * — a plain repeat of `label` as
   * the tooltip ("Reset credential" hovering "Reset credential") conveys
   * nothing; falls back to `label` when omitted so an existing caller
   * that hasn't been given a reason yet still shows SOMETHING rather
   * than a silently blank tooltip/description.
   */
  disabledReason?: string;
  /**
   * A stable `data-agent-id` for this item's button — mirrors the
   * per-action prefixed ids the row-level text-button actions carried
   * before this menu replaced them (e.g. `user-deactivate-{id}`, UX.md's
   * Users page section), for e2e/admin-assistant targeting that doesn't
   * want to depend on the item's visible label text. Additive — omitted,
   * every existing caller is unaffected.
   */
  dataAgentId?: string;
}

/**
 * The stable DOM id a RowMenu's own trigger button renders when the
 * caller passes `triggerId={rowMenuTriggerId(rowId)}` — a shared helper
 * (not just an inline template string at each call site) so a page can
 * reliably restore focus to "the row's kebab" after an inline surface it
 * opened (an InlineEditorBand/InlineRevealBand/InlinePanel) closes via `document.getElementById(...)?.focus()`,
 * without hardcoding the id format in two places.
 */
export function rowMenuTriggerId(rowId: string): string {
  return `rowmenu-trigger-${rowId}`;
}

const MENU_WIDTH = 172;
const MENU_ITEM_HEIGHT = 34;
const MENU_EDGE = 8;

/** Fixed placement for the popover: right edges aligned, inside the viewport, flipped above when below is too short. */
function menuPosition(trigger: DOMRect | null, itemCount: number): React.CSSProperties {
  if (!trigger) return { position: "fixed", visibility: "hidden", top: 0, left: 0 };
  const height = itemCount * MENU_ITEM_HEIGHT + 4;
  const left = Math.max(
    MENU_EDGE,
    Math.min(trigger.right - MENU_WIDTH, window.innerWidth - MENU_WIDTH - MENU_EDGE)
  );
  const below = trigger.bottom + 4;
  const top =
    below + height > window.innerHeight && trigger.top - 4 - height >= 0
      ? trigger.top - 4 - height
      : below;
  return { position: "fixed", top, left };
}

export function RowMenu({
  items,
  "aria-label": ariaLabel,
  triggerId,
}: {
  items: RowMenuItem[];
  "aria-label": string;
  /** Rendered as the trigger button's own `id` — see `rowMenuTriggerId`. Optional, additive. */
  triggerId?: string;
}) {
  const [open, setOpen] = useState(false);
  const [activeIndex, setActiveIndex] = useState(0);
  const triggerRef = useRef<HTMLButtonElement>(null);
  const menuRef = useRef<HTMLDivElement>(null);
  const itemRefs = useRef<(HTMLButtonElement | null)[]>([]);
  // Base for each disabled item's own aria-describedby target — React's useId() so many RowMenus on
  // one page (one per table row) never collide, independent of whether
  // the caller passed `triggerId`.
  const reasonIdBase = useId();
  const menuId = useId();
  const triggerRect = useAnchorRect(triggerRef, open);

  useEffect(() => {
    if (!open) return;
    itemRefs.current[activeIndex]?.focus({ preventScroll: true });
  }, [open, activeIndex]);

  useEffect(() => {
    if (!open) return;
    function onMouseDown(e: MouseEvent) {
      if (menuRef.current?.contains(e.target as Node)) return;
      if (triggerRef.current?.contains(e.target as Node)) return;
      setOpen(false);
    }
    document.addEventListener("mousedown", onMouseDown);
    return () => document.removeEventListener("mousedown", onMouseDown);
  }, [open]);

  // The popover is `fixed` beside its kebab: a scroll that moves the kebab (the page, the
  // table frame, a scrolling ancestor) would leave it floating away, so it closes.
  useCloseOnAnchorScroll(triggerRef, menuRef, open, () => setOpen(false));

  function close(refocusTrigger: boolean) {
    setOpen(false);
    if (refocusTrigger) triggerRef.current?.focus();
  }

  return (
    <div className="relative inline-block text-right">
      <button
        ref={triggerRef}
        id={triggerId}
        type="button"
        aria-label={ariaLabel}
        aria-haspopup="menu"
        aria-expanded={open}
        aria-controls={open ? menuId : undefined}
        onClick={() => {
          setActiveIndex(0);
          setOpen((v) => !v);
        }}
        onKeyDown={(e) => {
          if (e.key === "ArrowDown" || e.key === "Enter" || e.key === " ") {
            e.preventDefault();
            setActiveIndex(0);
            setOpen(true);
          } else if (e.key === "ArrowUp") {
            e.preventDefault();
            setActiveIndex(items.length - 1);
            setOpen(true);
          }
        }}
        className="inline-flex h-7 w-7 items-center justify-center rounded-none"
        style={{ color: "var(--color-text-secondary)" }}
      >
        <MoreVertical size={16} />
      </button>
      {open &&
        createPortal(
          <div
            ref={menuRef}
            id={menuId}
            role="menu"
            aria-label={ariaLabel}
            className="z-[100] w-[172px] overflow-hidden rounded-none text-left"
            style={{
              // The first render after opening has no measured rectangle yet: read it directly, so
              // the menu is never hidden when the effect below moves focus into it.
              ...menuPosition(
                triggerRect ?? triggerRef.current?.getBoundingClientRect() ?? null,
                items.length
              ),
              background: "var(--color-surface-elevated)",
              border: "1px solid var(--color-border-dark)",
              boxShadow: "0 8px 24px rgba(0, 0, 0, 0.45)",
            }}
            onKeyDown={(e) => {
              if (e.key === "Escape") {
                e.preventDefault();
                close(true);
              } else if (e.key === "Tab") {
                // The menu sits at the end of <body>, so the browser's own Tab would land at
                // the far end of the page: put focus back where the menu came from instead.
                e.preventDefault();
                close(false);
                const trigger = triggerRef.current;
                if (trigger) {
                  if (e.shiftKey) trigger.focus();
                  else if (!focusNextTabbableAfter(trigger, menuRef.current)) trigger.focus();
                }
                // No further branch below can run with zero items — guard
                // once, here, rather than in each: `(i + 1) % items.length` is `NaN`
                // when `items.length === 0`, and every arrow/Home/End
                // branch shares that same divisor.
              } else if (items.length > 0) {
                if (e.key === "ArrowDown") {
                  e.preventDefault();
                  setActiveIndex((i) => (i + 1) % items.length);
                } else if (e.key === "ArrowUp") {
                  e.preventDefault();
                  setActiveIndex((i) => (i - 1 + items.length) % items.length);
                } else if (e.key === "Home") {
                  e.preventDefault();
                  setActiveIndex(0);
                } else if (e.key === "End") {
                  e.preventDefault();
                  setActiveIndex(items.length - 1);
                }
              }
            }}
          >
            {items.map((item, i) => (
              // Role="none": role="menu"'s owned children must each be
              // menuitem/menuitemcheckbox/menuitemradio/group/separator —
              // a plain <div> here (just a grouping convenience for the
              // optional separator above the button) failed
              // aria-required-children (measured: [role="menu"]'s three
              // children were all {DIV, role:null}). role="none" removes
              // this wrapper from the accessibility tree, exposing its
              // <button role="menuitem"> child (and the separator, given
              // its own role below) as if they were direct children of
              // the menu.
              <div key={item.label} role="none">
                {item.separatorBefore && (
                  // <hr>, not a <div role="separator"> (biome's own
                  // useSemanticElements/useFocusableInteractive/
                  // useAriaPropsForRole findings on the first version of
                  // this fix): <hr> carries an implicit separator role
                  // that needs no extra ARIA props and no tabIndex to be
                  // valid — a bare role="separator" div does.
                  <hr
                    className="my-0.5 h-px border-0"
                    style={{ background: "var(--color-border-dark)" }}
                  />
                )}
                <button
                  ref={(el) => {
                    itemRefs.current[i] = el;
                  }}
                  type="button"
                  role="menuitem"
                  tabIndex={-1}
                  aria-disabled={item.disabled ? "true" : undefined}
                  aria-describedby={item.disabled ? `${reasonIdBase}-reason-${i}` : undefined}
                  data-agent-id={item.dataAgentId}
                  title={item.disabled ? (item.disabledReason ?? item.label) : undefined}
                  onClick={() => {
                    // APG disabled-menu-item pattern: a disabled item stays focusable —
                    // see this file's own header doc — so activation is
                    // guarded HERE rather than by a native `disabled`
                    // attribute. A no-op: neither onSelect fires nor does
                    // the menu close, so the item stays exactly where the
                    // user left it.
                    if (item.disabled) return;
                    // Close(true), not close(false): the menu item itself is
                    // about to unmount, and without an explicit refocus
                    // the browser drops focus to <body> — measured live.
                    // Refocusing the trigger here is safe even when
                    // `onSelect` opens its own focus-managing surface (a
                    // `ConfirmModal`, or a band using
                    // `useInlineFocusTrap`): that surface's own mount-time
                    // auto-focus runs in the same commit, right after, and
                    // simply takes focus back — this line only matters for
                    // an item whose `onSelect` does NOT grab focus itself.
                    close(true);
                    item.onSelect();
                  }}
                  className={`flex h-[34px] w-full items-center gap-2 px-3 text-xs ${
                    item.disabled ? "cursor-not-allowed opacity-40" : ""
                  }`}
                  style={{
                    color: item.danger ? "var(--color-error)" : "var(--color-text-secondary)",
                  }}
                >
                  {item.icon}
                  <span>{item.label}</span>
                </button>
                {item.disabled && (
                  // A SIBLING of the button, not a child — aria-describedby resolves an id
                  // anywhere in the document, and keeping this OUTSIDE the
                  // button matters: the accessible-NAME computation for a
                  // button recurses into its own subtree, so a copy of
                  // the reason text living INSIDE it would get appended to
                  // the item's name (measured: "Reset credential Reset
                  // credential" when disabledReason falls back to the
                  // label) — silently breaking every name-based query AND
                  // muddling what a screen reader announces as the item's
                  // NAME versus its DESCRIPTION.
                  <span id={`${reasonIdBase}-reason-${i}`} className="sr-only">
                    {item.disabledReason ?? item.label}
                  </span>
                )}
              </div>
            ))}
          </div>,
          document.body
        )}
    </div>
  );
}
