"use client";

import { type RefObject, useEffect, useLayoutEffect, useRef, useState } from "react";

/**
 * The viewport rectangle of an anchor element, re-measured while `active` on every scroll
 * (any ancestor: the capture listener sees a table frame scrolling sideways) and resize.
 * A popover that must escape a clipping ancestor (a table's scroll frame) positions
 * itself `fixed` from this rectangle instead of `absolute` inside the clipped box.
 */
export function useAnchorRect(
  anchorRef: RefObject<HTMLElement | null>,
  active: boolean
): DOMRect | null {
  const [rect, setRect] = useState<DOMRect | null>(null);
  useLayoutEffect(() => {
    if (!active) {
      setRect(null);
      return;
    }
    function measure() {
      const el = anchorRef.current;
      if (el) setRect(el.getBoundingClientRect());
    }
    measure();
    window.addEventListener("scroll", measure, true);
    window.addEventListener("resize", measure);
    return () => {
      window.removeEventListener("scroll", measure, true);
      window.removeEventListener("resize", measure);
    };
  }, [anchorRef, active]);
  return rect;
}

/**
 * Whether any part of `el` is inside the visible area of every box that clips it: the
 * window and each scrolling or clipping ancestor (`overflow` other than `visible`).
 */
export function isAnchorVisible(el: HTMLElement): boolean {
  const r = el.getBoundingClientRect();
  if (r.right < 0 || r.bottom < 0 || r.left > window.innerWidth || r.top > window.innerHeight) {
    return false;
  }
  for (let a = el.parentElement; a && a !== document.body; a = a.parentElement) {
    const cs = getComputedStyle(a);
    if (cs.overflowX === "visible" && cs.overflowY === "visible") continue;
    const b = a.getBoundingClientRect();
    if (r.right < b.left || r.left > b.right || r.bottom < b.top || r.top > b.bottom) return false;
  }
  return true;
}

/**
 * Calls `onClose` once the anchor has scrolled out of the visible area of the boxes that
 * scroll or clip it (page, table frame, any scrolling ancestor; scrolls are caught on
 * `window` in the capture phase). While any part of the anchor stays visible the popover
 * follows it (see `useAnchorRect`) and stays open: the browser scrolling a freshly focused
 * input into view, a wheel nudge or a soft keyboard do not close it.
 */
export function useCloseWhenAnchorHidden(
  anchorRef: RefObject<HTMLElement | null>,
  active: boolean,
  onClose: () => void
): void {
  const closeRef = useRef(onClose);
  closeRef.current = onClose;
  useEffect(() => {
    if (!active) return;
    function check() {
      const el = anchorRef.current;
      if (!el || !isAnchorVisible(el)) closeRef.current();
    }
    window.addEventListener("scroll", check, true);
    window.addEventListener("resize", check);
    return () => {
      window.removeEventListener("scroll", check, true);
      window.removeEventListener("resize", check);
    };
  }, [anchorRef, active]);
}
