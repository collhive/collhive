import { type RefObject, useLayoutEffect, useState } from "react";

/**
 * A textarea's placeholder wraps and, in a one-row field, shows half of a
 * second line; CSS cannot give it an ellipsis. This returns *text* cut to what
 * fits on ONE line of the field's current width (ending in an ellipsis), and
 * follows the field's size. Where nothing can be measured (no layout, no
 * canvas), the text is returned whole. Visual only: the full text is still
 * what the field fills in and what the screen-reader description says.
 */
export function useFittedPlaceholder(
  ref: RefObject<HTMLTextAreaElement | null>,
  text: string | null
): string | null {
  const [fitted, setFitted] = useState<string | null>(text);

  useLayoutEffect(() => {
    const el = ref.current;
    if (text === null || el === null) {
      setFitted(text);
      return;
    }
    function fit() {
      const field = ref.current;
      if (field === null || text === null) return;
      const style = getComputedStyle(field);
      const width =
        field.clientWidth -
        Number.parseFloat(style.paddingLeft) -
        Number.parseFloat(style.paddingRight);
      const ctx = width > 0 ? document.createElement("canvas").getContext("2d") : null;
      if (!ctx) {
        setFitted(text);
        return;
      }
      ctx.font = `${style.fontStyle} ${style.fontWeight} ${style.fontSize} ${style.fontFamily}`;
      if (ctx.measureText(text).width <= width) {
        setFitted(text);
        return;
      }
      let lo = 0;
      let hi = text.length;
      while (lo < hi) {
        const mid = Math.ceil((lo + hi) / 2);
        if (ctx.measureText(`${text.slice(0, mid).trimEnd()}…`).width <= width) lo = mid;
        else hi = mid - 1;
      }
      setFitted(`${text.slice(0, lo).trimEnd()}…`);
    }
    fit();
    if (typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(fit);
    observer.observe(el);
    return () => observer.disconnect();
  }, [ref, text]);

  return text === null ? null : fitted;
}
