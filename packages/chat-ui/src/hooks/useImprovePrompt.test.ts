/**
 * The hook behind "Improve my prompt": one call at a time (a second `run` while one is in
 * flight is ignored, whoever asks), a result after `close` is dropped, Undo is remembered and
 * cleared on request. External seam: the `improve` function it is handed.
 */
import { act, renderHook } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { useImprovePrompt } from "./useImprovePrompt";

const RESULT = { blocked: false, message: null, changes: [], rewrite: "Better" };

function deferred() {
  let resolve: (v: typeof RESULT) => void = () => {};
  const promise = new Promise<typeof RESULT>((r) => {
    resolve = r;
  });
  return { promise, resolve };
}

describe("useImprovePrompt", () => {
  it("ignores a second run while one is in flight and ignores a blank draft", async () => {
    const d = deferred();
    const improve = vi.fn(() => d.promise);
    const { result } = renderHook(() => useImprovePrompt(improve));
    await act(async () => {
      void result.current.run("   ");
    });
    expect(improve).not.toHaveBeenCalled();
    await act(async () => {
      void result.current.run("first");
      void result.current.run("second");
    });
    expect(improve).toHaveBeenCalledTimes(1);
    expect(improve).toHaveBeenCalledWith("first");
    expect(result.current.phase.kind).toBe("running");
    await act(async () => {
      d.resolve(RESULT);
    });
    expect(result.current.phase).toEqual({ kind: "result", result: RESULT, draft: "first" });
    // Free again once it ended.
    await act(async () => {
      void result.current.run("third");
    });
    expect(improve).toHaveBeenCalledTimes(2);
  });

  it("drops a result that arrives after close, and a new run is then allowed", async () => {
    const d = deferred();
    const improve = vi.fn().mockReturnValueOnce(d.promise).mockResolvedValue(RESULT);
    const { result } = renderHook(() => useImprovePrompt(improve));
    await act(async () => {
      void result.current.run("draft");
    });
    act(() => result.current.close());
    expect(result.current.phase.kind).toBe("idle");
    await act(async () => {
      d.resolve(RESULT);
    });
    expect(result.current.phase.kind).toBe("idle");
    await act(async () => {
      await result.current.run("again");
    });
    expect(result.current.phase.kind).toBe("result");
  });

  it("remembers the replaced text for Undo until it is cleared", () => {
    const { result } = renderHook(() => useImprovePrompt(vi.fn()));
    act(() => result.current.rememberUndo("old draft"));
    expect(result.current.undoText).toBe("old draft");
    act(() => result.current.clearUndo());
    expect(result.current.undoText).toBeNull();
  });
});
