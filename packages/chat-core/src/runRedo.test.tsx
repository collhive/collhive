/**
 * ↻ Retry / Continue of a failed automation run: the hook starts
 * the call, waits for the new run to settle, then calls `onSettled`; a refusal
 * becomes a line (the server's message, or the 429 text); nothing runs for a
 * null client or after unmount.
 */
import { ApiError } from "@collhive/api-client";
import { act, renderHook, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { runRedoErrorMessage, runWroteTools, useRunRedo } from "./runRedo";

function client(overrides: Record<string, unknown> = {}) {
  return {
    retryAutomationRun: vi.fn().mockResolvedValue({ automation_id: "a1", status: "started" }),
    continueAutomationRun: vi.fn().mockResolvedValue({ automation_id: "a1", status: "started" }),
    listAutomationRuns: vi.fn().mockResolvedValue([
      {
        id: "new-run",
        started_at: new Date(Date.now() + 60_000).toISOString(),
        status: "success",
      },
    ]),
    ...overrides,
    // biome-ignore lint/suspicious/noExplicitAny: a partial CollHiveClient double
  } as any;
}

describe("useRunRedo", () => {
  it("retry: calls the retry route, waits for the new run, then onSettled", async () => {
    const c = client();
    const onSettled = vi.fn();
    const { result } = renderHook(() => useRunRedo(c, onSettled));

    await act(async () => {
      await result.current.redo("a1", "run-1", "retry");
    });

    expect(c.retryAutomationRun).toHaveBeenCalledWith("a1", "run-1");
    expect(c.continueAutomationRun).not.toHaveBeenCalled();
    expect(c.listAutomationRuns).toHaveBeenCalledWith("a1", { limit: 1 });
    expect(onSettled).toHaveBeenCalledTimes(1);
    expect(result.current.redoing).toBe(false);
    expect(result.current.error).toBeNull();
  });

  it("continue: calls the continue route", async () => {
    const c = client();
    const { result } = renderHook(() => useRunRedo(c));
    await act(async () => {
      await result.current.redo("a1", "run-1", "continue");
    });
    expect(c.continueAutomationRun).toHaveBeenCalledWith("a1", "run-1");
    expect(c.retryAutomationRun).not.toHaveBeenCalled();
  });

  it("is redoing from the click until the run settles", async () => {
    let release: (v: unknown) => void = () => {};
    const c = client({
      retryAutomationRun: vi.fn().mockReturnValue(new Promise((r) => (release = r))),
    });
    const { result } = renderHook(() => useRunRedo(c));
    let pending: Promise<void> = Promise.resolve();
    act(() => {
      pending = result.current.redo("a1", "run-1", "retry");
    });
    await waitFor(() => expect(result.current.redoing).toBe(true));
    await act(async () => {
      release({ status: "started" });
      await pending;
    });
    expect(result.current.redoing).toBe(false);
  });

  it("a refusal becomes the server's message and onSettled is not called", async () => {
    const c = client({
      continueAutomationRun: vi.fn().mockRejectedValue(
        new ApiError(409, {
          code: "rerun_graph_edited",
          message: "The automation was edited since this run, so it can only be retried.",
        } as unknown as string)
      ),
    });
    const onSettled = vi.fn();
    const { result } = renderHook(() => useRunRedo(c, onSettled));
    await act(async () => {
      await result.current.redo("a1", "run-1", "continue");
    });
    expect(result.current.error).toBe(
      "The automation was edited since this run, so it can only be retried."
    );
    expect(onSettled).not.toHaveBeenCalled();
    expect(result.current.redoing).toBe(false);
  });

  it("does nothing without a client", async () => {
    const { result } = renderHook(() => useRunRedo(null));
    await act(async () => {
      await result.current.redo("a1", "run-1", "retry");
    });
    expect(result.current.redoing).toBe(false);
  });
});

describe("runRedoErrorMessage", () => {
  it("names the concurrency limit on a 429", () => {
    expect(runRedoErrorMessage(new ApiError(429, "too many"), "retry")).toMatch(/Too many runs/);
  });
  it("falls back to a line per kind", () => {
    expect(runRedoErrorMessage(new Error("x"), "retry")).toBe("Could not retry this run.");
    expect(runRedoErrorMessage(new Error("x"), "continue")).toBe("Could not continue this run.");
  });
});

describe("runWroteTools", () => {
  it("names the writes when it can, asks generically when it only knows it wrote, none otherwise", () => {
    expect(runWroteTools(true, ["chat delivery"])).toEqual(["chat delivery"]);
    expect(runWroteTools(true, [])).toBeNull();
    expect(runWroteTools(true, undefined)).toBeNull();
    expect(runWroteTools(false, [])).toEqual([]);
    expect(runWroteTools(undefined, undefined)).toEqual([]);
  });
});
