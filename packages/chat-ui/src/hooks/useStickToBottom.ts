import { useCallback, useEffect, useLayoutEffect, useRef } from "react";

/** Within this many px of the end counts as "at the bottom". */
export const BOTTOM_SLACK_PX = 4;
/** A send older than this never claims a later content change (a refused send). */
const SEND_CLAIM_MS = 1000;
/** Longest a smooth jump may run before the thread snaps to the end. */
const SMOOTH_MAX_MS = 800;
/** A scroll up counts as the reader's only this soon after wheel/key input. */
const INTENT_MS = 300;
/** Touch momentum keeps scrolling after the finger lifts. */
const TOUCH_INTENT_MS = 1500;

function prefersReducedMotion(): boolean {
  try {
    return window.matchMedia?.("(prefers-reduced-motion: reduce)").matches === true;
  } catch {
    return false;
  }
}

/**
 * Stick-to-bottom model for the chat thread scroller.
 *
 * - Pinned means "at the end": it starts true, follows the scroller's own
 *   scroll events (never a programmatic move), and while it holds, every
 *   change of `turns` and every growth of the content (a ResizeObserver on
 *   the wrapper: images, Markdown, a trace panel) moves the end into view
 *   instantly, never smoothly per chunk.
 * - Scrolled up means nothing moves the reader. Scrolling back to the end
 *   pins again.
 * - Opening a conversation snaps (no animation) and pins; the caller runs
 *   `openConversation` from a layout effect so the first painted frame is
 *   already at the end.
 * - The one smooth jump is after the user's own send (`markSend`), instant
 *   under prefers-reduced-motion.
 * - `leave` / `restore` bracket a screen shown over the (still mounted)
 *   conversation: back keeps the position, or the end if it was pinned.
 */
