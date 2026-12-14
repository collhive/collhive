import { type RefObject, useLayoutEffect } from "react";

/**
 * Grow a textarea with its text. Re-measures on every change of
 * `value` - typed or filled in by code - and when the field's width changes
 * (the text re-wraps). The CSS `maxHeight` is the cap; past it the field
 * scrolls. An empty field is left at its `rows` height whatever its placeholder
 * holds, so a long ghost suggestion never opens it. When the thread above was
 * scrolled to its end, it stays there while the field takes height from it.
 */
export function useAutoGrowTextarea(
  ref: RefObject<HTMLTextAreaElement | null>,
  value: string,
  scrollerRef: RefObject<HTMLElement | null>
): void {
  // biome-ignore lint/correctness/useExhaustiveDependencies: refs are stable; `value` is the trigger
  useLayoutEffect(() => {
    const el = ref.current;
    if (el === null) return;

    function measure(field: HTMLTextAreaElement) {
      const scroller = scrollerRef.current;
      const pinned =
        scroller !== null &&
        scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight <= 4;
      const caretScroll = field.scrollTop;
      if (field.value === "") {
        field.style.height = "";
      } else {
        field.style.height = "auto";
        const border = field.offsetHeight - field.clientHeight;
        field.style.height = `${field.scrollHeight + border}px`;
        // Resetting the height lets the browser drop the scroll position: put it
        // back, or at the end when the caret is there (typing past the cap).
        const caretAtEnd =
          document.activeElement === field && field.selectionEnd === field.value.length;
        field.scrollTop = caretAtEnd ? field.scrollHeight : caretScroll;
      }
      if (pinned && scroller !== null) scroller.scrollTop = scroller.scrollHeight;
    }

    measure(el);
    if (typeof ResizeObserver === "undefined") return;
    // Only a change of width re-wraps the text; watching the height too would
    // answer our own change.
    let width = el.clientWidth;
    const observer = new ResizeObserver(() => {
      const next = el.clientWidth;
      if (next === width) return;
      width = next;
      measure(el);
    });
    observer.observe(el);
    return () => observer.disconnect();
  }, [value]);
}
