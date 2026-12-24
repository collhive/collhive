import { act, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { DASHBOARD_HOLD_MAX_MS, DASHBOARD_REFETCH_DELAY_MS, useDashboard } from "./useDashboard";

const EMPTY = { conversations: [], truncated: false, running_runs: [], recent_runs: [] };

describe("useDashboard", () => {
  beforeEach(() => vi.useFakeTimers());
  afterEach(() => vi.useRealTimers());

  function clientWith(reads: { n: number }) {
    return {
      getDashboard: async () => {
        reads.n += 1;
        return EMPTY;
      },
    } as never;
  }

  it("reads again shortly after a change, once for several", async () => {
    const reads = { n: 0 };
    const client = clientWith(reads);
    const { result } = renderHook(() => useDashboard(client));
    await act(async () => {});
    expect(reads.n).toBe(1);
    act(() => {
      result.current.noteChange();
      result.current.noteChange();
    });
    await act(async () => {
      vi.advanceTimersByTime(DASHBOARD_REFETCH_DELAY_MS);
    });
    expect(reads.n).toBe(2);
  });

  it("makes no read while a turn is in flight (it costs the turn's closing frames CPU), and one when it ends", async () => {
    const reads = { n: 0 };
    const client = clientWith(reads);
    const { result, rerender } = renderHook(({ hold }) => useDashboard(client, hold), {
      initialProps: { hold: true },
    });
    await act(async () => {});
    expect(reads.n).toBe(1); // the first read on mount is never held
    act(() => result.current.noteChange());
    await act(async () => {
      vi.advanceTimersByTime(DASHBOARD_REFETCH_DELAY_MS * 5);
    });
    expect(reads.n).toBe(1);
    rerender({ hold: false });
    await act(async () => {
      vi.advanceTimersByTime(DASHBOARD_REFETCH_DELAY_MS);
    });
    expect(reads.n).toBe(2);
  });

  it("does not read at the end of a turn that changed nothing", async () => {
    const reads = { n: 0 };
    const client = clientWith(reads);
    const { rerender } = renderHook(({ hold }) => useDashboard(client, hold), {
      initialProps: { hold: true },
    });
    await act(async () => {});
    rerender({ hold: false });
    await act(async () => {
      vi.advanceTimersByTime(DASHBOARD_REFETCH_DELAY_MS * 3);
    });
    expect(reads.n).toBe(1);
  });

  it("reads at most DASHBOARD_HOLD_MAX_MS late during a long turn, and the release adds none", async () => {
    const reads = { n: 0 };
    const client = clientWith(reads);
    const { result, rerender } = renderHook(({ hold }) => useDashboard(client, hold), {
      initialProps: { hold: true },
    });
    await act(async () => {});
    act(() => result.current.noteChange());
    await act(async () => {
      vi.advanceTimersByTime(DASHBOARD_REFETCH_DELAY_MS + DASHBOARD_HOLD_MAX_MS - 1);
    });
    expect(reads.n).toBe(1);
    await act(async () => {
      vi.advanceTimersByTime(1);
    });
    expect(reads.n).toBe(2);
    // The turn ends later: the read already made is not repeated.
    rerender({ hold: false });
    await act(async () => {
      vi.advanceTimersByTime(DASHBOARD_REFETCH_DELAY_MS * 3);
    });
    expect(reads.n).toBe(2);
  });

  it("a hold that ends reads exactly once, however many changes came meanwhile", async () => {
    const reads = { n: 0 };
    const client = clientWith(reads);
    const { result, rerender } = renderHook(({ hold }) => useDashboard(client, hold), {
      initialProps: { hold: true },
    });
    await act(async () => {});
    for (let i = 0; i < 3; i++) {
      act(() => result.current.noteChange());
      await act(async () => {
        vi.advanceTimersByTime(DASHBOARD_REFETCH_DELAY_MS);
      });
    }
    expect(reads.n).toBe(1);
    rerender({ hold: false });
    await act(async () => {
      vi.advanceTimersByTime(DASHBOARD_HOLD_MAX_MS * 2);
    });
    expect(reads.n).toBe(2);
  });
});
