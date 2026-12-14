/**
 * Sociable tests for useChatEngine - the reveal box's secrets.
 *
 * Real hook + real PlatformAdapter; only the WebSocket and `fetch` are faked. The closing
 * `response` frame and a stored message carry ids and labels only; the value is fetched on
 * Reveal from the owner-only route and dismiss drops the item.
 */
import { act, renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { PlatformAdapter } from "./adapter";
import { PlatformAdapterProvider } from "./adapter";
import { useChatEngine } from "./useChatEngine";

class FakeWebSocket {
  static lastInstance: FakeWebSocket | null = null;
  onopen: ((event: Event) => void) | null = null;
  onerror: ((event: Event) => void) | null = null;
  onclose: ((event: CloseEvent) => void) | null = null;
  onmessage: ((event: MessageEvent) => void) | null = null;
  readonly url: string;
  constructor(url: string) {
    this.url = url;
    FakeWebSocket.lastInstance = this;
  }
  send(_data: string) {}
  close() {}
  triggerOpen() {
    this.onopen?.(new Event("open"));
  }
  triggerFrame(frame: unknown) {
    this.onmessage?.(new MessageEvent("message", { data: JSON.stringify(frame) }));
  }
}

function makeAdapter(): PlatformAdapter {
  return {
    getAuthToken: () => Promise.resolve("test-token"),
    onAuthChange: (_cb) => () => {},
    openOAuthPopup: (_url) => Promise.resolve({ closed: true as const, success: true }),
    getDeclinedConsents: () => Promise.resolve({}),
    setDeclinedConsent: () => Promise.resolve(),
    clearDeclinedConsent: () => Promise.resolve(),
    getWorkspaceUrl: () => "http://localhost:8000",
  };
}

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });

const requests: { method: string; url: string }[] = [];
let revealStatus = 200;

function makeFakeFetch(): typeof globalThis.fetch {
  return vi.fn((input: string | Request | URL, init?: RequestInit): Promise<Response> => {
    const url = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
    const method = init?.method ?? (input instanceof Request ? input.method : "GET");
    requests.push({ method, url });
    if (url.includes("/api/tenant/config"))
      return Promise.resolve(
        json({ detailed_view_mode: "default_off", app_display_name: "CollHive" })
      );
    if (url.includes("/api/me"))
      return Promise.resolve(
        json({ id: "u1", email: "u@example.com", display_name: "U", role: "user" })
      );
    if (url.includes("/secrets/") && method === "GET")
      return Promise.resolve(
        revealStatus === 200 ? json({ id: "s1", value: "whsec_REAL" }) : json({}, revealStatus)
      );
    if (url.includes("/secrets/") && method === "DELETE")
      return Promise.resolve(new Response(null, { status: 204 }));
    return Promise.resolve(json({ detail: "not found" }, 404));
  });
}

let originalWebSocket: typeof WebSocket;
let originalFetch: typeof fetch;
beforeEach(() => {
  originalWebSocket = globalThis.WebSocket;
  originalFetch = globalThis.fetch;
  // biome-ignore lint/suspicious/noExplicitAny: replacing the global for test purposes
  (globalThis as any).WebSocket = FakeWebSocket;
  FakeWebSocket.lastInstance = null;
  requests.length = 0;
  revealStatus = 200;
  globalThis.fetch = makeFakeFetch();
});
afterEach(() => {
  globalThis.WebSocket = originalWebSocket;
  globalThis.fetch = originalFetch;
  vi.restoreAllMocks();
});

