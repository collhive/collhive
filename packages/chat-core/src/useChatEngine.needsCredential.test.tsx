/**
 * Sociable tests for the `needs_credential` lifecycle.
 *
 * Mirrors `useChatEngine.retrySend.test.tsx`'s harness exactly (same
 * FakeWebSocket, same adapter/fetch fakes) — that file covers
 * `needs_consent`'s retry path; this one is the missing `needs_credential`
 * counterpart, which had no tests.
 *
 * A successful `submitCredential` used to leave the `needs_credential`
 * turn behind. `pending` counts that status, so `canSend` stayed `false`
 * forever after a successful submit — the composer bricked. The fix
 * mirrors `handleNeedsConsent`'s success branch: remove the turn before
 * retrying. These tests are red without that fix (see the last test in
 * each `describe` block, which asserts `canSend`/`pending` recover).
 *
 * Only the two true external seams are faked: WebSocket transport and fetch.
 */

import { act, renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { PlatformAdapter } from "./adapter";
import { PlatformAdapterProvider } from "./adapter";
import { useChatEngine } from "./useChatEngine";

// ---------------------------------------------------------------------------
// FakeWebSocket — same structure as useChatEngine.test.tsx / retrySend.test.tsx
// ---------------------------------------------------------------------------

class FakeWebSocket {
  static lastInstance: FakeWebSocket | null = null;

  onopen: ((event: Event) => void) | null = null;
  onerror: ((event: Event) => void) | null = null;
  onclose: ((event: CloseEvent) => void) | null = null;
  onmessage: ((event: MessageEvent) => void) | null = null;

  readonly url: string;
  readonly sentFrames: unknown[] = [];

  constructor(url: string) {
    this.url = url;
    FakeWebSocket.lastInstance = this;
  }

  send(data: string) {
    try {
      this.sentFrames.push(JSON.parse(data));
    } catch {
      this.sentFrames.push(data);
    }
  }

  close() {}

  triggerOpen() {
    this.onopen?.(new Event("open"));
  }

  triggerFrame(frame: unknown) {
    this.onmessage?.(new MessageEvent("message", { data: JSON.stringify(frame) }));
  }

  triggerClose(code = 1000) {
    this.onclose?.(new CloseEvent("close", { code, wasClean: code === 1000 }));
  }
}

// ---------------------------------------------------------------------------
// Minimal adapter
// ---------------------------------------------------------------------------

function makeAdapter(overrides: Partial<PlatformAdapter> = {}): PlatformAdapter {
  return {
    getAuthToken: () => Promise.resolve("test-token"),
    onAuthChange: (_cb) => () => {},
    openOAuthPopup: (_url) => Promise.resolve({ closed: true as const, success: true }),
    getDeclinedConsents: () => Promise.resolve({}),
    setDeclinedConsent: () => Promise.resolve(),
    clearDeclinedConsent: () => Promise.resolve(),
    getWorkspaceUrl: () => "http://localhost:8000",
    ...overrides,
  };
}

// ---------------------------------------------------------------------------
// Fake fetch for init() + PUT /api/me/tokens/{id}
// ---------------------------------------------------------------------------

let putCalls: Array<{ url: string; body: unknown }> = [];
let putStatus = 204;

function makeFakeFetch(): typeof globalThis.fetch {
  return vi.fn((input: string | Request | URL, init?: RequestInit): Promise<Response> => {
    const url = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
    if (url.includes("/api/tenant/config")) {
      return Promise.resolve(
        new Response(
          JSON.stringify({
            detailed_view_mode: "default_off",
            app_display_name: "CollHive",
            welcome_message: null,
            support_email: null,
          }),
          { status: 200, headers: { "Content-Type": "application/json" } }
        )
      );
    }
    if (url.includes("/api/me/tokens/")) {
      putCalls.push({ url, body: init?.body ? JSON.parse(init.body as string) : null });
      return Promise.resolve(
        new Response(putStatus === 204 ? null : JSON.stringify({ detail: "bad credential" }), {
          status: putStatus,
        })
      );
    }
    if (url.includes("/api/me")) {
      return Promise.resolve(
        new Response(
          JSON.stringify({
            id: "user-1",
            email: "user@example.com",
            display_name: "Test User",
            role: "user",
          }),
          { status: 200, headers: { "Content-Type": "application/json" } }
        )
      );
    }
    return Promise.resolve(new Response(JSON.stringify({ detail: "not found" }), { status: 404 }));
  });
}

// ---------------------------------------------------------------------------
// Wrapper / bootHook
// ---------------------------------------------------------------------------

function wrapper(adapter: PlatformAdapter) {
  return function Wrapper({ children }: { children: ReactNode }) {
    return <PlatformAdapterProvider adapter={adapter}>{children}</PlatformAdapterProvider>;
  };
}

async function bootHook(adapter: PlatformAdapter) {
  const onSignOut = vi.fn();
  const { result } = renderHook(() => useChatEngine(onSignOut), {
    wrapper: wrapper(adapter),
  });

  await waitFor(() => expect(FakeWebSocket.lastInstance).not.toBeNull());

  await act(async () => {
    FakeWebSocket.lastInstance?.triggerOpen();
  });

  await waitFor(() => expect(result.current.wsStatus).toBe("open"));

  const ws = FakeWebSocket.lastInstance as FakeWebSocket;
  return { result, onSignOut, ws };
}

function getChatFrames(ws: FakeWebSocket): Array<Record<string, unknown>> {
  return ws.sentFrames.filter(
    (f): f is Record<string, unknown> =>
      typeof f === "object" && f !== null && "message" in (f as object)
  );
}

// ---------------------------------------------------------------------------
// Setup / teardown
// ---------------------------------------------------------------------------

let originalWebSocket: typeof WebSocket;
let originalFetch: typeof fetch;

beforeEach(() => {
  originalWebSocket = globalThis.WebSocket;
  originalFetch = globalThis.fetch;
  // biome-ignore lint/suspicious/noExplicitAny: replacing global for tests
  (globalThis as any).WebSocket = FakeWebSocket;
  FakeWebSocket.lastInstance = null;
  putCalls = [];
  putStatus = 204;
  globalThis.fetch = makeFakeFetch();
});

afterEach(() => {
  globalThis.WebSocket = originalWebSocket;
  globalThis.fetch = originalFetch;
  vi.restoreAllMocks();
});

const CREDENTIAL_FRAME = {
  type: "needs_credential",
  mcp_server_id: "srv-cred-1",
  mcp_server_name: "Acme API",
  credential_scheme: "bearer",
};

// ---------------------------------------------------------------------------
// Tests
// ---------------------------------------------------------------------------

describe("useChatEngine — needs_credential lifecycle", () => {
  it("frame -> form state -> submit -> PUT -> retry -> done, and canSend recovers", async () => {
    const adapter = makeAdapter();
    const { result, ws } = await bootHook(adapter);

    await act(async () => {
      result.current.setInputText("what's my ticket status?");
    });
    await act(async () => {
      result.current.handleSend();
    });

    expect(result.current.canSend).toBe(false); // a turn is pending

    // Server signals it needs a per-user credential.
    await act(async () => {
      ws.triggerFrame(CREDENTIAL_FRAME);
    });

    // Turn state (the "form" half): status + credentialState set, exactly one turn.
    expect(result.current.turns).toHaveLength(1);
    expect(result.current.turns[0].status).toBe("needs_credential");
    expect(result.current.turns[0].credentialState).toEqual(CREDENTIAL_FRAME);
    expect(result.current.inputDisabled).toBe(true);

    const turnId = result.current.turns[0].id;

    // Submit (the "submit" half) — resolves to undefined (success).
    let submitResult: string | undefined;
    await act(async () => {
      submitResult = await result.current.submitCredential(turnId, "srv-cred-1", "sk-my-token");
    });
    expect(submitResult).toBeUndefined();

    // PUT went to the right URL with the right body.
    expect(putCalls).toHaveLength(1);
    expect(putCalls[0].url).toContain("/api/me/tokens/srv-cred-1");
    expect(putCalls[0].body).toEqual({ credential: "sk-my-token" });

    // The needs_credential turn must be GONE — not left behind.
    expect(result.current.turns.find((t) => t.id === turnId)).toBeUndefined();
    expect(result.current.inputDisabled).toBe(false);

    // Retry (the "retry" half) — the original text was resent as a NEW turn.
    const chatFrames = getChatFrames(ws);
    expect(chatFrames).toHaveLength(2);
    expect(chatFrames[1].message).toBe("what's my ticket status?");
    expect(result.current.turns).toHaveLength(1);
    const retriedTurnId = result.current.turns[0].id;
    expect(retriedTurnId).not.toBe(turnId);

    // Server answers the retried turn (the "done" half).
    await act(async () => {
      ws.triggerFrame({
        type: "response",
        content: "Your ticket is open.",
        turn_id: retriedTurnId,
      });
    });

    expect(result.current.turns[0].status).toBe("done");
    expect(result.current.turns[0].responseText).toBe("Your ticket is open.");

    // canSend/pending must recover — this is exactly what was broken.
    expect(result.current.pending).toBe(false);
    expect(result.current.canSend).toBe(true);
  });

  it("a failed submit keeps the turn in needs_credential and renders the error, without retrying", async () => {
    putStatus = 400;
    const adapter = makeAdapter();
    const { result, ws } = await bootHook(adapter);

    await act(async () => {
      result.current.setInputText("what's my ticket status?");
    });
    await act(async () => {
      result.current.handleSend();
    });
    await act(async () => {
      ws.triggerFrame(CREDENTIAL_FRAME);
    });

    const turnId = result.current.turns[0].id;
    const chatFramesBefore = getChatFrames(ws).length;

    let submitResult: string | undefined;
    await act(async () => {
      submitResult = await result.current.submitCredential(turnId, "srv-cred-1", "bad");
    });

    expect(submitResult).toContain("bad credential");
    // Turn is untouched — still needs_credential, no retry fired.
    expect(result.current.turns).toHaveLength(1);
    expect(result.current.turns[0].id).toBe(turnId);
    expect(result.current.turns[0].status).toBe("needs_credential");
    expect(getChatFrames(ws)).toHaveLength(chatFramesBefore);
  });

  it("dismissCredentialPrompt cancels the turn and canSend recovers", async () => {
    const adapter = makeAdapter();
    const { result, ws } = await bootHook(adapter);

    await act(async () => {
      result.current.setInputText("what's my ticket status?");
    });
    await act(async () => {
      result.current.handleSend();
    });
    await act(async () => {
      ws.triggerFrame(CREDENTIAL_FRAME);
    });

    expect(result.current.canSend).toBe(false);
    const turnId = result.current.turns[0].id;

    await act(async () => {
      result.current.dismissCredentialPrompt(turnId);
    });

    expect(result.current.turns).toHaveLength(1);
    expect(result.current.turns[0].id).toBe(turnId);
    expect(result.current.turns[0].status).toBe("error");
    expect(result.current.turns[0].errorDetail).toBe("Connection cancelled.");
    expect(result.current.inputDisabled).toBe(false);
    expect(result.current.pending).toBe(false);
    expect(result.current.canSend).toBe(true);
    // No PUT and no retry fired.
    expect(putCalls).toHaveLength(0);
  });
});

describe("useChatEngine — an invoked skill on a retry", () => {
  const SKILL = { id: "skill-renewals", displayName: "Renewals", personaName: "Account Desk" };

  it("a retry of a failed turn re-sends the same skill_id, though the chip has cleared", async () => {
    const { result, ws } = await bootHook(makeAdapter());

    await act(async () => {
      result.current.setInvokedSkill(SKILL);
      result.current.setInputText("summarise the renewal");
    });
    await act(async () => {
      result.current.handleSend();
    });
    expect(result.current.invokedSkill).toBeNull(); // one turn only
    await act(async () => {
      ws.triggerFrame(CREDENTIAL_FRAME);
    });

    const turnId = result.current.turns[0].id;
    await act(async () => {
      await result.current.submitCredential(turnId, "srv-cred-1", "sk-my-token");
    });

    const chatFrames = getChatFrames(ws);
    expect(chatFrames).toHaveLength(2);
    expect(chatFrames[0].skill_id).toBe("skill-renewals");
    expect(chatFrames[1].message).toBe("summarise the renewal");
    expect(chatFrames[1].skill_id).toBe("skill-renewals");
  });

  it("a retry after a later send with no skill carries none", async () => {
    const { result, ws } = await bootHook(makeAdapter());

    // Turn 1 invokes the skill and succeeds.
    await act(async () => {
      result.current.setInvokedSkill(SKILL);
      result.current.setInputText("summarise the renewal");
    });
    await act(async () => {
      result.current.handleSend();
    });
    await act(async () => {
      ws.triggerFrame({ type: "response", content: "Renewed in March." });
    });
    expect(result.current.turns[0].status).toBe("done");

    // Turn 2 has no skill and needs a credential; its retry carries none.
    await act(async () => {
      result.current.setInputText("and who owns it?");
    });
    await act(async () => {
      result.current.handleSend();
    });
    await act(async () => {
      ws.triggerFrame(CREDENTIAL_FRAME);
    });
    const turnId = result.current.turns[1].id;
    await act(async () => {
      await result.current.submitCredential(turnId, "srv-cred-1", "sk-my-token");
    });

    const chatFrames = getChatFrames(ws);
    expect(chatFrames).toHaveLength(3);
    expect(chatFrames[0].skill_id).toBe("skill-renewals");
    expect(chatFrames[1].skill_id).toBeUndefined();
    expect(chatFrames[2].message).toBe("and who owns it?");
    expect(chatFrames[2].skill_id).toBeUndefined();
  });
});
