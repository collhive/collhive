// @vitest-environment jsdom
// The thread's stick-to-bottom model. jsdom has no layout, so the
// scroller's metrics are stubbed: scrollTop is clamped to scrollHeight - clientHeight
// like a real scroller, and every assignment is recorded.
import { act, cleanup, render } from "@testing-library/react";
import { useLayoutEffect } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { useStickToBottom } from "./useStickToBottom";

type Api = ReturnType<typeof useStickToBottom>;

let metrics: { scrollHeight: number; clientHeight: number; top: number };
let assignments: number[];
let roCallbacks: Array<() => void>;
let scrollToCalls: ScrollToOptions[];
let reduced = false;
let observed: Element[];

class FakeResizeObserver {
  constructor(cb: () => void) {
    roCallbacks.push(cb);
  }
  observe(el: Element) {
    observed.push(el);
  }
  disconnect() {}
}

function stub(el: HTMLElement) {
  Object.defineProperty(el, "scrollHeight", {
    configurable: true,
    get: () => metrics.scrollHeight,
  });
  Object.defineProperty(el, "clientHeight", {
    configurable: true,
    get: () => metrics.clientHeight,
  });
  Object.defineProperty(el, "scrollTop", {
    configurable: true,
    get: () => metrics.top,
    set: (v: number) => {
      assignments.push(v);
      metrics.top = Math.max(0, Math.min(v, metrics.scrollHeight - metrics.clientHeight));
    },
  });
  (el as unknown as { scrollTo: (o: ScrollToOptions) => void }).scrollTo = (o) => {
    scrollToCalls.push(o);
  };
}

let api: Api;
type T = { id: string };
const t = (...ids: string[]): T[] => ids.map((id) => ({ id }));

function Harness({ turns, onMount }: { turns: T[]; onMount?: (a: Api) => void }) {
  const stick = useStickToBottom(turns);
  api = stick;
  // Stub before the hook's own layout effect reads the scroller on first mount.
  useLayoutEffect(() => {
    onMount?.(stick);
  }, [onMount, stick]);
  return (
    <div
      data-testid="thread"
      ref={(el) => {
        if (el && !(stick.threadRef as { current: HTMLDivElement | null }).current) stub(el);
        (stick.threadRef as { current: HTMLDivElement | null }).current = el;
      }}
      onScroll={stick.onScroll}
      onWheel={stick.onWheel}
    >
      <div ref={stick.contentRef} />
    </div>
  );
}

function setup(turns: T[] = []) {
  const utils = render(<Harness turns={turns} />);
  return {
    thread: utils.getByTestId("thread"),
    rerender: (next: T[]) => utils.rerender(<Harness turns={next} />),
  };
}

/** A scroll event with no input behind it (scroll anchoring, a layout shift, a clamp). */
function rawScrollTo(thread: HTMLElement, top: number, resized = false) {
  // A layout shift (what scroll anchoring reacts to) changes the scroller's size.
  if (resized) metrics.scrollHeight += 40;
  metrics.top = top;
  act(() => {
    thread.dispatchEvent(new Event("scroll"));
  });
}

/** The reader scrolls to `top`: a wheel turn when going up, then the browser moves it and fires scroll. */
function userScrollTo(thread: HTMLElement, top: number) {
  if (top < metrics.top) {
    act(() => {
      thread.dispatchEvent(new WheelEvent("wheel", { deltaY: -100, bubbles: true }));
    });
  }
  rawScrollTo(thread, top);
}

/** Content grows by `by` px (what a ResizeObserver reports). */
function grow(by: number) {
  metrics.scrollHeight += by;
  act(() => {
    for (const cb of roCallbacks) cb();
  });
}

const atEnd = () => metrics.scrollHeight - metrics.clientHeight;

