/**
 * Tests for useConfirmAction — the shared busy/error state machine behind
 * every single-action ConfirmModal (jscpd close-out).
 */
import { act, renderHook } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { useConfirmAction } from "./useConfirmAction";

describe("useConfirmAction", () => {
  it("starts idle: not busy, no error", () => {
    const { result } = renderHook(() =>
      useConfirmAction(() => Promise.resolve(), { onSuccess: vi.fn(), fallbackMessage: "fail" })
    );
    expect(result.current.busy).toBe(false);
    expect(result.current.error).toBeNull();
  });

  it("calls onSuccess with the action's result on success, and clears busy", async () => {
    const onSuccess = vi.fn();
    const { result } = renderHook(() =>
      useConfirmAction(() => Promise.resolve("the-result"), {
        onSuccess,
        fallbackMessage: "fail",
      })
    );
    await act(async () => {
      await result.current.confirm();
    });
    expect(onSuccess).toHaveBeenCalledWith("the-result");
    expect(result.current.busy).toBe(false);
    expect(result.current.error).toBeNull();
  });

  it("sets busy while the action is in flight", async () => {
    let resolveAction: () => void = () => {};
    const { result } = renderHook(() =>
      useConfirmAction(
        () =>
          new Promise<void>((resolve) => {
            resolveAction = resolve;
          }),
        { onSuccess: vi.fn(), fallbackMessage: "fail" }
      )
    );

    let confirmPromise: Promise<void>;
    act(() => {
      confirmPromise = result.current.confirm();
    });
    expect(result.current.busy).toBe(true);

    await act(async () => {
      resolveAction();
      await confirmPromise;
    });
    expect(result.current.busy).toBe(false);
  });

  it("default mapError: an Error's own message wins over the fallback", async () => {
    const { result } = renderHook(() =>
      useConfirmAction(() => Promise.reject(new Error("real backend message")), {
        onSuccess: vi.fn(),
        fallbackMessage: "generic fallback",
      })
    );
    await act(async () => {
      await result.current.confirm();
    });
    expect(result.current.error).toBe("real backend message");
    expect(result.current.busy).toBe(false);
  });

  it("default mapError: falls back to fallbackMessage when the Error has no message", async () => {
    const { result } = renderHook(() =>
      useConfirmAction(() => Promise.reject(new Error("")), {
        onSuccess: vi.fn(),
        fallbackMessage: "generic fallback",
      })
    );
    await act(async () => {
      await result.current.confirm();
    });
    expect(result.current.error).toBe("generic fallback");
  });

  it("default mapError: falls back to fallbackMessage for a non-Error throw", async () => {
    const { result } = renderHook(() =>
      useConfirmAction(() => Promise.reject("a bare string"), {
        onSuccess: vi.fn(),
        fallbackMessage: "generic fallback",
      })
    );
    await act(async () => {
      await result.current.confirm();
    });
    expect(result.current.error).toBe("generic fallback");
  });

  it("a custom mapError overrides the default entirely", async () => {
    const { result } = renderHook(() =>
      useConfirmAction(() => Promise.reject(new Error("real message")), {
        onSuccess: vi.fn(),
        fallbackMessage: "generic fallback",
        mapError: () => "custom mapped message",
      })
    );
    await act(async () => {
      await result.current.confirm();
    });
    expect(result.current.error).toBe("custom mapped message");
  });

  it("clears a previous error on a fresh confirm() call", async () => {
    let shouldFail = true;
    const { result } = renderHook(() =>
      useConfirmAction(() => (shouldFail ? Promise.reject(new Error("boom")) : Promise.resolve()), {
        onSuccess: vi.fn(),
        fallbackMessage: "fail",
      })
    );
    await act(async () => {
      await result.current.confirm();
    });
    expect(result.current.error).toBe("boom");

    shouldFail = false;
    await act(async () => {
      await result.current.confirm();
    });
    expect(result.current.error).toBeNull();
  });
});
