const TABBABLE =
  'a[href], button:not([disabled]), input:not([disabled]):not([type="hidden"]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])';

/**
 * Moves focus to the next tabbable element after `anchor` in document order, skipping
 * anything inside `skip` (a popover portalled to the end of `body`, which would otherwise
 * make a plain Tab jump to the far end of the page). Returns false when there is none.
 */
export function focusNextTabbableAfter(anchor: HTMLElement, skip?: HTMLElement | null): boolean {
  const all = Array.from(document.querySelectorAll<HTMLElement>(TABBABLE)).filter(
    (el) =>
      !skip?.contains(el) &&
      el.tabIndex >= 0 &&
      el.getClientRects().length > 0 &&
      getComputedStyle(el).visibility !== "hidden"
  );
  const next = all.find(
    (el) => el !== anchor && anchor.compareDocumentPosition(el) & Node.DOCUMENT_POSITION_FOLLOWING
  );
  if (!next) return false;
  next.focus();
  return true;
}
