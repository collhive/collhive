import { act, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { useFrameThrottledText } from "./useFrameThrottledText";

let frames: Map<number, FrameRequestCallback>;
let nextId: number;

beforeEach(() => {
  frames = new Map();
  nextId = 1;
  vi.stubGlobal("requestAnimationFrame", (cb: FrameRequestCallback) => {
    frames.set(nextId, cb);
    return nextId++;
  });
  vi.stubGlobal("cancelAnimationFrame", (id: number) => {
    frames.delete(id);
  });
});
afterEach(() => vi.unstubAllGlobals());

function runFrame() {
  act(() => {
    const [[id, cb]] = [...frames];
    frames.delete(id);
    cb(0);
  });
}

describe("useFrameThrottledText", () => {
  it("is the text itself, with no frame at all, when not active", () => {
    const { result, rerender } = renderHook(({ t }) => useFrameThrottledText(t, false), {
      initialProps: { t: "a" },
    });
    rerender({ t: "ab" });
    expect(result.current).toBe("ab");
    expect(frames.size).toBe(0);
  });

  it("schedules nothing on mount, and one frame for any number of chunks", () => {
    const { result, rerender } = renderHook(({ t }) => useFrameThrottledText(t, true), {
      initialProps: { t: "a" },
    });
    expect(frames.size).toBe(0);
    rerender({ t: "ab" });
    rerender({ t: "abc" });
    rerender({ t: "abcd" });
    expect(frames.size).toBe(1);
    expect(result.current).toBe("a");
    runFrame();
    expect(result.current).toBe("abcd");
    expect(frames.size).toBe(0);
  });

  it("shows the first text at once, with no frame", () => {
    const { result, rerender } = renderHook(({ t }) => useFrameThrottledText(t, true), {
      initialProps: { t: "" },
    });
    rerender({ t: "Here" });
    expect(result.current).toBe("Here");
    expect(frames.size).toBe(0);
  });

  it("shows the final text at once when the stream ends, and drops the pending frame", () => {
    const { result, rerender } = renderHook(({ t, active }) => useFrameThrottledText(t, active), {
      initialProps: { t: "a", active: true },
    });
    rerender({ t: "abc", active: true });
    expect(result.current).toBe("a");
    rerender({ t: "abcd", active: false });
    expect(result.current).toBe("abcd");
    expect(frames.size).toBe(0);
  });

  it("with a minimum interval, waits that long after the last change", () => {
    vi.useFakeTimers();
    try {
      const { result, rerender } = renderHook(({ t }) => useFrameThrottledText(t, true, 250), {
        initialProps: { t: "a" },
      });
      rerender({ t: "ab" }); // first change right after mount: lastChange was just set
      expect(result.current).toBe("a");
      act(() => {
        vi.advanceTimersByTime(260);
      });
      expect(result.current).toBe("ab");
    } finally {
      vi.useRealTimers();
    }
  });

  it("cancels a pending frame on unmount", () => {
    const { rerender, unmount } = renderHook(({ t }) => useFrameThrottledText(t, true), {
      initialProps: { t: "a" },
    });
    rerender({ t: "ab" });
    expect(frames.size).toBe(1);
    unmount();
    expect(frames.size).toBe(0);
  });
});
