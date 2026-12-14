/**
 * Tests for the PlatformAdapter context — PlatformAdapterProvider + useAdapter hook.
 *
 * Verifies that:
 * - useAdapter() reads the provided adapter from context.
 * - useAdapter() throws when called outside the provider.
 *
 * The local_dispatch_request → onLocalDispatch → local_dispatch_result round-trip
 * through the real useChatEngine hook is covered sociably in useChatEngine.test.tsx.
 */
import { renderHook } from "@testing-library/react";
import type { ReactNode } from "react";
import { describe, expect, it, vi } from "vitest";
import type { PlatformAdapter } from "./adapter";
import { PlatformAdapterProvider, useAdapter } from "./adapter";

/** Build a minimal real adapter object (not a vi.fn() proxy). */
function makeAdapter(overrides: Partial<PlatformAdapter> = {}): PlatformAdapter {
  return {
    getAuthToken: () => Promise.resolve(null),
    onAuthChange: (_cb) => () => {},
    openOAuthPopup: (_url) => Promise.resolve({ closed: true as const, success: true }),
    getDeclinedConsents: () => Promise.resolve({}),
    setDeclinedConsent: () => Promise.resolve(),
    clearDeclinedConsent: () => Promise.resolve(),
    getWorkspaceUrl: () => "http://localhost:8000",
    ...overrides,
  };
}

describe("useAdapter", () => {
  it("returns the adapter provided via PlatformAdapterProvider", () => {
    const adapter = makeAdapter();
    const { result } = renderHook(() => useAdapter(), {
      wrapper: ({ children }: { children: ReactNode }) => (
        <PlatformAdapterProvider adapter={adapter}>{children}</PlatformAdapterProvider>
      ),
    });
    expect(result.current).toBe(adapter);
  });

  it("throws when called outside of PlatformAdapterProvider", () => {
    // Silence the expected React error boundary console output.
    const consoleError = vi.spyOn(console, "error").mockImplementation(() => {});
    expect(() => renderHook(() => useAdapter())).toThrow(
      "useAdapter() must be inside <PlatformAdapterProvider>"
    );
    consoleError.mockRestore();
  });

  it("web/mobile adapter (no onLocalDispatch) is a valid PlatformAdapter", () => {
    const adapter = makeAdapter();
    const { result } = renderHook(() => useAdapter(), {
      wrapper: ({ children }: { children: ReactNode }) => (
        <PlatformAdapterProvider adapter={adapter}>{children}</PlatformAdapterProvider>
      ),
    });
    // onLocalDispatch is intentionally absent on web/mobile — verify the adapter is accepted
    // and the absence is the default state for non-Electron platforms.
    expect(result.current.onLocalDispatch).toBeUndefined();
    // The required methods are present
    expect(typeof result.current.getAuthToken).toBe("function");
    expect(typeof result.current.openOAuthPopup).toBe("function");
  });

  it("Electron adapter (with onLocalDispatch) is accepted by PlatformAdapterProvider", () => {
    const onLocalDispatch = () => Promise.resolve({ ok: true as const, result: null });
    const adapter = makeAdapter({ onLocalDispatch });
    const { result } = renderHook(() => useAdapter(), {
      wrapper: ({ children }: { children: ReactNode }) => (
        <PlatformAdapterProvider adapter={adapter}>{children}</PlatformAdapterProvider>
      ),
    });
    expect(result.current.onLocalDispatch).toBeDefined();
    // The dispatch function is the same real function — not a stub
    expect(result.current.onLocalDispatch).toBe(onLocalDispatch);
  });

  it("adapter context is replaced when the provider value changes", () => {
    const adapterA = makeAdapter({ getWorkspaceUrl: () => "http://a.example.com" });
    const adapterB = makeAdapter({ getWorkspaceUrl: () => "http://b.example.com" });

    let activeAdapter = adapterA;
    const { result, rerender } = renderHook(() => useAdapter(), {
      wrapper: ({ children }: { children: ReactNode }) => (
        <PlatformAdapterProvider adapter={activeAdapter}>{children}</PlatformAdapterProvider>
      ),
    });

    expect(result.current.getWorkspaceUrl()).toBe("http://a.example.com");

    activeAdapter = adapterB;
    rerender();

    expect(result.current.getWorkspaceUrl()).toBe("http://b.example.com");
  });
});
