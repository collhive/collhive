/**
 * The prompt-history hook: a REAL `createClient` with only `fetch` mocked,
 * the walk through the real reducers.
 */
import { createClient } from "@collhive/api-client";
import { act, renderHook } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { usePromptHistory } from "./usePromptHistory";

function entry(text: string) {
  return {
    message_id: `m-${text}`,
    conversation_id: "c",
    text,
    persona_id: "p1",
    skill_id: null,
    sent_at: "2026-12-06T10:00:00Z",
  };
}

function setup(items = [entry("second"), entry("first")]) {
  const fetchMock = vi.fn(
    async () =>
      new Response(JSON.stringify({ items, truncated: false }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      })
  );
  const client = createClient({
    baseUrl: "http://test",
    getToken: () => "t",
    transport: { fetch: fetchMock },
  });
  return { client, fetchMock };
}

const typed = { text: "draft", skill: null };

describe("usePromptHistory", () => {
  it("walks back, forward and restores, loading the list once per walk", async () => {
    const { client, fetchMock } = setup();
    const { result } = renderHook(() => usePromptHistory(client, ["p1"]));
    let step: Awaited<ReturnType<typeof result.current.back>> = null;
    await act(async () => {
      step = await result.current.back(typed);
    });
    expect(step).toMatchObject({ kind: "entry", item: { text: "second" } });
    await act(async () => {
      step = await result.current.back(typed);
    });
    expect(step).toMatchObject({ item: { text: "first" } });
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(
      new URL((fetchMock.mock.calls[0] as unknown as [string])[0]).searchParams.getAll(
        "persona_ids"
      )
    ).toEqual(["p1"]);
    expect(result.current.walking()).toBe(true);
    expect(result.current.forward()).toMatchObject({ item: { text: "second" } });
    expect(result.current.forward()).toEqual({
      kind: "restore",
      state: { index: -1, stash: null },
      stash: typed,
    });
    expect(result.current.walking()).toBe(false);
    expect(result.current.forward()).toBeNull();
  });

  it("starts a fresh walk (and refetches) after reset or a changed selection", async () => {
    const { client, fetchMock } = setup();
    const { result, rerender } = renderHook(({ ids }) => usePromptHistory(client, ids), {
      initialProps: { ids: ["p1"] },
    });
    await act(async () => {
      await result.current.back(typed);
    });
    rerender({ ids: ["p2"] });
    expect(result.current.walking()).toBe(false);
    await act(async () => {
      await result.current.back(typed);
    });
    expect(fetchMock).toHaveBeenCalledTimes(2);
    act(() => result.current.reset());
    expect(result.current.walking()).toBe(false);
  });

  it("is unavailable and fetches nothing without a persona or a client", async () => {
    const { client, fetchMock } = setup();
    const { result } = renderHook(() => usePromptHistory(client, []));
    expect(result.current.available).toBe(false);
    await act(async () => {
      expect(await result.current.back(typed)).toBeNull();
      expect(await result.current.search("x")).toEqual([]);
    });
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("searches with the query", async () => {
    const { client, fetchMock } = setup();
    const { result } = renderHook(() => usePromptHistory(client, ["p1"]));
    let out: unknown[] = [];
    await act(async () => {
      out = await result.current.search("  fir ");
    });
    expect(out).toHaveLength(2);
    expect(new URL((fetchMock.mock.calls[0] as unknown as [string])[0]).searchParams.get("q")).toBe(
      "fir"
    );
  });

  it("drops the recalled prompt when the composer changed while the history loaded", async () => {
    const { client } = setup();
    const { result } = renderHook(() => usePromptHistory(client, ["p1"]));
    let step: Awaited<ReturnType<typeof result.current.back>> = typed as never;
    await act(async () => {
      step = await result.current.back(typed, () => false);
    });
    expect(step).toBeNull();
    expect(result.current.walking()).toBe(false);
    // A later ↑ starts a walk normally.
    await act(async () => {
      step = await result.current.back(typed, () => true);
    });
    expect(step).toMatchObject({ kind: "entry", item: { text: "second" } });
  });
});
