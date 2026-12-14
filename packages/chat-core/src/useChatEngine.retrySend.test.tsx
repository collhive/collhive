/**
 * Sociable tests for useChatEngine — retrySend / handleInlineConnect attachment behaviour.
 *
 * retrySend() is the internal path used after OAuth consent completes
 * (handleInlineConnect) or after a quick consent popup succeeds.
 * It calls conn.send(text, detailedView, conversationId, ...) with no
 * `attachmentIds` option, unlike handleSend.
 *
 * The resend names the stored user
 * message in `retry_of` — the `user_message_id` the server sent on the
 * turn's `needs_consent` / `needs_credential` / `error` frame — so the
 * server re-runs that message, its stored attachments included, instead of
 * storing a second, file-less copy. The resent frame itself still carries
 * no attachments: the server reads them back.
 *
 * Only the two true external seams are faked:
 *   1. WebSocket transport (FakeWebSocket)
 *   2. fetch (HTTP calls during init)
 */

import { act, renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { PlatformAdapter } from "./adapter";
import { PlatformAdapterProvider } from "./adapter";
import { NO_SANDBOX_FILES } from "./attachmentFiles";
import { useChatEngine } from "./useChatEngine";

// ---------------------------------------------------------------------------
// FakeWebSocket — same structure as useChatEngine.test.tsx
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
    // The consent window hands back a one-time claim handle.
    openOAuthPopup: (_url) =>
      Promise.resolve({ closed: true as const, success: true, claimHandle: "claim-1" }),
    getDeclinedConsents: () => Promise.resolve({}),
    setDeclinedConsent: () => Promise.resolve(),
    clearDeclinedConsent: () => Promise.resolve(),
    getWorkspaceUrl: () => "http://localhost:8000",
    ...overrides,
  };
}

// ---------------------------------------------------------------------------
// Fake fetch for init()
// ---------------------------------------------------------------------------

let uploadCount = 0;

function makeFakeFetch(): typeof globalThis.fetch {
  return vi.fn((input: string | Request | URL, init?: RequestInit): Promise<Response> => {
    const url = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
    if (url.includes("/attachments") && init?.method === "POST") {
      return Promise.resolve(
        new Response(
          JSON.stringify({
            attachment_id: `up-${++uploadCount}`,
            filename: "x",
            media_type: "image/png",
            byte_size: 1,
          }),
          { status: 201, headers: { "Content-Type": "application/json" } }
        )
      );
    }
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
    // reportOauthDeclined — swallow
    if (url.includes("/api/oauth")) {
      return Promise.resolve(new Response("{}", { status: 200 }));
    }
    return Promise.resolve(new Response(JSON.stringify({ detail: "not found" }), { status: 404 }));
  });
}

// ---------------------------------------------------------------------------
// Wrapper
// ---------------------------------------------------------------------------

function wrapper(adapter: PlatformAdapter) {
  return function Wrapper({ children }: { children: ReactNode }) {
    return <PlatformAdapterProvider adapter={adapter}>{children}</PlatformAdapterProvider>;
  };
}

// ---------------------------------------------------------------------------
// bootHook
// ---------------------------------------------------------------------------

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
  uploadCount = 0;
  globalThis.fetch = makeFakeFetch();
});

afterEach(() => {
  globalThis.WebSocket = originalWebSocket;
  globalThis.fetch = originalFetch;
  vi.restoreAllMocks();
});

// ---------------------------------------------------------------------------
// Helper: extract chat message frames from sentFrames
// ---------------------------------------------------------------------------

function getChatFrames(ws: FakeWebSocket): Array<Record<string, unknown>> {
  return ws.sentFrames.filter(
    (f): f is Record<string, unknown> =>
      typeof f === "object" && f !== null && "message" in (f as object)
  );
}

// ---------------------------------------------------------------------------
// Tests
// ---------------------------------------------------------------------------

