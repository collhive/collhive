/**
 * The sidebar's persona-partitioned conversation groups. A REAL
 * `createClient`, mocking only `fetch` (same shape as `usePersonaHistory.test.ts`).
 */
import { createClient } from "@collhive/api-client";
import { act, renderHook, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { useConversationGroups } from "./useConversationGroups";

function makeClient(fetchMock: typeof fetch) {
  return createClient({
    baseUrl: "http://test",
    getToken: () => "test-token",
    transport: { fetch: fetchMock },
  });
}

const json = (body: unknown) =>
  Promise.resolve(new Response(JSON.stringify(body), { status: 200 }));

function conv(id: string) {
  return {
    id,
    created_at: "2026-09-01T09:00:00Z",
    last_message_at: "2026-09-01T09:00:00Z",
    message_count: 1,
    title: id,
    pinned: false,
  };
}

function group(ids: string[], next: string | null, total = ids.length) {
  return {
    key: "p:p1",
    kind: "persona",
    name: "Sales Ops",
    persona_ids: ["p1"],
    total,
    deletable_count: total,
    conversations: ids.map(conv),
    next_cursor: next,
  };
}

describe("useConversationGroups", () => {
  it("fetches the groups with the collapsed count as the limit", async () => {
    const fetchMock = vi.fn().mockImplementation(() => json([group(["a", "b"], null)]));
    const client = makeClient(fetchMock);
    const { result } = renderHook(() => useConversationGroups(client));

    await waitFor(() => expect(result.current.groups).toHaveLength(1));
    expect(String(fetchMock.mock.calls[0][0])).toBe(
      "http://test/api/conversations/groups?limit=10"
    );
    expect(result.current.loading).toBe(false);
  });

  it("expand loads the next page by cursor and appends it without duplicates; collapse keeps the rows", async () => {
    const fetchMock = vi.fn().mockImplementation((url: string) => {
      if (url.includes("/groups/")) {
        return json({ conversations: [conv("b"), conv("c")], next_cursor: null });
      }
      return json([group(["a", "b"], "cur-1", 3)]);
    });
    const client = makeClient(fetchMock);
    const { result } = renderHook(() => useConversationGroups(client));
    await waitFor(() => expect(result.current.groups).toHaveLength(1));

    await act(async () => {
      await result.current.expand("p:p1");
    });

    const pageUrl = String(fetchMock.mock.calls.at(-1)?.[0]);
    expect(pageUrl).toBe("http://test/api/conversations/groups/p%3Ap1?cursor=cur-1&limit=50");
    expect(result.current.expanded.has("p:p1")).toBe(true);
    expect(result.current.groups[0].conversations.map((c) => c.id)).toEqual(["a", "b", "c"]);
    expect(result.current.groups[0].next_cursor).toBeNull();

    act(() => result.current.collapse("p:p1"));
    expect(result.current.expanded.has("p:p1")).toBe(false);
    expect(result.current.groups[0].conversations).toHaveLength(3);
  });

  it("loadMore does nothing without a cursor", async () => {
    const fetchMock = vi.fn().mockImplementation(() => json([group(["a"], null)]));
    const client = makeClient(fetchMock);
    const { result } = renderHook(() => useConversationGroups(client));
    await waitFor(() => expect(result.current.groups).toHaveLength(1));
    await act(async () => {
      await result.current.loadMore("p:p1");
    });
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it("refetches when the version bumps, and reloads an expanded group to its depth", async () => {
    const fetchMock = vi.fn().mockImplementation((url: string) => {
      if (url.includes("/groups/")) {
        return json({ conversations: [conv("a"), conv("b"), conv("c")], next_cursor: null });
      }
      return json([group(["a", "b"], "cur-1", 3)]);
    });
    const client = makeClient(fetchMock);
    const { result, rerender } = renderHook(({ v }) => useConversationGroups(client, v), {
      initialProps: { v: 0 },
    });
    await waitFor(() => expect(result.current.groups).toHaveLength(1));
    await act(async () => {
      await result.current.expand("p:p1");
    });
    fetchMock.mockClear();

    rerender({ v: 1 });
    await waitFor(() => expect(fetchMock.mock.calls.length).toBe(2));
    const urls = fetchMock.mock.calls.map((c) => String(c[0]));
    expect(urls[0]).toBe("http://test/api/conversations/groups?limit=10");
    // Reloaded at least a full page deep, with no cursor: a pin must not collapse it.
    expect(urls[1]).toBe("http://test/api/conversations/groups/p%3Ap1?limit=50");
    await waitFor(() => expect(result.current.groups[0].conversations).toHaveLength(3));
    expect(result.current.expanded.has("p:p1")).toBe(true);
  });

  it("an expanded group with pins keeps the same row count across refetches (pins ride along, they do not deepen it)", async () => {
    const pins = ["pin1", "pin2"].map((id) => ({ ...conv(id), pinned: true }));
    const unpinned = Array.from({ length: 80 }, (_, i) => conv(`u${i}`));
    // The server's shape: a first page is every pin plus `limit` unpinned rows.
    const page = (limit: number) => [...pins, ...unpinned.slice(0, limit)];
    const fetchMock = vi.fn().mockImplementation((url: string) => {
      const limit = Number(new URL(String(url)).searchParams.get("limit"));
      if (url.includes("/groups/")) {
        return json({ conversations: page(limit), next_cursor: "more" });
      }
      return json([{ ...group([], "more", 82), conversations: page(limit) }]);
    });
    const client = makeClient(fetchMock);
    const { result, rerender } = renderHook(({ v }) => useConversationGroups(client, v), {
      initialProps: { v: 0 },
    });
    await waitFor(() => expect(result.current.groups).toHaveLength(1));
    await act(async () => {
      await result.current.expand("p:p1");
    });
    const depth = result.current.groups[0].conversations.length;

    for (const v of [1, 2]) {
      fetchMock.mockClear();
      rerender({ v });
      await waitFor(() => expect(fetchMock.mock.calls.length).toBe(2));
      await waitFor(() => expect(result.current.groups[0].conversations.length).toBe(depth));
      await act(async () => {});
      expect(result.current.groups[0].conversations).toHaveLength(depth);
    }
  });

  it("an expanded persona group does not deepen by its riding result threads and run log on each refetch", async () => {
    const riders = [
      { ...conv("d1"), automation_run_id: "r1" },
      { ...conv("d2"), automation_run_id: "r2" },
      { ...conv("d3"), automation_run_id: "r3" },
    ];
    const log = { ...conv("log"), is_monitoring: true, automation_id: "b1" };
    const plain = Array.from({ length: 120 }, (_, i) => conv(`u${i}`));
    // The server's shape: `limit` plain rows, with the run log and the newest riders along.
    const page = (limit: number) => [log, ...riders, ...plain.slice(0, limit)];
    const fetchMock = vi.fn().mockImplementation((url: string) => {
      const limit = Number(new URL(String(url)).searchParams.get("limit"));
      if (url.includes("/groups/"))
        return json({ conversations: page(limit), next_cursor: "more" });
      return json([{ ...group([], "more", 124), conversations: page(limit) }]);
    });
    const client = makeClient(fetchMock);
    const { result, rerender } = renderHook(({ v }) => useConversationGroups(client, v), {
      initialProps: { v: 0 },
    });
    await waitFor(() => expect(result.current.groups).toHaveLength(1));
    await act(async () => {
      await result.current.expand("p:p1");
    });
    const plainCount = () =>
      result.current.groups[0].conversations.filter(
        (c) => c.automation_run_id == null && c.is_monitoring !== true
      ).length;
    const before = plainCount();
    for (const v of [1, 2, 3]) {
      fetchMock.mockClear();
      rerender({ v });
      await waitFor(() => expect(fetchMock.mock.calls.length).toBe(2));
      await act(async () => {});
      expect(plainCount()).toBe(before);
    }
  });

  it("an expanded group that emptied out is no longer expanded", async () => {
    let call = 0;
    const fetchMock = vi.fn().mockImplementation((url: string) => {
      if (url.includes("/groups/")) return json({ conversations: [conv("a")], next_cursor: null });
      call += 1;
      return json(call === 1 ? [group(["a"], "cur", 2)] : []);
    });
    const client = makeClient(fetchMock);
    const { result, rerender } = renderHook(({ v }) => useConversationGroups(client, v), {
      initialProps: { v: 0 },
    });
    await waitFor(() => expect(result.current.groups).toHaveLength(1));
    await act(async () => {
      await result.current.expand("p:p1");
    });
    rerender({ v: 1 });
    await waitFor(() => expect(result.current.groups).toHaveLength(0));
    expect(result.current.expanded.size).toBe(0);
  });

  it("deleteGroup calls the scoped delete, refetches, and returns what was removed", async () => {
    let deleted = false;
    const fetchMock = vi.fn().mockImplementation((url: string, init?: RequestInit) => {
      if (init?.method === "DELETE") {
        deleted = true;
        return json({ deleted_count: 2, deleted_ids: ["a", "b"] });
      }
      return json(deleted ? [] : [group(["a", "b"], null)]);
    });
    const client = makeClient(fetchMock);
    const { result } = renderHook(() => useConversationGroups(client));
    await waitFor(() => expect(result.current.groups).toHaveLength(1));

    let outcome: Awaited<ReturnType<typeof result.current.deleteGroup>> = null;
    await act(async () => {
      outcome = await result.current.deleteGroup("p:p1", 2);
    });

    expect(outcome).toEqual({ deleted_count: 2, deleted_ids: ["a", "b"] });
    const del = fetchMock.mock.calls.find((c) => c[1]?.method === "DELETE");
    expect(String(del?.[0])).toBe("http://test/api/conversations/groups/p%3Ap1?expected_count=2");
    expect(result.current.groups).toHaveLength(0);
  });
});
