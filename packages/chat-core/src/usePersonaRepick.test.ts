/**
 * The in-conversation persona re-pick. Sociable: a REAL
 * `createClient`, the real `useConversation` + `usePersonaRepick` hooks and
 * the real `conversationPersonaBlock` rule, mocking only `fetch` with a
 * URL-routing fake whose conversation detail changes once the PUT lands.
 */
import { createClient } from "@collhive/api-client";
import { act, renderHook, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { conversationPersonaBlock } from "./personaSelection";
import { useConversation } from "./useConversation";
import { REPICK_FAILED_MESSAGE, usePersonaRepick } from "./usePersonaRepick";

function makeClient(fetchMock: typeof fetch) {
  return createClient({
    baseUrl: "http://test",
    getToken: () => "test-token",
    transport: { fetch: fetchMock },
  });
}

function json(body: unknown, status = 200) {
  return Promise.resolve(new Response(JSON.stringify(body), { status }));
}

const DEAD = { id: "p-dead", name: "Gone", icon_url: null, available: false };
const FRESH = { id: "p-fresh", name: "Fresh", icon_url: null, available: true };
const OTHER = { id: "p-other", name: "Other", icon_url: null, available: true };

function detail(personas: unknown[]) {
  return {
    id: "conv-1",
    created_at: "2026-09-29T09:00:00Z",
    last_message_at: "2026-09-29T09:00:00Z",
    message_count: 2,
    title: "old thread",
    pinned: false,
    personas,
    automation_id: null,
    automation_run_id: null,
    branched_from_automation_id: null,
    branched_from_automation_name: null,
    messages: [],
  };
}

/** A backend whose conversation has dropped out until a PUT replaces its selection. */
function makeBackend(putResponse?: { status: number; body: unknown }) {
  let personas: unknown[] = [DEAD];
  const puts: { url: string; body: unknown }[] = [];
  const fetchMock = vi.fn().mockImplementation((url: string, init?: RequestInit) => {
    if (url.endsWith("/api/conversations/conv-1/personas") && init?.method === "PUT") {
      const body = JSON.parse(String(init.body));
      puts.push({ url, body });
      if (putResponse) return json(putResponse.body, putResponse.status);
      const byId: Record<string, unknown> = { "p-fresh": FRESH, "p-other": OTHER };
      personas = body.persona_ids.map((id: string) => byId[id]);
      return json({ personas, turn_allowed: true });
    }
    if (url.endsWith("/api/conversations/conv-1")) return json(detail(personas));
    return json({ detail: "not found" }, 404);
  });
  return { fetchMock, puts };
}

function renderScreenLike(client: ReturnType<typeof makeClient>, conversationId = "conv-1") {
  return renderHook(
    ({ id }) => {
      const conv = useConversation(client, id);
      const repick = usePersonaRepick(client, id, () => conv.refetch());
      const block = conversationPersonaBlock(id, conv.detail?.personas);
      return { conv, repick, block };
    },
    { initialProps: { id: conversationId as string | null } }
  );
}

describe("usePersonaRepick", () => {
  it("re-picks a dropped-out conversation: PUT in pick order, re-read, block lifts", async () => {
    const { fetchMock, puts } = makeBackend();
    const client = makeClient(fetchMock as unknown as typeof fetch);
    const { result } = renderScreenLike(client);

    await waitFor(() => expect(result.current.block).toBe("dropped_out"));
    expect(result.current.repick.open).toBe(false);

    act(() => result.current.repick.start());
    expect(result.current.repick.open).toBe(true);
    act(() => result.current.repick.toggle("p-other"));
    act(() => result.current.repick.toggle("p-fresh"));
    act(() => result.current.repick.toggle("p-other"));
    act(() => result.current.repick.toggle("p-other"));
    expect(result.current.repick.selectedIds).toEqual(["p-fresh", "p-other"]);

    await act(async () => {
      await result.current.repick.submit();
    });

    expect(puts).toEqual([
      {
        url: "http://test/api/conversations/conv-1/personas",
        body: { persona_ids: ["p-fresh", "p-other"] },
      },
    ]);
    expect(result.current.block).toBeNull();
    expect(result.current.conv.detail?.personas?.map((p) => p.id)).toEqual(["p-fresh", "p-other"]);
    expect(result.current.repick.open).toBe(false);
    expect(result.current.repick.selectedIds).toEqual([]);
    expect(result.current.repick.error).toBeNull();
  });

  it("does nothing on submit with no persona picked", async () => {
    const { fetchMock, puts } = makeBackend();
    const client = makeClient(fetchMock as unknown as typeof fetch);
    const { result } = renderScreenLike(client);
    await waitFor(() => expect(result.current.block).toBe("dropped_out"));

    act(() => result.current.repick.start());
    await act(async () => {
      await result.current.repick.submit();
    });

    expect(puts).toEqual([]);
    expect(result.current.repick.open).toBe(true);
  });

  it("keeps the picker open with the server's detail on a 422", async () => {
    const detailText = "One of the selected personas is not available to you.";
    const { fetchMock } = makeBackend({ status: 422, body: { detail: detailText } });
    const client = makeClient(fetchMock as unknown as typeof fetch);
    const { result } = renderScreenLike(client);
    await waitFor(() => expect(result.current.block).toBe("dropped_out"));

    act(() => result.current.repick.start());
    act(() => result.current.repick.toggle("p-fresh"));
    await act(async () => {
      await result.current.repick.submit();
    });

    expect(result.current.repick.open).toBe(true);
    expect(result.current.repick.error).toBe(detailText);
    expect(result.current.repick.selectedIds).toEqual(["p-fresh"]);
    expect(result.current.block).toBe("dropped_out");
  });

  it("a generic failure shows the fallback message", async () => {
    const { fetchMock } = makeBackend({ status: 500, body: { detail: "boom" } });
    const client = makeClient(fetchMock as unknown as typeof fetch);
    const { result } = renderScreenLike(client);
    await waitFor(() => expect(result.current.block).toBe("dropped_out"));

    act(() => result.current.repick.start());
    act(() => result.current.repick.toggle("p-fresh"));
    await act(async () => {
      await result.current.repick.submit();
    });

    expect(result.current.repick.error).toBe(REPICK_FAILED_MESSAGE);
    expect(result.current.repick.open).toBe(true);
  });

  it("a 409 (selection usable again) closes the picker and re-reads the conversation", async () => {
    const { fetchMock } = makeBackend({ status: 409, body: { detail: "selection_fixed: …" } });
    const client = makeClient(fetchMock as unknown as typeof fetch);
    const { result } = renderScreenLike(client);
    await waitFor(() => expect(result.current.block).toBe("dropped_out"));
    const getsBefore = fetchMock.mock.calls.filter(([_u, i]) => !i?.method || i.method === "GET");

    act(() => result.current.repick.start());
    act(() => result.current.repick.toggle("p-fresh"));
    await act(async () => {
      await result.current.repick.submit();
    });

    const getsAfter = fetchMock.mock.calls.filter(([_u, i]) => !i?.method || i.method === "GET");
    expect(getsAfter.length).toBe(getsBefore.length + 1);
    expect(result.current.repick.open).toBe(false);
    expect(result.current.repick.error).toBeNull();
  });

  it("resets when the conversation changes", async () => {
    const { fetchMock } = makeBackend();
    const client = makeClient(fetchMock as unknown as typeof fetch);
    const { result, rerender } = renderScreenLike(client);
    await waitFor(() => expect(result.current.block).toBe("dropped_out"));

    act(() => result.current.repick.start());
    act(() => result.current.repick.toggle("p-fresh"));
    rerender({ id: null });

    expect(result.current.repick.open).toBe(false);
    expect(result.current.repick.selectedIds).toEqual([]);
  });
});
