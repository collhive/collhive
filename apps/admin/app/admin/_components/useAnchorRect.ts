"use client";

import { type RefObject, useLayoutEffect, useState } from "react";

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
