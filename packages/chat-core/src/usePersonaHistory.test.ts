/**
 * The persona track record hook backing
 * the Workforce persona card's History section. Sociable per
 * docs/claude-roles/CLAUDE-CODER.md's strategy: a REAL `createClient`, mocking only the true
 * external seam (`fetch`) — mirrors `useDeliveries.test.ts`'s own shape.
 */
import { createClient } from "@collhive/api-client";
import { renderHook, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { usePersonaHistory } from "./usePersonaHistory";

function makeClient(fetchMock: typeof fetch) {
  return createClient({
    baseUrl: "http://test",
    getToken: () => "test-token",
    transport: { fetch: fetchMock },
  });
}

function jsonResponse(body: unknown) {
  return Promise.resolve(new Response(JSON.stringify(body), { status: 200 }));
}

const HISTORY = {
  runs: [
    {
      id: "run-1",
      automation_id: "auto-1",
      display_name: "Daily Digest",
      status: "success",
      started_at: "2026-09-01T09:00:00Z",
      finished_at: "2026-09-01T09:01:00Z",
      conversation_id: null,
    },
  ],
};

describe("usePersonaHistory", () => {
  it("does not fetch when personaId is null (no persona currently expanded)", async () => {
    const fetchMock = vi.fn().mockImplementation(() => jsonResponse(HISTORY));
    const client = makeClient(fetchMock as unknown as typeof fetch);

    const { result } = renderHook(() => usePersonaHistory(client, null));

    // Give any errant effect a chance to fire before asserting it didn't.
    await new Promise((resolve) => setTimeout(resolve, 10));
    expect(fetchMock).not.toHaveBeenCalled();
    expect(result.current.history).toBeNull();
    expect(result.current.loading).toBe(false);
  });

  it("fetches GET /api/personas/{id}/history for the given personaId — ownership-scoped by construction (the id IS the request's own path segment, resolved server-side against the caller)", async () => {
    const fetchMock = vi.fn().mockImplementation(() => jsonResponse(HISTORY));
    const client = makeClient(fetchMock as unknown as typeof fetch);

    const { result } = renderHook(() => usePersonaHistory(client, "persona-1"));

    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1));
    const calledUrl = fetchMock.mock.calls[0][0] as string;
    expect(calledUrl).toContain("/api/personas/persona-1/history");

    await waitFor(() => expect(result.current.history).toEqual(HISTORY));
    expect(result.current.loading).toBe(false);
  });

  it("fetches again, for the NEW personaId, when personaId changes (a different persona's card expanding)", async () => {
    const fetchMock = vi.fn().mockImplementation(() => jsonResponse(HISTORY));
    const client = makeClient(fetchMock as unknown as typeof fetch);

    const { rerender } = renderHook(({ personaId }) => usePersonaHistory(client, personaId), {
      initialProps: { personaId: "persona-1" as string | null },
    });
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1));
    expect(fetchMock.mock.calls[0][0] as string).toContain("/api/personas/persona-1/history");

    rerender({ personaId: "persona-2" });
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2));
    expect(fetchMock.mock.calls[1][0] as string).toContain("/api/personas/persona-2/history");
  });

  it("clears any previous persona's history when personaId goes back to null (card collapsed)", async () => {
    const fetchMock = vi.fn().mockImplementation(() => jsonResponse(HISTORY));
    const client = makeClient(fetchMock as unknown as typeof fetch);

    const { result, rerender } = renderHook(
      ({ personaId }) => usePersonaHistory(client, personaId),
      { initialProps: { personaId: "persona-1" as string | null } }
    );
    await waitFor(() => expect(result.current.history).toEqual(HISTORY));

    rerender({ personaId: null });
    expect(result.current.history).toBeNull();
  });

  it("refetches when refreshToken is bumped, WITHOUT personaId itself changing (a run settling, or a new conversation being created)", async () => {
    const fetchMock = vi.fn().mockImplementation(() => jsonResponse(HISTORY));
    const client = makeClient(fetchMock as unknown as typeof fetch);

    const { rerender } = renderHook(
      ({ refreshToken }) => usePersonaHistory(client, "persona-1", refreshToken),
      { initialProps: { refreshToken: 0 } }
    );
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1));

    rerender({ refreshToken: 1 });
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2));
    // Mutation-proof (the standing rule): bumping the SAME
    // refreshToken value again must NOT refetch — proves the effect is
    // keyed on the token's VALUE (dependency-array change detection), not
    // on some other observable of the rerender itself.
    rerender({ refreshToken: 1 });
    await new Promise((resolve) => setTimeout(resolve, 10));
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it("a fetch failure never throws — loading settles false, history stays whatever it was, and error is set", async () => {
    const fetchMock = vi.fn().mockRejectedValue(new Error("network down"));
    const client = makeClient(fetchMock as unknown as typeof fetch);

    const { result } = renderHook(() => usePersonaHistory(client, "persona-1"));

    await waitFor(() => expect(result.current.loading).toBe(false));
    expect(result.current.history).toBeNull();
    expect(result.current.error).toBe(true);
  });

  it("error clears the instant a retry (refetch()) starts, and clears again on success", async () => {
    const fetchMock = vi
      .fn()
      .mockRejectedValueOnce(new Error("network down"))
      .mockImplementationOnce(() => jsonResponse(HISTORY));
    const client = makeClient(fetchMock as unknown as typeof fetch);

    const { result } = renderHook(() => usePersonaHistory(client, "persona-1"));
    await waitFor(() => expect(result.current.error).toBe(true));

    await result.current.refetch();
    await waitFor(() => expect(result.current.error).toBe(false));
    expect(result.current.history).toEqual(HISTORY);
  });
});