export function useStickToBottom(turns: readonly { id: string }[]) {
  const threadRef = useRef<HTMLDivElement>(null);
  const pinnedRef = useRef(true);
  const smoothingRef = useRef(false);
  const smoothTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const sendAtRef = useRef<number | null>(null);
  const savedTopRef = useRef(0);
  // The scrollTop we last saw or set: a scroll event reads as the reader going UP
  // only when it is below this (growth never changes scrollTop).
  const lastTopRef = useRef(0);
  // The scroller's size when last seen: a layout shift changes it, while moving
  // focus or scrolling an element into view never does.
  const lastHeightRef = useRef(0);
  const lastClientRef = useRef(0);
  // Until when an upward scroll counts as the reader's (their input, not scroll
  // anchoring or a layout shift); Infinity while a pointer is held (a scrollbar drag).
  const intentUntilRef = useRef(0);
  const lastTurnIdRef = useRef<string | undefined>(turns[turns.length - 1]?.id);
  const observerRef = useRef<ResizeObserver | null>(null);

  const snap = useCallback(() => {
    const el = threadRef.current;
    if (!el) return;
    el.scrollTop = el.scrollHeight;
    lastTopRef.current = el.scrollTop;
    lastHeightRef.current = el.scrollHeight;
    lastClientRef.current = el.clientHeight;
  }, []);

  const endSmoothing = useCallback(() => {
    smoothingRef.current = false;
    if (smoothTimerRef.current !== null) clearTimeout(smoothTimerRef.current);
    smoothTimerRef.current = null;
    if (pinnedRef.current) snap();
  }, [snap]);

  const follow = useCallback(() => {
    if (pinnedRef.current && !smoothingRef.current) snap();
  }, [snap]);

  const smoothJump = useCallback(() => {
    const el = threadRef.current;
    pinnedRef.current = true;
    if (!el) return;
    if (prefersReducedMotion() || typeof el.scrollTo !== "function") {
      snap();
      return;
    }
    smoothingRef.current = true;
    lastTopRef.current = el.scrollTop;
    el.scrollTo({ top: el.scrollHeight, behavior: "smooth" });
    if (smoothTimerRef.current !== null) clearTimeout(smoothTimerRef.current);
    smoothTimerRef.current = setTimeout(endSmoothing, SMOOTH_MAX_MS);
  }, [snap, endSmoothing]);

  useLayoutEffect(() => {
    const lastId = turns[turns.length - 1]?.id;
    const newTurn = lastId !== undefined && lastId !== lastTurnIdRef.current;
    lastTurnIdRef.current = lastId;
    const sentAt = sendAtRef.current;
    // A send claims only the new turn it produced; one the engine refused
    // produces none and must not move a reader.
    if (sentAt !== null && newTurn) {
      sendAtRef.current = null;
      if (Date.now() - sentAt <= SEND_CLAIM_MS) {
        smoothJump();
        return;
      }
    }
    follow();
  }, [turns, smoothJump, follow]);

  useEffect(
    () => () => {
      if (smoothTimerRef.current !== null) clearTimeout(smoothTimerRef.current);
      observerRef.current?.disconnect();
    },
    []
  );

  /** Ref for the content wrapper inside the scroller; its growth is followed while pinned. */
  const contentRef = useCallback(
    (el: HTMLElement | null) => {
      observerRef.current?.disconnect();
      observerRef.current = null;
      if (!el || typeof ResizeObserver === "undefined") return;
      const observer = new ResizeObserver(follow);
      observer.observe(el);
      // The scroller shrinking (a banner or attachment row appearing) moves the end too.
      if (el.parentElement) observer.observe(el.parentElement);
      observerRef.current = observer;
    },
    [follow]
  );

  const stampIntent = useCallback((ms: number) => {
    intentUntilRef.current = Date.now() + ms;
  }, []);

  const onScroll = useCallback(() => {
    const el = threadRef.current;
    if (!el) return;
    const top = el.scrollTop;
    const movedUp = top < lastTopRef.current;
    lastTopRef.current = top;
    const atBottom = el.scrollHeight - top - el.clientHeight <= BOTTOM_SLACK_PX;
    const sameSize =
      el.scrollHeight === lastHeightRef.current && el.clientHeight === lastClientRef.current;
    lastHeightRef.current = el.scrollHeight;
    lastClientRef.current = el.clientHeight;
    // An upward move is the reader's when input just happened (a trackpad can move
    // 1 px) or when nothing resized: scroll anchoring and layout shifts always change
    // the size, while Tab, focus(), scrollIntoView() and find-in-page never do.
    const byReader = movedUp && !atBottom && (Date.now() < intentUntilRef.current || sameSize);
    if (smoothingRef.current) {
      if (byReader) {
        // The reader scrolled during our animation: theirs wins.
        smoothingRef.current = false;
        if (smoothTimerRef.current !== null) clearTimeout(smoothTimerRef.current);
        smoothTimerRef.current = null;
        pinnedRef.current = false;
      } else if (atBottom) endSmoothing();
      return;
    }
    if (atBottom) pinnedRef.current = true;
    else if (byReader) pinnedRef.current = false;
    else if (pinnedRef.current) snap(); // the content moved under a pinned reader
  }, [endSmoothing, snap]);

  /** Wheel on the scroller: only an upward turn is intent. */
  const onWheel = useCallback(
    (e: { deltaY: number }) => {
      if (e.deltaY < 0) stampIntent(INTENT_MS);
    },
    [stampIntent]
  );
  const onTouchMove = useCallback(() => stampIntent(TOUCH_INTENT_MS), [stampIntent]);
  /** A pointer pressed on the scroller (a scrollbar drag) is intent until it is released. */
  const onPointerDown = useCallback(() => {
    intentUntilRef.current = Number.POSITIVE_INFINITY;
  }, []);

  // Keys scroll the thread whichever element has focus, and a pointer is released
  // anywhere: both are listened for on the document.
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      const up =
        e.key === "PageUp" ||
        e.key === "ArrowUp" ||
        e.key === "Home" ||
        (e.key === " " && e.shiftKey);
      if (up) stampIntent(INTENT_MS);
    };
    const onRelease = () => {
      if (intentUntilRef.current === Number.POSITIVE_INFINITY) stampIntent(INTENT_MS);
    };
    document.addEventListener("keydown", onKey);
    document.addEventListener("pointerup", onRelease);
    document.addEventListener("pointercancel", onRelease);
    return () => {
      document.removeEventListener("keydown", onKey);
      document.removeEventListener("pointerup", onRelease);
      document.removeEventListener("pointercancel", onRelease);
    };
  }, [stampIntent]);

  const openConversation = useCallback(() => {
    smoothingRef.current = false;
    pinnedRef.current = true;
    // A send the engine refused must not turn this open into a smooth jump.
    sendAtRef.current = null;
    snap();
  }, [snap]);

  /**
   * Decision 2026-12-06 - move focus to `target` (a pending question
   * card) and bring it into view without the thread reading that as the reader
   * scrolling up. `focus()` and `scrollIntoView()` move `scrollTop` with no resize
   * and no input, which `onScroll` counts as the reader's own upward scroll and
   * unpins. So: focus without the browser's own scroll, scroll the card to the
   * nearest edge, record the new position as already seen (so no scroll event
   * looks like an upward move), and give back the pin the thread had - a pinned
   * thread then follows to the end as before.
   */
  const focusKeepingPin = useCallback(
    (target: HTMLElement) => {
      const el = threadRef.current;
      const wasPinned = pinnedRef.current;
      target.focus({ preventScroll: true });
      target.scrollIntoView?.({ block: "nearest" });
      if (el) {
        lastTopRef.current = el.scrollTop;
        lastHeightRef.current = el.scrollHeight;
        lastClientRef.current = el.clientHeight;
      }
      if (wasPinned) {
        pinnedRef.current = true;
        if (!smoothingRef.current) snap();
      }
    },
    [snap]
  );

  const markSend = useCallback(() => {
    sendAtRef.current = Date.now();
  }, []);

  const leave = useCallback(() => {
    savedTopRef.current = threadRef.current?.scrollTop ?? 0;
  }, []);

  const restore = useCallback(() => {
    const el = threadRef.current;
    if (!el) return;
    if (pinnedRef.current) snap();
    else {
      el.scrollTop = savedTopRef.current;
      lastTopRef.current = el.scrollTop;
    }
  }, [snap]);

  return {
    threadRef,
    contentRef,
    onScroll,
    onWheel,
    onTouchMove,
    onPointerDown,
    openConversation,
    focusKeepingPin,
    markSend,
    leave,
    restore,
  };
}
