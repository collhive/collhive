/**
 * Sociable test for useAgentNavigateReload — the shared hook that reloads a
 * page's data on a same-route `navigate_to`. External seam
 * mocked: next/navigation's usePathname (real DOM CustomEvent otherwise).
 */

import { act, renderHook } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AGENT_NAVIGATE_EVENT, type AgentNavigateDetail } from "@/lib/agentEvents";
import { useAgentNavigateReload } from "./useAgentNavigateReload";

let pathname = "/admin/providers";
vi.mock("next/navigation", () => ({
  usePathname: () => pathname,
}));

function fireNavigate(route: string) {
  act(() => {
    window.dispatchEvent(
      new CustomEvent<AgentNavigateDetail>(AGENT_NAVIGATE_EVENT, { detail: { route } })
    );
  });
}

beforeEach(() => {
  pathname = "/admin/providers";
});

describe("useAgentNavigateReload", () => {
  it("calls reload when the event's route matches the current pathname", () => {
    const reload = vi.fn();
    renderHook(() => useAgentNavigateReload(reload));

    fireNavigate("/admin/providers");

    expect(reload).toHaveBeenCalledTimes(1);
  });

  it("matches a route carrying a query or a hash against the pathname (/admin/models?tab=guard)", () => {
    const reload = vi.fn();
    renderHook(() => useAgentNavigateReload(reload));

    fireNavigate("/admin/providers?tab=guard");
    fireNavigate("/admin/providers#top");
    expect(reload).toHaveBeenCalledTimes(2);

    // A different page with the same query is still a different page.
    fireNavigate("/admin/providers-other?tab=guard");
    expect(reload).toHaveBeenCalledTimes(2);
  });

  it("does not call reload when the event's route is a different page", () => {
    const reload = vi.fn();
    renderHook(() => useAgentNavigateReload(reload));

    fireNavigate("/admin/tools/mcp-servers");

    expect(reload).not.toHaveBeenCalled();
  });

  it("calls reload again on each subsequent matching navigation", () => {
    const reload = vi.fn();
    renderHook(() => useAgentNavigateReload(reload));

    fireNavigate("/admin/providers");
    fireNavigate("/admin/providers");
    fireNavigate("/admin/providers");

    expect(reload).toHaveBeenCalledTimes(3);
  });

  it("uses the LATEST reload after a re-render, not the one from first render", () => {
    const first = vi.fn();
    const second = vi.fn();
    const { rerender } = renderHook(({ reload }) => useAgentNavigateReload(reload), {
      initialProps: { reload: first },
    });

    rerender({ reload: second });
    fireNavigate("/admin/providers");

    expect(first).not.toHaveBeenCalled();
    expect(second).toHaveBeenCalledTimes(1);
  });

  it("does not throw when reload rejects (best-effort, matches every caller's own swallowed mount-effect error)", async () => {
    const reload = vi.fn().mockRejectedValue(new Error("boom"));
    renderHook(() => useAgentNavigateReload(reload));

    expect(() => fireNavigate("/admin/providers")).not.toThrow();
    // Let the swallowed rejection's microtask settle before the test ends.
    await act(async () => {
      await Promise.resolve();
    });
  });

  it("re-subscribes when pathname changes, still matching the NEW pathname", () => {
    const reload = vi.fn();
    const { rerender } = renderHook(() => useAgentNavigateReload(reload));

    pathname = "/admin/tools/mcp-servers";
    rerender();

    fireNavigate("/admin/tools/mcp-servers");
    expect(reload).toHaveBeenCalledTimes(1);

    // The old pathname no longer matches.
    fireNavigate("/admin/providers");
    expect(reload).toHaveBeenCalledTimes(1);
  });

  it("unsubscribes its listener on unmount (mutation-proof: removing the cleanup turns this red)", () => {
    const reload = vi.fn();
    const { unmount } = renderHook(() => useAgentNavigateReload(reload));

    unmount();
    fireNavigate("/admin/providers");

    expect(reload).not.toHaveBeenCalled();
  });

  it("does not accumulate listeners across re-renders with a stable pathname", () => {
    const reload = vi.fn();
    const { rerender } = renderHook(() => useAgentNavigateReload(reload));

    rerender();
    rerender();
    rerender();

    fireNavigate("/admin/providers");

    // If the effect re-subscribed on every render without cleaning up the
    // previous listener, this would be 4 (one per still-attached listener).
    expect(reload).toHaveBeenCalledTimes(1);
  });
});
