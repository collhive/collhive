/**
 * `useSummaryToggle`: opening reads the summary, closing forgets
 * it, a new version while open reads it again, and a stale read never lands.
 */
import { act, renderHook, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { SUMMARY_EMPTY_TEXT, SUMMARY_NOTE_TEXT, useSummaryToggle } from "./summaryNote";

describe("useSummaryToggle", () => {
  it("reads the summary when opened and drops it when closed", async () => {
    const load = vi.fn().mockResolvedValue("the summary");
    const { result } = renderHook(() => useSummaryToggle(load));
    expect(result.current.open).toBe(false);
    expect(load).not.toHaveBeenCalled();

    act(() => result.current.toggle());
    expect(result.current.status).toBe("loading");
    await waitFor(() => expect(result.current.status).toBe("ready"));
    expect(result.current.text).toBe("the summary");

    act(() => result.current.toggle());
    expect(result.current.open).toBe(false);
    expect(result.current.text).toBeNull();
    // Opened again: read again, so a rewritten summary is what shows.
    act(() => result.current.toggle());
    await waitFor(() => expect(load).toHaveBeenCalledTimes(2));
  });

  it("says when the summary could not be read", async () => {
    const load = vi.fn().mockRejectedValue(new Error("404"));
    const { result } = renderHook(() => useSummaryToggle(load));
    act(() => result.current.toggle());
    await waitFor(() => expect(result.current.status).toBe("error"));
    expect(result.current.text).toBeNull();
  });

  it("treats a 404 as no summary yet, not as a failure", async () => {
    const load = vi
      .fn()
      .mockRejectedValue(Object.assign(new Error("API error 404"), { status: 404 }));
    const { result } = renderHook(() => useSummaryToggle(load));
    act(() => result.current.toggle());
    await waitFor(() => expect(result.current.status).toBe("empty"));
    expect(SUMMARY_EMPTY_TEXT).toBe("No summary of the latest run yet.");
  });

  it("keeps the error for any other failure", async () => {
    const load = vi
      .fn()
      .mockRejectedValue(Object.assign(new Error("API error 500"), { status: 500 }));
    const { result } = renderHook(() => useSummaryToggle(load));
    act(() => result.current.toggle());
    await waitFor(() => expect(result.current.status).toBe("error"));
  });

  it("reads again while open when the version moves", async () => {
    const load = vi.fn().mockResolvedValueOnce("first").mockResolvedValueOnce("second");
    const { result, rerender } = renderHook(({ v }) => useSummaryToggle(load, v), {
      initialProps: { v: 0 },
    });
    act(() => result.current.toggle());
    await waitFor(() => expect(result.current.text).toBe("first"));
    rerender({ v: 1 });
    await waitFor(() => expect(result.current.text).toBe("second"));
  });

  it("does not read again on a new version while closed", () => {
    const load = vi.fn().mockResolvedValue("x");
    const { rerender } = renderHook(({ v }) => useSummaryToggle(load, v), {
      initialProps: { v: 0 },
    });
    rerender({ v: 1 });
    expect(load).not.toHaveBeenCalled();
  });

  it("drops a read that finishes after the line was closed", async () => {
    let finish: (value: string) => void = () => {};
    const load = vi.fn(
      () =>
        new Promise<string>((resolve) => {
          finish = resolve;
        })
    );
    const { result } = renderHook(() => useSummaryToggle(load));
    act(() => result.current.toggle());
    act(() => result.current.toggle());
    await act(async () => finish("late"));
    expect(result.current.text).toBeNull();
    expect(result.current.status).toBe("idle");
  });

  it("names the line the way the thread shows it", () => {
    expect(SUMMARY_NOTE_TEXT).toBe(
      "Earlier messages were summarised to keep this conversation going"
    );
  });
});
