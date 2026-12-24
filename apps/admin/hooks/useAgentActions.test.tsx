/**
 * Sociable test for useAgentActions' navigate_to → same-route refresh bridge.
 * External seam mocked: next/navigation's useRouter (real DOM event otherwise).
 */

import type { AgentAction } from "@collhive/types";
import { act, render, renderHook, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AGENT_NAVIGATE_EVENT, type AgentNavigateDetail } from "@/lib/agentEvents";
import { useAgentActions } from "./useAgentActions";

const push = vi.fn();
vi.mock("next/navigation", () => ({ useRouter: () => ({ push }) }));

// jsdom doesn't implement scrollIntoView (a real browser API domFocus also
// calls) — stub it like any other unimplemented browser API, per the
// sociable-testing convention (mock only true external seams).
Element.prototype.scrollIntoView = vi.fn();

beforeEach(() => push.mockReset());

describe("useAgentActions — navigate_to", () => {
  it("pushes the route and broadcasts an AGENT_NAVIGATE_EVENT with it", () => {
    const routes: (string | undefined)[] = [];
    const handler = (e: Event) =>
      routes.push((e as CustomEvent<AgentNavigateDetail>).detail?.route);
    window.addEventListener(AGENT_NAVIGATE_EVENT, handler);

    const { result } = renderHook(() => useAgentActions());
    act(() => {
      result.current.executeAll([
        { action_type: "navigate_to", route: "/admin/automations" } as AgentAction,
      ]);
    });

    window.removeEventListener(AGENT_NAVIGATE_EVENT, handler);
    expect(push).toHaveBeenCalledWith("/admin/automations");
    expect(routes).toContain("/admin/automations");
  });

  it("does nothing when the route is empty", () => {
    let fired = false;
    const handler = () => {
      fired = true;
    };
    window.addEventListener(AGENT_NAVIGATE_EVENT, handler);

    const { result } = renderHook(() => useAgentActions());
    act(() => {
      result.current.executeAll([{ action_type: "navigate_to", route: "" } as AgentAction]);
    });

    window.removeEventListener(AGENT_NAVIGATE_EVENT, handler);
    expect(push).not.toHaveBeenCalled();
    expect(fired).toBe(false);
  });

  it("ignores a removed action type: no throw, no navigation", () => {
    const { result } = renderHook(() => useAgentActions());
    expect(() =>
      act(() => {
        result.current.executeAll([{ action_type: "highlight_element" } as unknown as AgentAction]);
      })
    ).not.toThrow();
    expect(push).not.toHaveBeenCalled();
  });
});

describe("useAgentActions — executeAll: the real production turn shape (.1)", () => {
  // Production emits [NavigateTo, FocusElement] as one turn and useAdminAgent
  // executes them via a single executeAll call, in that order. The
  // navigate_to case cancels whatever PREVIOUS focus_element watcher was
  // still pending (see the comment in useAgentActions.ts) — but that cancel
  // must not reach forward and kill the focus_element that is dispatched
  // right after it in the SAME executeAll call. That correctness currently
  // rests entirely on statement order inside `execute`, exercised here end
  // to end rather than by reasoning about the source.
  it("focus_element lands even though it is preceded by a navigate_to in the same executeAll call", async () => {
    const { result } = renderHook(() => useAgentActions());
    render(<ul />);

    act(() => {
      result.current.executeAll([
        { action_type: "navigate_to", route: "/admin/providers" } as AgentAction,
        { action_type: "focus_element", selector: '[data-agent-id="model-new"]' } as AgentAction,
      ]);
    });

    // The focused row renders after the turn dispatches (the destination
    // page's own useEffect fetch), same as the real timing.
    act(() => {
      const row = document.createElement("li");
      row.setAttribute("data-agent-id", "model-new");
      row.tabIndex = -1;
      document.querySelector("ul")?.appendChild(row);
    });

    await waitFor(() => {
      expect(document.activeElement).toBe(document.querySelector('[data-agent-id="model-new"]'));
    });
  });
});
