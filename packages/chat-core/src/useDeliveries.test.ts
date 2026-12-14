/**
 * The strip/bridge lookup in `ChatScreen.tsx`
 * depends on the FULL set of the caller's deliveries being in the fetched
 * page — a delivery older than the caller's 20 most recent (the server
 * default) silently misses. `useDeliveries` now accepts an optional
 * `limit`, passed straight through to `GET /api/automations/deliveries`;
 * `ChatScreen.tsx` requests the server max instead of relying on the
 * default. This test proves the param actually reaches the HTTP request,
 * not just that a prop was threaded somewhere.
 */
import { createClient } from "@collhive/api-client";
import { renderHook, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { useDeliveries } from "./useDeliveries";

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

describe("useDeliveries — limit param", () => {
  it("passes no limit query param when none is given (server default applies)", async () => {
    const fetchMock = vi.fn().mockImplementation(() => jsonResponse([]));
    const client = makeClient(fetchMock as unknown as typeof fetch);

    renderHook(() => useDeliveries(client));

    await waitFor(() => expect(fetchMock).toHaveBeenCalled());
    const calledUrl = fetchMock.mock.calls[0][0] as string;
    expect(calledUrl).not.toContain("limit=");
  });

  it("passes the given limit through to GET /api/automations/deliveries", async () => {
    const fetchMock = vi.fn().mockImplementation(() => jsonResponse([]));
    const client = makeClient(fetchMock as unknown as typeof fetch);

    renderHook(() => useDeliveries(client, { limit: 100 }));

    await waitFor(() => expect(fetchMock).toHaveBeenCalled());
    const calledUrl = fetchMock.mock.calls[0][0] as string;
    expect(calledUrl).toContain("/api/automations/deliveries");
    expect(calledUrl).toContain("limit=100");
  });

  it("refetches when the limit prop itself changes", async () => {
    const fetchMock = vi.fn().mockImplementation(() => jsonResponse([]));
    const client = makeClient(fetchMock as unknown as typeof fetch);

    const { rerender } = renderHook(({ limit }) => useDeliveries(client, { limit }), {
      initialProps: { limit: 20 },
    });
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1));

    rerender({ limit: 100 });
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2));
    const secondUrl = fetchMock.mock.calls[1][0] as string;
    expect(secondUrl).toContain("limit=100");
  });
});
