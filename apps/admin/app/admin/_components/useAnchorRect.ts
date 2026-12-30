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
 * Calls `onClose` when a scroll (page, table frame, any scrolling ancestor, caught on
 * `window` in the capture phase) has moved the anchor away from where it was when the
 * popover opened, so a `fixed` popover never floats loose from its anchor. A scroll inside
 * the popover, or one that leaves the anchor where it was (the browser scrolling a freshly
 * focused control into view), does not close it.
 */
export function useCloseOnAnchorScroll(
  anchorRef: RefObject<HTMLElement | null>,
  popoverRef: RefObject<HTMLElement | null>,
  active: boolean,
  onClose: () => void
): void {
  const closeRef = useRef(onClose);
  closeRef.current = onClose;
  useEffect(() => {
    if (!active) return;
    const start = anchorRef.current?.getBoundingClientRect();
    function onScroll(e: Event) {
      if (e.target instanceof Node && popoverRef.current?.contains(e.target)) return;
      const now = anchorRef.current?.getBoundingClientRect();
      if (
        !start ||
        !now ||
        Math.abs(now.top - start.top) > 1 ||
        Math.abs(now.left - start.left) > 1
      ) {
        closeRef.current();
      }
    }
    window.addEventListener("scroll", onScroll, { capture: true });
    return () => window.removeEventListener("scroll", onScroll, { capture: true });
  }, [anchorRef, popoverRef, active]);
}
