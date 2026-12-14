/** The prompt-history list's own state. */
import type { PromptHistoryItem } from "@collhive/types";
import { act, renderHook, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { usePromptHistorySearch } from "./usePromptHistorySearch";

function item(text: string): PromptHistoryItem {
  return {
    message_id: `m-${text}`,
    conversation_id: "c",
    text,
    persona_id: "p",
    skill_id: null,
    sent_at: "2026-12-06T10:00:00Z",
  };
}

describe("usePromptHistorySearch", () => {
  it("opens empty and loading, never showing a previous opening's rows", async () => {
    const calls: ((v: PromptHistoryItem[]) => void)[] = [];
    const search = vi.fn(() => new Promise<PromptHistoryItem[]>((r) => calls.push(r)));
    const history = { search };
    const { result, rerender } = renderHook(({ open }) => usePromptHistorySearch(history, open), {
      initialProps: { open: true },
    });
    expect(result.current.loading).toBe(true);
    await waitFor(() => expect(calls).toHaveLength(1));
    await act(async () => calls[0]([item("one"), item("two")]));
    expect(result.current.items).toHaveLength(2);
    expect(result.current.loading).toBe(false);

    rerender({ open: false });
    rerender({ open: true });
    // The very first render of the reopening: nothing stale, loading.
    expect(result.current.items).toEqual([]);
    expect(result.current.loading).toBe(true);
    await waitFor(() => expect(calls).toHaveLength(2));
    await act(async () => calls[1]([item("fresh")]));
    expect(result.current.items.map((i) => i.text)).toEqual(["fresh"]);
  });

  it("searches again when the search function changes (the selection changed) while open", async () => {
    const a = vi.fn(async () => [item("a")]);
    const b = vi.fn(async () => [item("b")]);
    const { result, rerender } = renderHook(
      ({ search }) => usePromptHistorySearch({ search }, true),
      { initialProps: { search: a } }
    );
    await waitFor(() => expect(result.current.items.map((i) => i.text)).toEqual(["a"]));
    rerender({ search: b });
    await waitFor(() => expect(result.current.items.map((i) => i.text)).toEqual(["b"]));
  });
});