beforeEach(() => {
  metrics = { scrollHeight: 5000, clientHeight: 500, top: 0 };
  assignments = [];
  roCallbacks = [];
  observed = [];
  scrollToCalls = [];
  reduced = false;
  vi.stubGlobal("ResizeObserver", FakeResizeObserver);
  vi.stubGlobal("matchMedia", () => ({ matches: reduced }));
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

describe("useStickToBottom", () => {
  it("opening a conversation is at the end at once, instantly (no smooth scroll)", () => {
    const { thread } = setup();
    act(() => api.openConversation());
    expect(metrics.top).toBe(atEnd());
    expect(scrollToCalls).toEqual([]);
    expect(thread).toBeTruthy();
  });

  it("follows turns in the layout phase, before paint (a useEffect would be too late)", () => {
    // The content's height is a function of turns, as in the real thread.
    const seen: number[] = [];
    function Probe({ turns }: { turns: T[] }) {
      const stick = useStickToBottom(turns);
      metrics.scrollHeight = 500 + turns.length * 200;
      // Declared after the hook, so it runs right after the hook's own layout effect.
      // biome-ignore lint/correctness/useExhaustiveDependencies: re-runs on every commit of turns, which drives the metrics
      useLayoutEffect(() => {
        seen.push(metrics.top);
      }, [turns]);
      return (
        <div
          ref={(el) => {
            if (el && !(stick.threadRef as { current: HTMLDivElement | null }).current) stub(el);
            (stick.threadRef as { current: HTMLDivElement | null }).current = el;
          }}
        />
      );
    }
    const { rerender } = render(<Probe turns={t("a")} />);
    rerender(<Probe turns={t("a", "b", "c")} />);
    // After each commit's layout phase the scroller is already at that commit's end.
    expect(seen).toEqual([700 - 500, 1100 - 500]);
  });

  it("keeps the end in view while pinned as chunks arrive and the content grows", () => {
    const { rerender } = setup(t("a"));
    act(() => api.openConversation());
    metrics.scrollHeight += 120;
    rerender(t("a", "b"));
    expect(metrics.top).toBe(atEnd());
    grow(300);
    expect(metrics.top).toBe(atEnd());
    expect(scrollToCalls).toEqual([]);
  });

  it("does not move a reader who scrolled up, however much arrives", () => {
    const { thread, rerender } = setup(t("a"));
    act(() => api.openConversation());
    userScrollTo(thread, 1200);
    assignments = [];
    metrics.scrollHeight += 200;
    rerender(t("a", "b"));
    grow(400);
    expect(metrics.top).toBe(1200);
    expect(assignments).toEqual([]);
  });

  it("scrolling back to the bottom pins again", () => {
    const { thread, rerender } = setup(t("a"));
    act(() => api.openConversation());
    userScrollTo(thread, 1200);
    userScrollTo(thread, atEnd() - 3);
    metrics.scrollHeight += 200;
    rerender(t("a", "b"));
    expect(metrics.top).toBe(atEnd());
  });

  it("switching conversation goes to the end even from a scrolled-up position", () => {
    const { thread } = setup(t("a"));
    act(() => api.openConversation());
    userScrollTo(thread, 800);
    metrics.scrollHeight = 9000;
    act(() => api.openConversation());
    expect(metrics.top).toBe(9000 - 500);
  });

  it("a send makes one smooth jump to the end, even from scrolled up", () => {
    vi.useFakeTimers();
    const { thread, rerender } = setup(t("a"));
    act(() => api.openConversation());
    userScrollTo(thread, 800);
    act(() => api.markSend());
    rerender(t("a", "me"));
    expect(scrollToCalls).toEqual([{ top: 5000, behavior: "smooth" }]);
    // The animation's own scroll events do not unpin.
    userScrollTo(thread, 2000);
    userScrollTo(thread, atEnd());
    metrics.scrollHeight += 100;
    rerender(t("a", "me", "chunk"));
    expect(metrics.top).toBe(atEnd());
    expect(scrollToCalls).toHaveLength(1);
  });

  it("the smooth jump is instant under prefers-reduced-motion", () => {
    reduced = true;
    const { rerender } = setup(t("a"));
    act(() => api.markSend());
    rerender(t("a", "me"));
    expect(scrollToCalls).toEqual([]);
    expect(metrics.top).toBe(atEnd());
  });

  it("a send that never produced content does not claim a much later change", () => {
    vi.useFakeTimers();
    const { thread, rerender } = setup(t("a"));
    act(() => api.openConversation());
    userScrollTo(thread, 800);
    act(() => api.markSend());
    vi.advanceTimersByTime(5000);
    rerender(t("a", "late"));
    expect(scrollToCalls).toEqual([]);
    expect(metrics.top).toBe(800);
  });

  it("Back to chat keeps the scrolled-up position, and the end when it was at the end", () => {
    const { thread } = setup(t("a"));
    act(() => api.openConversation());
    userScrollTo(thread, 700);
    act(() => api.leave());
    metrics.top = 0; // a hidden layout may reset it
    act(() => api.restore());
    expect(metrics.top).toBe(700);

    userScrollTo(thread, atEnd());
    act(() => api.leave());
    metrics.scrollHeight += 600; // grew while the screen was open
    act(() => api.restore());
    expect(metrics.top).toBe(atEnd());
  });

  it("content that grows between the open snap and its scroll event keeps the thread pinned", () => {
    const { thread, rerender } = setup(t("a"));
    act(() => api.openConversation()); // top = end of 5000
    metrics.scrollHeight += 1000; // images decode before the scroll event is dispatched
    userScrollTo(thread, metrics.top); // the event for the snap: top unchanged, now 1000 from the end
    expect(metrics.top).toBe(atEnd()); // snapped again, not unpinned
    grow(500);
    expect(metrics.top).toBe(atEnd());
    metrics.scrollHeight += 100;
    rerender(t("a", "b"));
    expect(metrics.top).toBe(atEnd());
  });

  it("a send the engine refused does not move a reader who scrolled up", () => {
    vi.useFakeTimers();
    const { thread, rerender } = setup(t("a"));
    act(() => api.openConversation());
    userScrollTo(thread, 800);
    act(() => api.markSend()); // Enter pressed, nothing sent
    vi.advanceTimersByTime(200);
    metrics.scrollHeight += 100;
    rerender(t("a")); // a streamed chunk: a new array, the same last turn
    expect(scrollToCalls).toEqual([]);
    expect(metrics.top).toBe(800);
  });

  it("scrolling up during the smooth jump (keys the scroller never saw) wins and unpins", () => {
    vi.useFakeTimers();
    const { thread, rerender } = setup(t("a"));
    act(() => api.openConversation());
    userScrollTo(thread, 800);
    act(() => api.markSend());
    rerender(t("a", "me"));
    expect(scrollToCalls).toHaveLength(1);
    userScrollTo(thread, 2000); // the animation going down
    act(() => {
      document.dispatchEvent(new KeyboardEvent("keydown", { key: "PageUp" })); // focus is on the body
    });
    rawScrollTo(thread, 1500); // PageUp
    vi.advanceTimersByTime(2000); // the old timer must not snap back
    expect(metrics.top).toBe(1500);
    metrics.scrollHeight += 100;
    rerender(t("a", "me", "x"));
    expect(metrics.top).toBe(1500);
  });

  /** A card element whose scrollIntoView moves the scroller to `top` (its scroll event comes later, like a browser's). */
  function card(top: number) {
    const el = document.createElement("div");
    el.tabIndex = -1;
    document.body.appendChild(el);
    el.scrollIntoView = () => {
      metrics.top = top;
    };
    return el;
  }

  it("focusing a card while pinned during a smooth jump (snap skipped) does not unpin", () => {
    vi.useFakeTimers();
    const { thread, rerender } = setup(t("a"));
    act(() => api.openConversation());
    act(() => api.markSend());
    rerender(t("a", "me"));
    expect(scrollToCalls).toHaveLength(1); // the smooth jump is running
    const target = card(2000);
    act(() => api.focusKeepingPin(target));
    expect(document.activeElement).toBe(target);
    act(() => {
      thread.dispatchEvent(new Event("scroll")); // the browser's scroll event for the card's move
    });
    vi.advanceTimersByTime(2000); // the jump ends: a pinned thread is at the end
    expect(metrics.top).toBe(atEnd());
    target.remove();
  });

  it("focusing a card leaves a reader who had scrolled up unpinned", () => {
    const { thread } = setup(t("a"));
    act(() => api.openConversation());
    userScrollTo(thread, 1000);
    const target = card(600);
    act(() => api.focusKeepingPin(target));
    act(() => {
      thread.dispatchEvent(new Event("scroll"));
    });
    expect(metrics.top).toBe(600); // moved to the card, not to the end
    grow(300);
    expect(metrics.top).toBe(600); // and not following the content
    target.remove();
  });

  it("follows when the scroller itself shrinks (a banner appears) while pinned", () => {
    const { thread } = setup(t("a"));
    expect(observed).toContain(thread); // the scroller, not only its content
    act(() => api.openConversation());
    metrics.clientHeight -= 80; // the end moved 80 px further down
    act(() => {
      for (const cb of roCallbacks) cb();
    });
    expect(metrics.top).toBe(atEnd());
  });

  it("scrolling up 1 px at a time (a precision trackpad) unpins and holds the position", () => {
    const { thread } = setup(t("a"));
    act(() => api.openConversation());
    for (let i = 1; i <= 30; i++) userScrollTo(thread, atEnd() - i);
    expect(metrics.top).toBe(atEnd() - 30);
    metrics.scrollHeight += 100;
    grow(0);
    expect(metrics.top).toBe(atEnd() - 130);
  });

  it("a scrollTop decrease with no input behind it (scroll anchoring) re-snaps a pinned thread", () => {
    const { thread } = setup(t("a"));
    act(() => api.openConversation());
    rawScrollTo(thread, atEnd() - 60, true);
    expect(metrics.top).toBe(atEnd());
    metrics.scrollHeight += 100;
    grow(0);
    expect(metrics.top).toBe(atEnd());
  });

  it("an upward move long after the input is not the reader's", () => {
    vi.useFakeTimers();
    const { thread } = setup(t("a"));
    act(() => api.openConversation());
    act(() => {
      thread.dispatchEvent(new WheelEvent("wheel", { deltaY: -100, bubbles: true }));
    });
    vi.advanceTimersByTime(1000);
    rawScrollTo(thread, atEnd() - 80, true);
    expect(metrics.top).toBe(atEnd());
  });

  it("a downward wheel is not intent", () => {
    const { thread } = setup(t("a"));
    act(() => api.openConversation());
    act(() => {
      thread.dispatchEvent(new WheelEvent("wheel", { deltaY: 100, bubbles: true }));
    });
    rawScrollTo(thread, atEnd() - 80, true);
    expect(metrics.top).toBe(atEnd());
  });

  it("an upward move with no input but no resize either (Tab, focus, scrollIntoView, find) unpins", () => {
    const { thread, rerender } = setup(t("a"));
    act(() => api.openConversation());
    rawScrollTo(thread, atEnd() - 900); // the browser brought an earlier element into view
    expect(metrics.top).toBe(atEnd() - 900);
    metrics.scrollHeight += 100;
    rerender(t("a", "b"));
    expect(metrics.top).toBe(5000 - 500 - 900); // the reader stays where focus took them
  });

  it("a refused send followed by opening another conversation does not smooth-scroll it in", () => {
    vi.useFakeTimers();
    const { rerender } = setup(t("a"));
    act(() => api.openConversation());
    act(() => api.markSend()); // Enter, refused
    vi.advanceTimersByTime(300);
    act(() => api.openConversation());
    metrics.scrollHeight = 9000;
    rerender(t("x", "y")); // the other conversation's turns arrive
    expect(scrollToCalls).toEqual([]);
    expect(metrics.top).toBe(9000 - 500);
  });
});