describe("useChatEngine — retrySend attachment behaviour", () => {
  it("handleSend includes attachments in the WS frame when attachments are staged", async () => {
    /**
     * Baseline: when the user sends via handleSend with a staged attachment,
     * the WS frame names its upload in attachment_ids.
     */
    const adapter = makeAdapter();
    const { result, ws } = await bootHook(adapter);

    // Stage a fake PNG attachment
    await act(async () => {
      result.current.attachFiles(
        [{ blob: new Blob(["hello"]), name: "test.png", type: "image/png", size: 5 }],
        NO_SANDBOX_FILES
      );
      result.current.setInputText("describe this image");
    });
    await waitFor(() => expect(result.current.attachments[0]?.state).toBe("ready"));

    // Send
    await act(async () => {
      result.current.handleSend();
    });

    const chatFrames = getChatFrames(ws);
    expect(chatFrames).toHaveLength(1);

    const frame = chatFrames[0];
    expect(frame.message).toBe("describe this image");
    // The upload's id is named; no base64 goes inline.
    expect(frame.attachment_ids).toEqual(["up-1"]);
    expect(frame.attachments).toBeUndefined();
  });

  it("retrySend (via handleInlineConnect) names the stored message in retry_of, re-uploading nothing", async () => {
    /**
     * The user sends a message with an image, the backend returns
     * needs_consent (carrying the stored message's id), the user grants
     * consent, and handleInlineConnect calls retrySend — the retried frame
     * names that message in `retry_of` and carries no
     * attachments: the server reuses the stored ones.
     */
    const adapter = makeAdapter();
    const { result, ws } = await bootHook(adapter);

    // Stage attachment and send original message.
    await act(async () => {
      result.current.attachFiles(
        [{ blob: new Blob(["hello"]), name: "test.png", type: "image/png", size: 5 }],
        NO_SANDBOX_FILES
      );
      result.current.setInputText("describe this image");
    });
    await waitFor(() => expect(result.current.attachments[0]?.state).toBe("ready"));

    // Send the original message (with attachment).
    await act(async () => {
      result.current.handleSend();
    });

    // Verify the original frame had attachments.
    const firstChatFrames = getChatFrames(ws);
    expect(firstChatFrames).toHaveLength(1);
    expect(firstChatFrames[0].attachment_ids).toEqual(["up-1"]);

    // Simulate the server responding with needs_consent.
    // This sets the turn to needs_consent status and exposes handleInlineConnect.
    await act(async () => {
      ws.triggerFrame({
        type: "needs_consent",
        mcp_server_id: "srv-1",
        mcp_server_name: "Google Calendar",
        reason: "initial",
        authorize_url: "https://oauth.example.com/auth",
        state: "state-abc",
        user_message_id: "msg-stored-1",
      });
    });

    // The hook should be in needs_consent state — call handleInlineConnect
    // which internally calls retrySend(lastOriginalMessageRef.current).
    // lastOriginalMessageRef.current was set to "describe this image" by handleSend.
    await act(async () => {
      await result.current.handleInlineConnect({
        mcp_server_id: "srv-1",
        mcp_server_name: "Google Calendar",
        reason: "initial",
        authorize_url: "https://oauth.example.com/auth",
        state: "state-abc",
        type: "needs_consent",
      });
    });

    const allChatFrames = getChatFrames(ws);
    // There should now be 2 chat frames: original + retry.
    expect(allChatFrames.length).toBeGreaterThanOrEqual(2);

    const retryFrame = allChatFrames[allChatFrames.length - 1];
    expect(retryFrame.message).toBe("describe this image");

    // The stored message is named; its attachments are reused
    // server-side, never re-sent.
    expect(retryFrame.retry_of).toBe("msg-stored-1");
    expect(retryFrame.attachments).toBeUndefined();
  });

  it("retrySend sends the correct original message text (not stale inputText)", async () => {
    /**
     * Verify that retrySend uses lastOriginalMessageRef (the text at the time
     * of the original handleSend), not the current inputText state.
     * handleSend clears inputText immediately after send; retrySend must
     * use the saved reference, not the (now-empty) input state.
     */
    const adapter = makeAdapter();
    const { result, ws } = await bootHook(adapter);

    await act(async () => {
      result.current.setInputText("my original question");
    });

    await act(async () => {
      result.current.handleSend();
    });

    // After handleSend, inputText is cleared.
    expect(result.current.inputText).toBe("");

    // Simulate needs_consent response.
    await act(async () => {
      ws.triggerFrame({
        type: "needs_consent",
        mcp_server_id: "srv-2",
        mcp_server_name: "Slack",
        reason: "initial",
        authorize_url: "https://oauth.example.com/auth",
        state: "state-xyz",
      });
    });

    await act(async () => {
      await result.current.handleInlineConnect({
        mcp_server_id: "srv-2",
        mcp_server_name: "Slack",
        reason: "initial",
        authorize_url: "https://oauth.example.com/auth",
        state: "state-xyz",
        type: "needs_consent",
      });
    });

    const allChatFrames = getChatFrames(ws);
    expect(allChatFrames.length).toBeGreaterThanOrEqual(2);

    const retryFrame = allChatFrames[allChatFrames.length - 1];
    // The retry must use the saved original text, not the cleared inputText.
    expect(retryFrame.message).toBe("my original question");
  });

  it("the automatic resend after a successful consent popup sends retry_of", async () => {
    const adapter = makeAdapter(); // openOAuthPopup resolves { success: true }
    const { result, ws } = await bootHook(adapter);

    await act(async () => {
      result.current.setInputText("import this statement");
    });
    await act(async () => {
      result.current.handleSend();
    });
    await act(async () => {
      ws.triggerFrame({
        type: "needs_consent",
        mcp_server_id: "srv-1",
        mcp_server_name: "Depot",
        reason: "initial",
        authorize_url: "https://oauth.example.com/auth",
        state: "s",
        user_message_id: "msg-42",
      });
    });

    await waitFor(() => expect(getChatFrames(ws)).toHaveLength(2));
    const [first, resend] = getChatFrames(ws);
    expect(first.retry_of).toBeUndefined();
    expect(resend.message).toBe("import this statement");
    expect(resend.retry_of).toBe("msg-42");
  });

  it("the resend after a credential sends retry_of", async () => {
    globalThis.fetch = vi.fn((input: string | Request | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
      if (url.includes("/api/me/tokens/") && init?.method === "PUT") {
        return Promise.resolve(new Response(null, { status: 204 }));
      }
      return makeFakeFetch()(input);
    }) as typeof globalThis.fetch;
    const adapter = makeAdapter();
    const { result, ws } = await bootHook(adapter);

    await act(async () => {
      result.current.setInputText("what's my ticket status?");
    });
    await act(async () => {
      result.current.handleSend();
    });
    await act(async () => {
      ws.triggerFrame({
        type: "needs_credential",
        mcp_server_id: "srv-cred-1",
        mcp_server_name: "Acme API",
        credential_scheme: "bearer",
        user_message_id: "msg-7",
      });
    });
    const turnId = result.current.turns[0].id;
    await act(async () => {
      await result.current.submitCredential(turnId, "srv-cred-1", "sk-token");
    });

    const frames = getChatFrames(ws);
    expect(frames).toHaveLength(2);
    expect(frames[1].retry_of).toBe("msg-7");
  });

  it("a new send clears the stored id, and a frame without one (an older server) resends text only", async () => {
    const adapter = makeAdapter({
      openOAuthPopup: () => Promise.resolve({ closed: true as const, success: false }),
    });
    const { result, ws } = await bootHook(adapter);
    const consent = {
      type: "needs_consent" as const,
      mcp_server_id: "srv-1",
      mcp_server_name: "Depot",
      reason: "initial" as const,
      authorize_url: "https://oauth.example.com/auth",
      state: "s",
    };

    // First prompt: the server names its stored message; the popup is declined.
    await act(async () => {
      result.current.setInputText("first");
    });
    await act(async () => {
      result.current.handleSend();
    });
    await act(async () => {
      ws.triggerFrame({ ...consent, user_message_id: "msg-first" });
    });

    // A new prompt, whose needs_consent frame carries no id.
    await act(async () => {
      result.current.setInputText("second");
    });
    await act(async () => {
      result.current.handleSend();
    });
    await act(async () => {
      ws.triggerFrame(consent);
    });
    await act(async () => {
      await result.current.handleInlineConnect(consent);
    });

    const frames = getChatFrames(ws);
    const resend = frames[frames.length - 1];
    expect(resend.message).toBe("second");
    expect(resend.retry_of).toBeUndefined();
  });

  it("does NOT auto-resend after consent when the paused prompt already wrote", async () => {
    const adapter = makeAdapter(); // openOAuthPopup resolves { success: true }
    const { result, ws } = await bootHook(adapter);

    await act(async () => {
      result.current.setInputText("bill them, then post to Slack");
    });
    await act(async () => {
      result.current.handleSend();
    });
    await act(async () => {
      ws.triggerFrame({
        type: "needs_consent",
        mcp_server_id: "srv-1",
        mcp_server_name: "Slack",
        reason: "initial",
        authorize_url: "https://oauth.example.com/auth",
        state: "s",
        user_message_id: "msg-9",
        retryable: true,
        wrote_tools: ["create_order (Inventory)"],
      });
    });

    await waitFor(() => expect(result.current.turns[0].status).toBe("consent_declined"));
    // Only the original prompt was ever sent — no silent re-run of the write.
    expect(getChatFrames(ws)).toHaveLength(1);
    expect(result.current.turns[0].errorDetail).toBe("Connected to Slack. Ask again to continue.");
    expect(result.current.inputDisabled).toBe(false);
  });

  it("auto-resends after consent as before when nothing was written", async () => {
    const adapter = makeAdapter();
    const { result, ws } = await bootHook(adapter);

    await act(async () => {
      result.current.setInputText("post to Slack");
    });
    await act(async () => {
      result.current.handleSend();
    });
    await act(async () => {
      ws.triggerFrame({
        type: "needs_consent",
        mcp_server_id: "srv-1",
        mcp_server_name: "Slack",
        reason: "initial",
        authorize_url: "https://oauth.example.com/auth",
        state: "s",
        user_message_id: "msg-10",
        retryable: true,
        wrote_tools: [],
      });
    });

    await waitFor(() => expect(getChatFrames(ws)).toHaveLength(2));
    expect(getChatFrames(ws)[1].retry_of).toBe("msg-10");
  });

  it("does NOT auto-resend after a credential when the paused prompt already wrote", async () => {
    globalThis.fetch = vi.fn((input: string | Request | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
      if (url.includes("/api/me/tokens/") && init?.method === "PUT") {
        return Promise.resolve(new Response(null, { status: 204 }));
      }
      return makeFakeFetch()(input);
    }) as typeof globalThis.fetch;
    const adapter = makeAdapter();
    const { result, ws } = await bootHook(adapter);

    await act(async () => {
      result.current.setInputText("bill them via Acme");
    });
    await act(async () => {
      result.current.handleSend();
    });
    await act(async () => {
      ws.triggerFrame({
        type: "needs_credential",
        mcp_server_id: "srv-cred-1",
        mcp_server_name: "Acme API",
        credential_scheme: "bearer",
        user_message_id: "msg-11",
        retryable: true,
        wrote_tools: ["create_order (Inventory)"],
      });
    });
    const turnId = result.current.turns[0].id;
    let submitResult: string | undefined = "unset";
    await act(async () => {
      submitResult = await result.current.submitCredential(turnId, "srv-cred-1", "sk-token");
    });

    expect(submitResult).toBeUndefined();
    expect(getChatFrames(ws)).toHaveLength(1);
    const turn = result.current.turns[0];
    expect(turn.id).toBe(turnId);
    expect(turn.status).toBe("consent_declined");
    expect(turn.errorDetail).toBe("Connected to Acme API. Ask again to continue.");
    expect(result.current.pending).toBe(false);
    expect(result.current.canSend).toBe(true);
  });
});
