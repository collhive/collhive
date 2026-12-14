/** useConversation paints a cached conversation, then re-reads it. */
import { ApiError, type createClient } from "@collhive/api-client";
import type { ConversationDetail } from "@collhive/types";
import { act, renderHook, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  cacheConversationDetail,
  clearConversationCache,
  peekCachedConversation,
} from "./conversationCache";
import { useConversation } from "./useConversation";

const d = (id: string, title: string) =>
  ({ id, title, messages: [] }) as unknown as ConversationDetail;

beforeEach(() => clearConversationCache());

describe("useConversation cache", () => {
  it("a miss loads as before and caches the read", async () => {
    const client = { getConversation: vi.fn().mockResolvedValue(d("a", "A1")) };
    const { result } = renderHook(() =>
      useConversation(client as unknown as ReturnType<typeof createClient>, "a")
    );
    expect(result.current.loading).toBe(true);
    expect(result.current.fromCache).toBe(false);
    await waitFor(() => expect(result.current.detail?.title).toBe("A1"));
    expect(peekCachedConversation("a")?.detail.title).toBe("A1");
  });

  it("a hit paints the cached read with no loading, then swaps in the fresh one", async () => {
    cacheConversationDetail(d("a", "cached"));
    let release: (v: ConversationDetail) => void = () => {};
    const client = {
      getConversation: vi.fn().mockReturnValue(new Promise((r) => (release = r))),
    };
    const { result } = renderHook(() =>
      useConversation(client as unknown as ReturnType<typeof createClient>, "a")
    );
    expect(result.current.detail?.title).toBe("cached");
    expect(result.current.loading).toBe(false);
    expect(result.current.fromCache).toBe(true);
    await act(async () => release(d("a", "fresh")));
    expect(result.current.detail?.title).toBe("fresh");
    expect(result.current.fromCache).toBe(false);
    expect(client.getConversation).toHaveBeenCalledTimes(1);
    expect(peekCachedConversation("a")?.detail.title).toBe("fresh");
  });

  it("a failed read on a hit keeps the paint, stays held, and the next successful refetch releases it", async () => {
    cacheConversationDetail(d("a", "cached"));
    const client = {
      getConversation: vi
        .fn()
        .mockRejectedValueOnce(new Error("down"))
        .mockResolvedValueOnce(d("a", "fresh")),
    };
    const { result } = renderHook(() =>
      useConversation(client as unknown as ReturnType<typeof createClient>, "a")
    );
    await waitFor(() => expect(client.getConversation).toHaveBeenCalledTimes(1));
    await act(async () => {});
    expect(result.current.detail?.title).toBe("cached");
    expect(result.current.fromCache).toBe(true);
    expect(result.current.loading).toBe(false);
    await act(async () => result.current.refetch());
    expect(result.current.detail?.title).toBe("fresh");
    expect(result.current.fromCache).toBe(false);
  });

  it("a failed read on a miss shows nothing, as before", async () => {
    const client = { getConversation: vi.fn().mockRejectedValue(new Error("down")) };
    const { result } = renderHook(() =>
      useConversation(client as unknown as ReturnType<typeof createClient>, "a")
    );
    await waitFor(() => expect(result.current.loading).toBe(false));
    expect(result.current.detail).toBeNull();
    expect(result.current.fromCache).toBe(false);
  });

  it("switching to another conversation and back paints the first from the cache", async () => {
    const client = {
      getConversation: vi.fn().mockImplementation((id: string) => Promise.resolve(d(id, `${id}1`))),
    };
    const { result, rerender } = renderHook(
      ({ id }) => useConversation(client as unknown as ReturnType<typeof createClient>, id),
      { initialProps: { id: "a" as string | null } }
    );
    await waitFor(() => expect(result.current.detail?.title).toBe("a1"));
    rerender({ id: "b" });
    await waitFor(() => expect(result.current.detail?.title).toBe("b1"));
    rerender({ id: "a" });
    expect(result.current.detail?.title).toBe("a1");
    expect(result.current.fromCache).toBe(true);
    await waitFor(() => expect(result.current.fromCache).toBe(false));
  });

  it("a late read for a conversation left behind does not touch its cache entry", async () => {
    cacheConversationDetail(d("a", "cached"));
    let releaseA: (v: ConversationDetail) => void = () => {};
    const client = {
      getConversation: vi
        .fn()
        .mockImplementation((id: string) =>
          id === "a" ? new Promise((r) => (releaseA = r)) : new Promise(() => {})
        ),
    };
    const { rerender } = renderHook(
      ({ id }) => useConversation(client as unknown as ReturnType<typeof createClient>, id),
      { initialProps: { id: "a" as string | null } }
    );
    rerender({ id: "b" });
    await act(async () => releaseA(d("a", "late")));
    expect(peekCachedConversation("a")?.detail.title).toBe("cached");
  });

  it("a late refetch for a conversation left behind does not touch its cache entry", async () => {
    const client = {
      getConversation: vi.fn().mockResolvedValueOnce(d("a", "a1")),
    };
    const { result, rerender } = renderHook(
      ({ id }) => useConversation(client as unknown as ReturnType<typeof createClient>, id),
      { initialProps: { id: "a" as string | null } }
    );
    await waitFor(() => expect(result.current.detail?.title).toBe("a1"));
    let releaseA: (v: ConversationDetail) => void = () => {};
    client.getConversation.mockReturnValueOnce(new Promise((r) => (releaseA = r)));
    const lateRefetch = result.current.refetch();
    client.getConversation.mockReturnValue(new Promise(() => {}));
    rerender({ id: "b" });
    await act(async () => {
      releaseA(d("a", "late"));
      await lateRefetch;
    });
    expect(peekCachedConversation("a")?.detail.title).toBe("a1");
  });

  it("never returns the detail of another conversation while this one is read", async () => {
    const client = {
      getConversation: vi
        .fn()
        .mockImplementation((id: string) =>
          id === "a" ? Promise.resolve(d("a", "a1")) : new Promise(() => {})
        ),
    };
    const { result, rerender } = renderHook(
      ({ id }) => useConversation(client as unknown as ReturnType<typeof createClient>, id),
      { initialProps: { id: "a" as string | null } }
    );
    await waitFor(() => expect(result.current.detail?.title).toBe("a1"));
    rerender({ id: "b" });
    expect(result.current.detail).toBeNull();
  });

  it("a 404 or 403 is final: the entry is dropped, nothing is held, no retry", async () => {
    for (const status of [404, 403]) {
      clearConversationCache();
      cacheConversationDetail(d("a", "cached"));
      const err = new ApiError(status, "refused");
      const client = { getConversation: vi.fn().mockRejectedValue(err) };
      const { result, unmount } = renderHook(() =>
        useConversation(client as unknown as ReturnType<typeof createClient>, "a")
      );
      await waitFor(() => expect(result.current.fromCache).toBe(false));
      expect(result.current.detail).toBeNull();
      expect(peekCachedConversation("a")).toBeNull();
      await new Promise((r) => setTimeout(r, 1300));
      expect(client.getConversation).toHaveBeenCalledTimes(1);
      unmount();
    }
  });
});
