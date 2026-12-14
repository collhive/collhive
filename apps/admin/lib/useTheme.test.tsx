/**
 * Sociable tests for useTheme — real hook, real theme.ts
 * helpers, real localStorage/DOM; only `window.matchMedia` (not
 * implemented by jsdom) is stubbed, at the transport-equivalent seam.
 */
import { act, renderHook } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { THEME_STORAGE_KEY } from "./theme";
import { useTheme } from "./useTheme";

function stubMatchMedia(initialMatches: boolean) {
  let matches = initialMatches;
  const listeners = new Set<() => void>();
  const mql = {
    get matches() {
      return matches;
    },
    addEventListener: vi.fn((_event: string, cb: () => void) => listeners.add(cb)),
    removeEventListener: vi.fn((_event: string, cb: () => void) => listeners.delete(cb)),
  };
  vi.stubGlobal(
    "matchMedia",
    vi.fn(() => mql)
  );
  return {
    setMatches(next: boolean) {
      matches = next;
      for (const cb of listeners) cb();
    },
    listenerCount: () => listeners.size,
  };
}

beforeEach(() => {
  localStorage.clear();
  document.documentElement.removeAttribute("data-theme");
  vi.unstubAllGlobals();
});

describe("useTheme", () => {
  it("defaults to system, resolved against the OS preference, when nothing is stored", () => {
    stubMatchMedia(false);
    const { result } = renderHook(() => useTheme());
    expect(result.current.theme).toBe("system");
    expect(result.current.resolvedTheme).toBe("dark");
  });

  it("restores a persisted preference on mount", () => {
    localStorage.setItem(THEME_STORAGE_KEY, "light");
    stubMatchMedia(false);
    const { result } = renderHook(() => useTheme());
    expect(result.current.theme).toBe("light");
    expect(result.current.resolvedTheme).toBe("light");
  });

  it("setTheme persists the choice and applies it to <html> immediately", () => {
    stubMatchMedia(false);
    const { result } = renderHook(() => useTheme());

    act(() => result.current.setTheme("dark"));

    expect(result.current.theme).toBe("dark");
    expect(localStorage.getItem(THEME_STORAGE_KEY)).toBe("dark");
    expect(document.documentElement.getAttribute("data-theme")).toBe("dark");
  });

  it("setTheme('light') applies immediately without a reload", () => {
    stubMatchMedia(false);
    const { result } = renderHook(() => useTheme());

    act(() => result.current.setTheme("light"));

    expect(document.documentElement.getAttribute("data-theme")).toBe("light");
    expect(result.current.resolvedTheme).toBe("light");
  });

  it("a later mount picks up the persisted preference (survives reload)", () => {
    stubMatchMedia(false);
    const first = renderHook(() => useTheme());
    act(() => first.result.current.setTheme("light"));
    first.unmount();

    const second = renderHook(() => useTheme());
    expect(second.result.current.theme).toBe("light");
  });

  it("while 'system' is active, a live OS preference change updates resolvedTheme", () => {
    const media = stubMatchMedia(false);
    const { result } = renderHook(() => useTheme());

    expect(result.current.resolvedTheme).toBe("dark");
    expect(media.listenerCount()).toBeGreaterThan(0);

    act(() => media.setMatches(true));

    expect(result.current.resolvedTheme).toBe("light");
  });

  it("does NOT move when the OS preference changes after an explicit 'dark' choice", () => {
    const media = stubMatchMedia(false);
    const { result } = renderHook(() => useTheme());

    act(() => result.current.setTheme("dark"));
    act(() => media.setMatches(true)); // OS flips to light — explicit dark must win

    expect(result.current.theme).toBe("dark");
    expect(result.current.resolvedTheme).toBe("dark");
  });

  it("removes its matchMedia listener when the preference stops being 'system'", () => {
    const media = stubMatchMedia(false);
    const { result } = renderHook(() => useTheme());
    expect(media.listenerCount()).toBe(1);

    act(() => result.current.setTheme("dark"));

    expect(media.listenerCount()).toBe(0);
  });

  it("removes its matchMedia listener on unmount", () => {
    const media = stubMatchMedia(false);
    const { unmount } = renderHook(() => useTheme());
    expect(media.listenerCount()).toBe(1);

    unmount();

    expect(media.listenerCount()).toBe(0);
  });
});
