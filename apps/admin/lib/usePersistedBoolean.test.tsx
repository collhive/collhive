/**
 * Unit tests for usePersistedBoolean — the localStorage-backed boolean used by
 * the admin collapse/hide toggles. jsdom provides localStorage.
 */

import { act, renderHook } from "@testing-library/react";
import { beforeEach, describe, expect, it } from "vitest";
import { usePersistedBoolean } from "./usePersistedBoolean";

beforeEach(() => {
  localStorage.clear();
});

describe("usePersistedBoolean", () => {
  it("defaults to false when nothing is stored", () => {
    const { result } = renderHook(() => usePersistedBoolean("k"));
    expect(result.current[0]).toBe(false);
  });

  it("honours an explicit default when nothing is stored", () => {
    const { result } = renderHook(() => usePersistedBoolean("k", true));
    expect(result.current[0]).toBe(true);
  });

  it("reads a persisted '1' as true on mount", () => {
    localStorage.setItem("k", "1");
    const { result } = renderHook(() => usePersistedBoolean("k", false));
    expect(result.current[0]).toBe(true);
  });

  it("reads a persisted '0' as false on mount (overriding the default)", () => {
    localStorage.setItem("k", "0");
    const { result } = renderHook(() => usePersistedBoolean("k", true));
    expect(result.current[0]).toBe(false);
  });

  it("persists a direct set to localStorage", () => {
    const { result } = renderHook(() => usePersistedBoolean("k"));
    act(() => result.current[1](true));
    expect(result.current[0]).toBe(true);
    expect(localStorage.getItem("k")).toBe("1");
  });

  it("persists a functional updater", () => {
    localStorage.setItem("k", "1");
    const { result } = renderHook(() => usePersistedBoolean("k"));
    act(() => result.current[1]((v) => !v));
    expect(result.current[0]).toBe(false);
    expect(localStorage.getItem("k")).toBe("0");
  });

  it("re-applies the persisted value on remount", () => {
    const first = renderHook(() => usePersistedBoolean("k"));
    act(() => first.result.current[1](true));
    first.unmount();

    const second = renderHook(() => usePersistedBoolean("k"));
    expect(second.result.current[0]).toBe(true);
  });
});
