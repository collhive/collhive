/**
 * Sociable tests for AuthProvider — verifies `ready` flag and token lifecycle.
 *
 * External seam mocked: localStorage (jsdom resets between tests).
 * next/navigation is NOT needed here.
 *
 * Note on React 19 + @testing-library/react: effects are flushed synchronously
 * during render(), so `ready` is already `true` by the time the first assertion
 * runs. Tests assert the post-mount observable state.
 */
import { act, renderHook } from "@testing-library/react";
import type { ReactNode } from "react";
import { beforeEach, describe, expect, it } from "vitest";
import { AuthProvider, useAuth } from "./auth";

function wrapper({ children }: { children: ReactNode }) {
  return <AuthProvider>{children}</AuthProvider>;
}

describe("AuthProvider — ready flag", () => {
  beforeEach(() => {
    localStorage.clear();
  });

  it("is ready=true and token=null after mount with no stored token", async () => {
    const { result } = renderHook(() => useAuth(), { wrapper });
    await act(async () => {});
    expect(result.current.ready).toBe(true);
    expect(result.current.token).toBeNull();
  });

  it("is ready=true and token reflects a stored token after mount", async () => {
    localStorage.setItem("collhive_token", "my-token");
    const { result } = renderHook(() => useAuth(), { wrapper });
    await act(async () => {});
    expect(result.current.ready).toBe(true);
    expect(result.current.token).toBe("my-token");
  });

  it("setToken persists to localStorage and updates state", async () => {
    const { result } = renderHook(() => useAuth(), { wrapper });
    await act(async () => {});
    act(() => {
      result.current.setToken("new-token");
    });
    expect(result.current.token).toBe("new-token");
    expect(localStorage.getItem("collhive_token")).toBe("new-token");
    expect(result.current.ready).toBe(true);
  });

  it("clearToken removes from localStorage and sets token to null", async () => {
    localStorage.setItem("collhive_token", "some-token");
    const { result } = renderHook(() => useAuth(), { wrapper });
    await act(async () => {});
    act(() => {
      result.current.clearToken();
    });
    expect(result.current.token).toBeNull();
    expect(localStorage.getItem("collhive_token")).toBeNull();
    expect(result.current.ready).toBe(true);
  });

  it("ready stays true across setToken/clearToken calls", async () => {
    const { result } = renderHook(() => useAuth(), { wrapper });
    await act(async () => {});
    act(() => {
      result.current.setToken("tok");
    });
    expect(result.current.ready).toBe(true);
    act(() => {
      result.current.clearToken();
    });
    expect(result.current.ready).toBe(true);
  });
});

// getToken(): the single authoritative, synchronous
// source useClient() reads a request's token from — must always agree with
// `token` (the reactive state), and must update in the SAME call as
// setToken/clearToken, never lagging a render behind.
describe("AuthProvider — getToken()", () => {
  beforeEach(() => {
    localStorage.clear();
  });

  it("returns null after mount with no stored token", async () => {
    const { result } = renderHook(() => useAuth(), { wrapper });
    await act(async () => {});
    expect(result.current.getToken()).toBeNull();
  });

  it("reflects a stored token immediately after mount, in agreement with `token`", async () => {
    localStorage.setItem("collhive_token", "my-token");
    const { result } = renderHook(() => useAuth(), { wrapper });
    await act(async () => {});
    expect(result.current.getToken()).toBe("my-token");
    expect(result.current.getToken()).toBe(result.current.token);
  });

  it("updates synchronously when setToken is called, before any re-render is observed", async () => {
    const { result } = renderHook(() => useAuth(), { wrapper });
    await act(async () => {});
    act(() => {
      result.current.setToken("new-token");
    });
    expect(result.current.getToken()).toBe("new-token");
  });

  it("returns null immediately after clearToken is called", async () => {
    localStorage.setItem("collhive_token", "some-token");
    const { result } = renderHook(() => useAuth(), { wrapper });
    await act(async () => {});
    act(() => {
      result.current.clearToken();
    });
    expect(result.current.getToken()).toBeNull();
  });

  it("is a stable function identity across renders (so a memoized consumer never needs to recompute on it)", async () => {
    const { result, rerender } = renderHook(() => useAuth(), { wrapper });
    await act(async () => {});
    const first = result.current.getToken;
    act(() => {
      result.current.setToken("tok");
    });
    rerender();
    expect(result.current.getToken).toBe(first);
  });
});
