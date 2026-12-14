/**
 * useChatEngine keeps the composer text per conversation in
 * the local user settings. Real hook, real adapter; only the WebSocket and
 * fetch seams are faked.
 */
import { act, renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { useState } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { PlatformAdapter } from "./adapter";
import { PlatformAdapterProvider } from "./adapter";
import { NO_SANDBOX_FILES } from "./attachmentFiles";
import {
  getComposerText,
  getLastConversation,
  NEW_CHAT_COMPOSER_KEY,
  setComposerText,
  setComposerUser,
  setLastConversation,
} from "./localUserSettings";
import { useChatEngine } from "./useChatEngine";

// ---------------------------------------------------------------------------
// Fake WebSocket
// ---------------------------------------------------------------------------

class FakeWebSocket {
  static lastInstance: FakeWebSocket | null = null;

  onopen: ((event: Event) => void) | null = null;
  onerror: ((event: Event) => void) | null = null;
  onclose: ((event: CloseEvent) => void) | null = null;
  onmessage: ((event: MessageEvent) => void) | null = null;

  readonly url: string;
  readonly sentFrames: Record<string, unknown>[] = [];

  constructor(url: string) {
    this.url = url;
    FakeWebSocket.lastInstance = this;
  }

  send(data: string) {
    try {
      this.sentFrames.push(JSON.parse(data));
    } catch {
      // ignore malformed
    }
  }

  close() {}

  triggerOpen() {
    this.onopen?.(new Event("open"));
  }

  triggerFrame(frame: unknown) {
    this.onmessage?.(new MessageEvent("message", { data: JSON.stringify(frame) }));
  }
}

// ---------------------------------------------------------------------------
// Minimal adapter / fetch fakes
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

function makeFakeFetch(): typeof globalThis.fetch {
  return vi.fn((input: string | Request | URL): Promise<Response> => {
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
  return { result, ws };
}

/** A controlled `conversationId`, switchable from the test. */
function useSwitchableEngine(initial: string | null, onSignOut: () => void = vi.fn()) {
  const [conversationId, setConversationId] = useState<string | null>(initial);
  const engine = useChatEngine(onSignOut, {
    conversationId,
    onConversationCreated: setConversationId,
  });
  return { ...engine, openConversation: setConversationId };
}

async function boot(initial: string | null = null, onSignOut: () => void = vi.fn()) {
  const { result } = renderHook(() => useSwitchableEngine(initial, onSignOut), {
    wrapper: wrapper(makeAdapter()),
  });
  await waitFor(() => expect(FakeWebSocket.lastInstance).not.toBeNull());
  await act(async () => {
    FakeWebSocket.lastInstance?.triggerOpen();
  });
  await waitFor(() => expect(result.current.wsStatus).toBe("open"));
  return { result, ws: FakeWebSocket.lastInstance as FakeWebSocket };
}

let originalWebSocket: typeof WebSocket;
let originalFetch: typeof fetch;

beforeEach(() => {
  localStorage.clear();
  originalWebSocket = globalThis.WebSocket;
  originalFetch = globalThis.fetch;
  // biome-ignore lint/suspicious/noExplicitAny: replacing the global for test purposes
  (globalThis as any).WebSocket = FakeWebSocket;
  FakeWebSocket.lastInstance = null;
  globalThis.fetch = makeFakeFetch();
});

afterEach(() => {
  globalThis.WebSocket = originalWebSocket;
  globalThis.fetch = originalFetch;
  vi.restoreAllMocks();
});

describe("useChatEngine - the composer text is kept per conversation (part 1)", () => {
  it("starts empty, then loads the open conversation's kept text after mount", async () => {
    setComposerUser("user-1"); // the user the fake /api/me answers with
    setComposerText("conv-1", "left over");
    const { result } = await boot("conv-1");
    await waitFor(() => expect(result.current.inputText).toBe("left over"));
  });

  it("keeps text under the open conversation and swaps it on a switch", async () => {
    const { result } = await boot("conv-1");
    act(() => result.current.setInputText("for one"));
    expect(getComposerText("conv-1")).toBe("for one");

    act(() => result.current.openConversation("conv-2"));
    await waitFor(() => expect(result.current.inputText).toBe(""));
    act(() => result.current.setInputText("for two"));

    act(() => result.current.openConversation("conv-1"));
    await waitFor(() => expect(result.current.inputText).toBe("for one"));
    expect(getComposerText("conv-2")).toBe("for two");
  });

  it("keeps New chat text under its own key", async () => {
    const { result } = await boot(null);
    act(() => result.current.setInputText("typed in new chat"));
    expect(getComposerText(null)).toBe("typed in new chat");
    expect(localStorage.getItem("collhive.user-settings")).toContain(NEW_CHAT_COMPOSER_KEY);
  });

  it("a send in New chat clears the entry and carries nothing over to the conversation it creates", async () => {
    const { result, ws } = await boot(null);
    await act(async () => {
      result.current.setSelectedPersonaIds(["persona-a"]);
      result.current.setInputText("first message");
    });
    await act(async () => {
      result.current.handleSend();
    });
    await waitFor(() => expect(ws.sentFrames.length).toBeGreaterThan(0));
    expect(getComposerText(null)).toBe("");

    await act(async () => {
      ws.triggerFrame({ type: "conversation_created", conversation_id: "conv-9" });
    });
    await waitFor(() => expect(result.current.inputText).toBe(""));
    expect(getComposerText("conv-9")).toBe("");
    expect(localStorage.getItem("collhive.user-settings") ?? "").not.toContain("first message");
  });

  it("text typed while the first turn runs follows the conversation it creates", async () => {
    const { result, ws } = await boot(null);
    await act(async () => {
      result.current.setSelectedPersonaIds(["persona-a"]);
      result.current.setInputText("first message");
    });
    await act(async () => {
      result.current.handleSend();
    });
    act(() => result.current.setInputText("next thought"));
    await act(async () => {
      ws.triggerFrame({ type: "conversation_created", conversation_id: "conv-9" });
    });
    await waitFor(() => expect(getComposerText("conv-9")).toBe("next thought"));
    expect(getComposerText(null)).toBe("");
    expect(result.current.inputText).toBe("next thought");
  });

  it("a send clears the conversation's entry", async () => {
    const { result, ws } = await boot("conv-1");
    await act(async () => {
      result.current.setInputText("to send");
    });
    expect(getComposerText("conv-1")).toBe("to send");
    await act(async () => {
      result.current.handleSend();
    });
    await waitFor(() => expect(ws.sentFrames.length).toBeGreaterThan(0));
    expect(getComposerText("conv-1")).toBe("");
  });

  it("setInputText can target another conversation's entry (a skill load leaves one for New chat)", async () => {
    const { result } = await boot("conv-1");
    act(() => result.current.setInputText("keep me"));
    setComposerText(null, "stale new chat text");
    act(() => result.current.setInputText("", null));
    expect(getComposerText("conv-1")).toBe("keep me");
    expect(getComposerText(null)).toBe("");
  });

  it("a later New chat -> that conversation switch is a plain switch: its own text stays, New chat's is not carried over", async () => {
    const { result, ws } = await boot(null);
    await act(async () => {
      result.current.setSelectedPersonaIds(["persona-a"]);
      result.current.setInputText("first message");
    });
    await act(async () => {
      result.current.handleSend();
    });
    await act(async () => {
      ws.triggerFrame({ type: "conversation_created", conversation_id: "conv-9" });
    });
    await waitFor(() => expect(result.current.wsStatus).toBe("open"));

    act(() => result.current.setInputText("conv-9's own text"));
    act(() => result.current.openConversation(null));
    await waitFor(() => expect(result.current.inputText).toBe(""));
    act(() => result.current.setInputText("typed in New chat"));

    act(() => result.current.openConversation("conv-9"));
    await waitFor(() => expect(result.current.inputText).toBe("conv-9's own text"));
    expect(getComposerText("conv-9")).toBe("conv-9's own text");
    expect(getComposerText(null)).toBe("typed in New chat");
  });

  it("files attached in a later New chat are discarded when moving to that conversation", async () => {
    const baseFetch = makeFakeFetch();
    let n = 0;
    globalThis.fetch = vi.fn((input: string | Request | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
      if (url.includes("/attachments") && init?.method === "POST") {
        n += 1;
        return Promise.resolve(
          new Response(
            JSON.stringify({
              attachment_id: `up-${n}`,
              filename: "x",
              media_type: "image/png",
              byte_size: 1,
            }),
            { status: 201 }
          )
        );
      }
      if (init?.method === "DELETE") return Promise.resolve(new Response(null, { status: 204 }));
      return baseFetch(input, init);
    }) as unknown as typeof fetch;

    const { result, ws } = await boot(null);
    await act(async () => {
      result.current.setSelectedPersonaIds(["persona-a"]);
      result.current.setInputText("first message");
    });
    await act(async () => {
      result.current.handleSend();
    });
    await act(async () => {
      ws.triggerFrame({ type: "conversation_created", conversation_id: "conv-9" });
    });
    act(() => result.current.openConversation(null));
    await waitFor(() => expect(result.current.inputText).toBe(""));

    await act(async () => {
      result.current.attachFiles(
        [
          {
            blob: new Blob(["d"], { type: "image/png" }),
            name: "a.png",
            type: "image/png",
            size: 1,
          },
        ],
        NO_SANDBOX_FILES
      );
    });
    await waitFor(() => expect(result.current.attachments[0]?.state).toBe("ready"));

    act(() => result.current.openConversation("conv-9"));
    await waitFor(() => expect(result.current.attachments).toHaveLength(0));
  });

  it("signOut forgets the signed-in user's kept text, then signs out", async () => {
    const onSignOut = vi.fn();
    const { result } = await boot("conv-1", onSignOut);
    act(() => result.current.setInputText("unsent"));
    expect(getComposerText("conv-1")).toBe("unsent");
    await act(async () => {
      await result.current.signOut();
    });
    expect(getComposerText("conv-1")).toBe("");
    expect(localStorage.getItem("collhive.user-settings") ?? "").not.toContain("unsent");
    expect(onSignOut).toHaveBeenCalledOnce();
  });

  it("signOut forgets the user's last conversation", async () => {
    const { result } = await boot("conv-1");
    await waitFor(() => expect(result.current.me?.id).toBe("user-1"));
    setLastConversation("user-1", "conv-1");
    setLastConversation("someone-else", "conv-9");
    await act(async () => {
      await result.current.signOut();
    });
    expect(getLastConversation("user-1")).toBeNull();
    expect(getLastConversation("someone-else")).toBe("conv-9");
  });

  it("a 401 (session expired) signs the app out but KEEPS the user's kept text", async () => {
    const baseFetch = makeFakeFetch();
    globalThis.fetch = vi.fn((input: string | Request | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
      if (url.includes("/attachments") && init?.method === "POST") {
        return Promise.resolve(
          new Response(JSON.stringify({ detail: "expired" }), { status: 401 })
        );
      }
      return baseFetch(input, init);
    }) as unknown as typeof fetch;
    const onSignOut = vi.fn();
    const { result } = await boot("conv-1", onSignOut);
    act(() => result.current.setInputText("unsent across expiry"));

    await act(async () => {
      result.current.attachFiles(
        [
          {
            blob: new Blob(["d"], { type: "image/png" }),
            name: "a.png",
            type: "image/png",
            size: 1,
          },
        ],
        NO_SANDBOX_FILES
      );
    });
    await waitFor(() => expect(onSignOut).toHaveBeenCalled());
    expect(getComposerText("conv-1")).toBe("unsent across expiry");
  });
});