async function bootWithFrame(frame: Record<string, unknown>) {
  const adapter = makeAdapter();
  const { result } = renderHook(() => useChatEngine(vi.fn(), { conversationId: "conv-1" }), {
    wrapper: ({ children }: { children: ReactNode }) => (
      <PlatformAdapterProvider adapter={adapter}>{children}</PlatformAdapterProvider>
    ),
  });
  await waitFor(() => expect(FakeWebSocket.lastInstance).not.toBeNull());
  await act(async () => {
    FakeWebSocket.lastInstance?.triggerOpen();
  });
  await waitFor(() => expect(result.current.wsStatus).toBe("open"));
  await act(async () => {
    result.current.setInputText("set up a webhook automation");
  });
  await act(async () => {
    result.current.handleSend();
  });
  await waitFor(() => expect(result.current.turns).toHaveLength(1));
  await act(async () => {
    FakeWebSocket.lastInstance?.triggerFrame({
      ...frame,
      secrets: [
        {
          id: "s1",
          label: "Webhook secret for Daily digest",
          url: "https://collhive.example/api/webhooks/abc",
          auth_mode: "hmac",
          signature_header: "X-Sig",
        },
        { id: "s2", label: "Delivery signing secret for Daily digest" },
      ],
    });
  });
  await waitFor(() => expect(result.current.turns[0].status).not.toBe("pending"));
  return result;
}

const bootWithAnswer = () =>
  bootWithFrame({
    type: "response",
    content: "Done. Reveal the secret below.",
    message_id: "msg-9",
  });

describe("useChatEngine - the reveal box's secrets", () => {
  it("carries the response frame's items (ids and labels, no value) onto the turn", async () => {
    const result = await bootWithAnswer();
    const turn = result.current.turns[0];
    expect(turn.secrets?.map((s) => s.id)).toEqual(["s1", "s2"]);
    expect(turn.secrets?.[0]).toEqual({
      id: "s1",
      label: "Webhook secret for Daily digest",
      url: "https://collhive.example/api/webhooks/abc",
      authMode: "hmac",
      signatureHeader: "X-Sig",
    });
    expect(JSON.stringify(turn)).not.toContain("whsec_REAL");
    // Nothing was fetched for the value yet.
    expect(requests.some((r) => r.url.includes("/secrets/"))).toBe(false);
  });

  it("Reveal fetches the value from the owner-only route and does not keep it on the turn", async () => {
    const result = await bootWithAnswer();
    let value = "";
    await act(async () => {
      value = await result.current.revealSecret(result.current.turns[0].id, "s1");
    });
    expect(value).toBe("whsec_REAL");
    expect(
      requests.find((r) => r.url.endsWith("/api/conversations/conv-1/messages/msg-9/secrets/s1"))
        ?.method
    ).toBe("GET");
    expect(JSON.stringify(result.current.turns[0])).not.toContain("whsec_REAL");
  });

  it("a Reveal of an expired secret rejects", async () => {
    const result = await bootWithAnswer();
    revealStatus = 404;
    await expect(
      result.current.revealSecret(result.current.turns[0].id, "s1")
    ).rejects.toBeTruthy();
  });

  it("Dismiss deletes the secret, and the box reads unavailable once none is left", async () => {
    const result = await bootWithAnswer();
    await act(async () => {
      await result.current.dismissSecret(result.current.turns[0].id, "s1");
    });
    expect(
      requests.find((r) => r.method === "DELETE" && r.url.endsWith("/messages/msg-9/secrets/s1"))
    ).toBeTruthy();
    expect(result.current.turns[0].secrets?.map((s) => s.id)).toEqual(["s2"]);
    expect(result.current.turns[0].secretsUnavailable).toBeUndefined();
    await act(async () => {
      await result.current.dismissSecret(result.current.turns[0].id, "s2");
    });
    expect(result.current.turns[0].secrets).toBeUndefined();
    expect(result.current.turns[0].secretsUnavailable).toBe(true);
  });

  it("an error reply carries the box too (secrets minted before the turn failed or stopped)", async () => {
    const result = await bootWithFrame({
      type: "error",
      code: "stopped",
      detail: "Stopped.",
      message_id: "msg-9",
    });
    const turn = result.current.turns[0];
    expect(turn.status).toBe("error");
    expect(turn.secrets?.map((x) => x.id)).toEqual(["s1", "s2"]);
    expect(turn.messageId).toBe("msg-9");
    let value = "";
    await act(async () => {
      value = await result.current.revealSecret(turn.id, "s1");
    });
    expect(value).toBe("whsec_REAL");
  });
});
