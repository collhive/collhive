/**
 * Sociable tests for `useAutomationBlockCatalog`. External seam mocked: the block-catalog client (outbound HTTP).
 * Everything else — the real hook, `groupBlocksByColumn` — runs for real.
 */
import type { AutomationBlockOut } from "@collhive/types";
import { act, renderHook, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { useAutomationBlockCatalog } from "./useAutomationBlockCatalog";

function block(id: string, kind: string, subtype = "x"): AutomationBlockOut {
  return { id, kind, subtype, display_name: id } as AutomationBlockOut;
}

function makeClient(overrides: Record<string, AutomationBlockOut[]> = {}) {
  const byKind: Record<string, AutomationBlockOut[]> = {
    action: [block("action-1", "action")],
    trigger: [block("trigger-1", "trigger")],
    condition: [block("cond-1", "condition")],
    delivery: [block("delivery-1", "delivery")],
    for_each: [block("loop-1", "for_each")],
    ...overrides,
  };
  return {
    listAutomationBlocks: vi.fn((kind?: string) => Promise.resolve(byKind[kind ?? "action"] ?? [])),
  };
}

describe("useAutomationBlockCatalog", () => {
  it("fetches all five kinds and merges them into blockById + blocksByColumn", async () => {
    const client = makeClient();
    const { result } = renderHook(() => useAutomationBlockCatalog(client));

    expect(result.current.loading).toBe(true);
    await waitFor(() => expect(result.current.loading).toBe(false));

    expect(result.current.blockById.get("action-1")?.display_name).toBe("action-1");
    expect(result.current.blockById.get("trigger-1")).toBeTruthy();
    expect(result.current.blocksByColumn.when.map((b) => b.id)).toEqual(["trigger-1"]);
    expect(result.current.blocksByColumn.check.map((b) => b.id).sort()).toEqual([
      "cond-1",
      "loop-1",
    ]);
    expect(result.current.blocksByColumn.do.map((b) => b.id)).toEqual(["action-1"]);
    expect(result.current.blocksByColumn.send.map((b) => b.id)).toEqual(["delivery-1"]);
    expect(result.current.actionBlocks.map((b) => b.id)).toEqual(["action-1"]);
    expect(client.listAutomationBlocks).toHaveBeenCalledWith();
    expect(client.listAutomationBlocks).toHaveBeenCalledWith("trigger");
    expect(client.listAutomationBlocks).toHaveBeenCalledWith("condition");
    expect(client.listAutomationBlocks).toHaveBeenCalledWith("delivery");
    expect(client.listAutomationBlocks).toHaveBeenCalledWith("for_each");
  });

  it("degrades independently — a rejected kind fetch drops only that kind's blocks, never the others", async () => {
    const client = {
      listAutomationBlocks: vi.fn((kind?: string) => {
        if (kind === "delivery") return Promise.reject(new Error("boom"));
        return Promise.resolve(kind === "trigger" ? [block("trigger-1", "trigger")] : []);
      }),
    };
    const { result } = renderHook(() => useAutomationBlockCatalog(client));
    await waitFor(() => expect(result.current.loading).toBe(false));

    expect(result.current.blocksByColumn.when.map((b) => b.id)).toEqual(["trigger-1"]);
    expect(result.current.blocksByColumn.send).toEqual([]);
  });

  it("reload() re-fetches", async () => {
    const client = makeClient();
    const { result } = renderHook(() => useAutomationBlockCatalog(client));
    await waitFor(() => expect(result.current.loading).toBe(false));

    client.listAutomationBlocks.mockClear();
    await act(async () => {
      result.current.reload();
    });
    await waitFor(() => expect(client.listAutomationBlocks).toHaveBeenCalled());
  });

  it("passes an automation/persona scope to every kind's fetch and none when unscoped", async () => {
    const scoped = makeClient();
    const { result } = renderHook(() =>
      useAutomationBlockCatalog(scoped, { automation_id: "auto-1" })
    );
    await waitFor(() => expect(result.current.loading).toBe(false));
    expect(scoped.listAutomationBlocks).toHaveBeenCalledTimes(5);
    for (const call of scoped.listAutomationBlocks.mock.calls) {
      expect(call[1]).toEqual({ automation_id: "auto-1" });
    }

    const byPersona = makeClient();
    const second = renderHook(() => useAutomationBlockCatalog(byPersona, { persona_id: "p-1" }));
    await waitFor(() => expect(second.result.current.loading).toBe(false));
    expect(byPersona.listAutomationBlocks.mock.calls.every((c) => c[1]?.persona_id === "p-1")).toBe(
      true
    );

    const unscoped = makeClient();
    const third = renderHook(() => useAutomationBlockCatalog(unscoped));
    await waitFor(() => expect(third.result.current.loading).toBe(false));
    expect(unscoped.listAutomationBlocks.mock.calls.every((c) => c.length <= 1)).toBe(true);
  });
});
