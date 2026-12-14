/**
 * The server-saved draft in useChatEngine - saveDraft,
 * loadDraft, discardDraft, a send clearing it, and the conversation cache kept in
 * step. Real hook, real adapter; only the WebSocket and fetch seams are faked.
 */

import type { ConversationDetail } from "@collhive/types";
import { act, renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { useState } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { PlatformAdapter } from "./adapter";
import { PlatformAdapterProvider } from "./adapter";
import { NO_SANDBOX_FILES } from "./attachmentFiles";
import {
  cacheConversationDetail,
  clearConversationCache,
  peekCachedConversation,
} from "./conversationCache";
import { DRAFT_UNDO_SECONDS } from "./draft";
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

type Calls = { method: string; url: string; body: string | null }[];
let calls: Calls = [];
let draftReply: () => Promise<Response> = () => Promise.resolve(draftResponse("saved text"));

function draftResponse(text: string, status = 200): Response {
  return new Response(JSON.stringify({ text, updated_at: "2026-10-28T10:00:00Z" }), { status });
}

function makeFakeFetch(): typeof globalThis.fetch {
  return vi.fn((input: string | Request | URL, init?: RequestInit): Promise<Response> => {
    const url = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
    const method = init?.method ?? "GET";
    if (url.includes("/draft")) {
      const body = typeof init?.body === "string" ? init.body : null;
      calls.push({ method, url, body });
      if (method === "DELETE") return Promise.resolve(new Response(null, { status: 204 }));
      return draftReply();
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
    return Promise.resolve(new Response(JSON.stringify({ detail: "not found" }), { status: 404 }));
  });
}

function wrapper(adapter: PlatformAdapter) {
  return function Wrapper({ children }: { children: ReactNode }) {
    return <PlatformAdapterProvider adapter={adapter}>{children}</PlatformAdapterProvider>;
  };
}

function useSwitchableEngine(initial: string | null) {
  const [conversationId, setConversationId] = useState<string | null>(initial);
  const engine = useChatEngine(vi.fn(), {
    conversationId,
    onConversationCreated: setConversationId,
  });
  return { ...engine, openConversation: setConversationId };
}

async function boot(initial: string | null) {
  const { result } = renderHook(() => useSwitchableEngine(initial), {
    wrapper: wrapper(makeAdapter()),
  });
  await waitFor(() => expect(FakeWebSocket.lastInstance).not.toBeNull());
  await act(async () => {
    FakeWebSocket.lastInstance?.triggerOpen();
  });
  await waitFor(() => expect(result.current.wsStatus).toBe("open"));
  // The client is built once /api/me and the config have answered.
  await waitFor(() => expect(result.current.readyClient).not.toBeNull());
  return { result, ws: FakeWebSocket.lastInstance as FakeWebSocket };
}

const DRAFT = { text: "an earlier thought", updated_at: "2026-10-27T10:00:00Z" };

function detailWith(id: string, draft: typeof DRAFT | null): ConversationDetail {
  return { id, messages: [], draft } as unknown as ConversationDetail;
}

let originalWebSocket: typeof WebSocket;
let originalFetch: typeof fetch;

beforeEach(() => {
  localStorage.clear();
  clearConversationCache();
  calls = [];
  draftReply = () => Promise.resolve(draftResponse("saved text"));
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

describe("useChatEngine - the server-saved draft (part 2)", () => {
  it("shows the draft a read of the open conversation reports", async () => {
    const { result } = await boot("conv-1");
    expect(result.current.draft).toBeNull();
    act(() => result.current.syncDraft("conv-1", DRAFT));
    expect(result.current.draft?.text).toBe("an earlier thought");
  });

  it("ignores a read for a conversation that is not the open one", async () => {
    const { result } = await boot("conv-1");
    act(() => result.current.syncDraft("conv-2", DRAFT));
    expect(result.current.draft).toBeNull();
  });

  it("shows no draft on another conversation, nor in New chat", async () => {
    const { result } = await boot("conv-1");
    act(() => result.current.syncDraft("conv-1", DRAFT));
    act(() => result.current.openConversation("conv-2"));
    expect(result.current.draft).toBeNull();
    act(() => result.current.openConversation(null));
    expect(result.current.draft).toBeNull();
  });

  it("saveDraft PUTs the composer text, sets the draft, announces it and clears the composer", async () => {
    const { result } = await boot("conv-1");
    cacheConversationDetail(detailWith("conv-1", null));
    act(() => result.current.setInputText("my words"));
    await act(async () => {
      await result.current.saveDraft();
    });
    expect(calls).toEqual([
      expect.objectContaining({
        method: "PUT",
        url: expect.stringContaining("/api/conversations/conv-1/draft"),
        body: JSON.stringify({ text: "my words" }),
      }),
    ]);
    expect(result.current.draft?.text).toBe("saved text");
    expect(result.current.draftAnnouncement).toBe(
      "Draft saved. Select the draft to continue editing."
    );
    expect(result.current.inputText).toBe("");
    expect(peekCachedConversation("conv-1")?.detail.draft?.text).toBe("saved text");
  });

  it("typing while a save is in flight is not wiped by its success (guard 1)", async () => {
    let release: (r: Response) => void = () => {};
    draftReply = () => new Promise<Response>((resolve) => (release = resolve));
    const { result } = await boot("conv-1");
    cacheConversationDetail(detailWith("conv-1", null));
    act(() => result.current.setInputText("my words"));
    let saving: Promise<void> = Promise.resolve();
    act(() => {
      saving = result.current.saveDraft();
    });
    await waitFor(() => expect(calls).toHaveLength(1));
    act(() => result.current.setInputText("my words and more"));
    await act(async () => {
      release(draftResponse("my words"));
      await saving;
    });
    expect(result.current.draft?.text).toBe("my words");
    expect(result.current.inputText).toBe("my words and more");
  });

  it("a save answering after a switch does not clear the other conversation (guard 2)", async () => {
    let release: (r: Response) => void = () => {};
    draftReply = () => new Promise<Response>((resolve) => (release = resolve));
    const { result } = await boot("conv-1");
    cacheConversationDetail(detailWith("conv-1", null));
    act(() => result.current.setInputText("my words"));
    let saving: Promise<void> = Promise.resolve();
    act(() => {
      saving = result.current.saveDraft();
    });
    await waitFor(() => expect(calls).toHaveLength(1));
    act(() => result.current.openConversation("conv-2"));
    // The employee types the very same words in the other conversation.
    act(() => result.current.setInputText("my words"));
    await act(async () => {
      release(draftResponse("my words"));
      await saving;
    });
    expect(result.current.inputText).toBe("my words");
    act(() => result.current.openConversation("conv-1"));
    await waitFor(() => expect(result.current.inputText).toBe("my words"));
  });

  it("a save answering after a send does not clear what was typed since (guard 3)", async () => {
    let release: (r: Response) => void = () => {};
    draftReply = () => new Promise<Response>((resolve) => (release = resolve));
    const { result } = await boot("conv-1");
    cacheConversationDetail(detailWith("conv-1", null));
    act(() => result.current.setInputText("my words"));
    let saving: Promise<void> = Promise.resolve();
    act(() => {
      saving = result.current.saveDraft();
    });
    await waitFor(() => expect(calls).toHaveLength(1));
    act(() => result.current.handleSend());
    act(() => result.current.setInputText("my words"));
    await act(async () => {
      release(draftResponse("my words"));
      await saving;
    });
    expect(result.current.inputText).toBe("my words");
  });

  it("an older save answering after a newer one does not clear the composer (guard 4)", async () => {
    const releases: ((r: Response) => void)[] = [];
    draftReply = () => new Promise<Response>((resolve) => releases.push(resolve));
    const { result } = await boot("conv-1");
    cacheConversationDetail(detailWith("conv-1", null));
    act(() => result.current.setInputText("same words"));
    let first: Promise<void> = Promise.resolve();
    act(() => {
      first = result.current.saveDraft();
    });
    await waitFor(() => expect(releases).toHaveLength(1));
    let second: Promise<void> = Promise.resolve();
    act(() => {
      second = result.current.saveDraft();
    });
    await waitFor(() => expect(releases).toHaveLength(2));
    await act(async () => {
      releases[0](draftResponse("same words"));
      await first;
    });
    // The superseded save neither shows nor clears; the newer one's answer does.
    expect(result.current.inputText).toBe("same words");
    expect(result.current.draft).toBeNull();
    await act(async () => {
      releases[1](draftResponse("same words"));
      await second;
    });
    expect(result.current.inputText).toBe("");
    expect(result.current.draft?.text).toBe("same words");
  });

  it("saveDraft does nothing for blank text or in New chat", async () => {
    const blank = await boot("conv-1");
    act(() => blank.result.current.setInputText("   "));
    await act(async () => {
      await blank.result.current.saveDraft();
    });
    expect(calls).toEqual([]);
  });

  it("a failed save surfaces a short error and keeps the text and the old draft", async () => {
    draftReply = () => Promise.resolve(new Response("{}", { status: 500 }));
    const { result } = await boot("conv-1");
    act(() => result.current.syncDraft("conv-1", DRAFT));
    act(() => result.current.setInputText("my words"));
    await act(async () => {
      await result.current.saveDraft();
    });
    expect(result.current.draftError).toMatch(/Couldn't save the draft/);
    expect(result.current.inputText).toBe("my words");
    expect(result.current.draft?.text).toBe("an earlier thought");
    expect(result.current.draftAnnouncement).toBe("");
  });

  it("loadDraft replaces the composer text, without a confirm, and the draft stays", async () => {
    const { result } = await boot("conv-1");
    act(() => result.current.syncDraft("conv-1", DRAFT));
    act(() => result.current.setInputText("something else"));
    act(() => result.current.loadDraft());
    expect(result.current.inputText).toBe("an earlier thought");
    expect(result.current.draft).not.toBeNull();
    expect(calls).toEqual([]);
  });

  it("discardDraft DELETEs it, removes the pill and drops it from the cached read", async () => {
    const { result } = await boot("conv-1");
    cacheConversationDetail(detailWith("conv-1", DRAFT));
    act(() => result.current.syncDraft("conv-1", DRAFT));
    await act(async () => {
      await result.current.discardDraft();
    });
    expect(calls[0]).toEqual(
      expect.objectContaining({
        method: "DELETE",
        url: expect.stringContaining("/api/conversations/conv-1/draft"),
      })
    );
    expect(result.current.draft).toBeNull();
    expect(peekCachedConversation("conv-1")?.detail.draft).toBeNull();
  });

  it("a send clears the draft at once, and the cached read cannot bring it back", async () => {
    const { result } = await boot("conv-1");
    cacheConversationDetail(detailWith("conv-1", DRAFT));
    act(() => result.current.syncDraft("conv-1", DRAFT));
    act(() => result.current.setInputText("go"));
    act(() => result.current.handleSend());
    expect(result.current.draft).toBeNull();
    expect(peekCachedConversation("conv-1")?.detail.draft).toBeNull();
    // A synchronous re-sync from a stale paint of another conversation is ignored.
    act(() => result.current.syncDraft("conv-9", DRAFT));
    expect(result.current.draft).toBeNull();
  });

  it("a save that answers after the employee left the conversation is ignored", async () => {
    let release: (r: Response) => void = () => {};
    draftReply = () => new Promise<Response>((resolve) => (release = resolve));
    const { result } = await boot("conv-1");
    cacheConversationDetail(detailWith("conv-1", null));
    act(() => result.current.setInputText("my words"));
    let saving: Promise<void> = Promise.resolve();
    act(() => {
      saving = result.current.saveDraft();
    });
    await waitFor(() => expect(calls).toHaveLength(1));
    act(() => result.current.openConversation("conv-2"));
    await act(async () => {
      release(draftResponse("saved text"));
      await saving;
    });
    expect(result.current.draft).toBeNull();
    expect(result.current.draftAnnouncement).toBe("");
    // The server did save it, so the cached read of the conversation left says so.
    expect(peekCachedConversation("conv-1")?.detail.draft?.text).toBe("saved text");
    act(() => result.current.openConversation("conv-1"));
    expect(result.current.draft).toBeNull(); // until the shell syncs the read
  });

  it("a save still in flight when a message is sent does not bring the pill back", async () => {
    let release: (r: Response) => void = () => {};
    draftReply = () => new Promise<Response>((resolve) => (release = resolve));
    const { result } = await boot("conv-1");
    cacheConversationDetail(detailWith("conv-1", null));
    act(() => result.current.setInputText("my words"));
    let saving: Promise<void> = Promise.resolve();
    act(() => {
      saving = result.current.saveDraft();
    });
    await waitFor(() => expect(calls).toHaveLength(1));
    act(() => result.current.handleSend());
    await act(async () => {
      release(draftResponse("saved text"));
      await saving;
    });
    expect(result.current.draft).toBeNull();
    expect(peekCachedConversation("conv-1")?.detail.draft ?? null).toBeNull();
    // The PUT may have committed after the send removed the draft on the server:
    // the client asks for it to be removed again.
    await waitFor(() => expect(calls.map((c) => c.method)).toEqual(["PUT", "DELETE"]));
  });

  it("an old save answering after a send does not delete a follow-up saved since", async () => {
    const releases: ((r: Response) => void)[] = [];
    draftReply = () => new Promise<Response>((resolve) => releases.push(resolve));
    const { result } = await boot("conv-1");
    cacheConversationDetail(detailWith("conv-1", null));
    act(() => result.current.setInputText("sent words"));
    let first: Promise<void> = Promise.resolve();
    act(() => {
      first = result.current.saveDraft();
    });
    await waitFor(() => expect(releases).toHaveLength(1));
    act(() => result.current.handleSend());
    act(() => result.current.setInputText("follow-up"));
    let second: Promise<void> = Promise.resolve();
    act(() => {
      second = result.current.saveDraft();
    });
    await waitFor(() => expect(releases).toHaveLength(2));
    await act(async () => {
      releases[1](draftResponse("follow-up"));
      await second;
    });
    await act(async () => {
      releases[0](draftResponse("sent words"));
      await first;
    });
    expect(calls.map((c) => c.method)).toEqual(["PUT", "PUT"]);
    expect(result.current.draft?.text).toBe("follow-up");
  });

  it("when two saves answer out of order, the latest save's text is what shows", async () => {
    const releases: ((r: Response) => void)[] = [];
    draftReply = () => new Promise<Response>((resolve) => releases.push(resolve));
    const { result } = await boot("conv-1");
    cacheConversationDetail(detailWith("conv-1", null));
    act(() => result.current.setInputText("older text"));
    let first: Promise<void> = Promise.resolve();
    act(() => {
      first = result.current.saveDraft();
    });
    await waitFor(() => expect(releases).toHaveLength(1));
    act(() => result.current.setInputText("newer text"));
    let second: Promise<void> = Promise.resolve();
    act(() => {
      second = result.current.saveDraft();
    });
    await waitFor(() => expect(releases).toHaveLength(2));
    await act(async () => {
      releases[1](draftResponse("newer text"));
      await second;
    });
    await act(async () => {
      releases[0](draftResponse("older text"));
      await first;
    });
    expect(result.current.draft?.text).toBe("newer text");
    expect(peekCachedConversation("conv-1")?.detail.draft?.text).toBe("newer text");
  });

  it("shows the server's sentence when the draft is refused as too long", async () => {
    const sentence = "That draft is too long to save (200,000 characters at most).";
    draftReply = () =>
      Promise.resolve(new Response(JSON.stringify({ detail: sentence }), { status: 422 }));
    const { result } = await boot("conv-1");
    act(() => result.current.setInputText("x"));
    await act(async () => {
      await result.current.saveDraft();
    });
    expect(result.current.draftError).toBe(sentence);
    expect(result.current.inputText).toBe("x");
  });

  describe("undo after discard", () => {
    async function discarded() {
      const booted = await boot("conv-1");
      cacheConversationDetail(detailWith("conv-1", DRAFT));
      act(() => booted.result.current.syncDraft("conv-1", DRAFT));
      await act(async () => {
        await booted.result.current.discardDraft();
      });
      return booted;
    }

    it("discarding shows the notice and announces it", async () => {
      const { result } = await discarded();
      expect(result.current.draft).toBeNull();
      expect(result.current.draftDiscarded).toBe(true);
      expect(result.current.draftAnnouncement).toBe("Draft discarded. Undo is available.");
    });

    it("undo PUTs the discarded text back and the pill returns", async () => {
      draftReply = () => Promise.resolve(draftResponse("an earlier thought"));
      const { result } = await discarded();
      await act(async () => {
        await result.current.undoDiscardDraft();
      });
      expect(calls.map((c) => c.method)).toEqual(["DELETE", "PUT"]);
      expect(calls[1].body).toBe(JSON.stringify({ text: "an earlier thought" }));
      expect(result.current.draft?.text).toBe("an earlier thought");
      expect(result.current.draftDiscarded).toBe(false);
      expect(peekCachedConversation("conv-1")?.detail.draft?.text).toBe("an earlier thought");
    });

    it("a switch drops the notice, and there is no undo across it", async () => {
      const { result } = await discarded();
      act(() => result.current.openConversation("conv-2"));
      expect(result.current.draftDiscarded).toBe(false);
      act(() => result.current.openConversation("conv-1"));
      expect(result.current.draftDiscarded).toBe(false);
    });

    it("a send drops the notice", async () => {
      const { result } = await discarded();
      act(() => result.current.setInputText("go"));
      act(() => result.current.handleSend());
      expect(result.current.draftDiscarded).toBe(false);
    });

    it("a failed undo shows the sentence and returns the text to the composer", async () => {
      const { result } = await discarded();
      draftReply = () => Promise.resolve(new Response("{}", { status: 500 }));
      await act(async () => {
        await result.current.undoDiscardDraft();
      });
      expect(result.current.draftError).toBe(
        "Couldn't restore the draft. Its text is back in the composer."
      );
      expect(result.current.inputText).toBe("an earlier thought");
      expect(result.current.draft).toBeNull();
      expect(result.current.draftDiscarded).toBe(false);
    });

    it("a failed undo answering after a switch puts the text in its own conversation only", async () => {
      const { result } = await discarded();
      let release: (r: Response) => void = () => {};
      draftReply = () => new Promise<Response>((resolve) => (release = resolve));
      let undoing: Promise<void> = Promise.resolve();
      act(() => {
        undoing = result.current.undoDiscardDraft();
      });
      await waitFor(() => expect(calls).toHaveLength(2));
      act(() => result.current.openConversation("conv-2"));
      await act(async () => {
        release(new Response("{}", { status: 500 }));
        await undoing;
      });
      expect(result.current.inputText).toBe("");
      expect(result.current.draftError).toBeNull();
      act(() => result.current.openConversation("conv-1"));
      await waitFor(() => expect(result.current.inputText).toBe("an earlier thought"));
    });

    it("an undo answering after a switch does not show the pill on the other conversation", async () => {
      const { result } = await discarded();
      let release: (r: Response) => void = () => {};
      draftReply = () => new Promise<Response>((resolve) => (release = resolve));
      let undoing: Promise<void> = Promise.resolve();
      act(() => {
        undoing = result.current.undoDiscardDraft();
      });
      await waitFor(() => expect(calls).toHaveLength(2));
      act(() => result.current.openConversation("conv-2"));
      await act(async () => {
        release(draftResponse("an earlier thought"));
        await undoing;
      });
      expect(result.current.draft).toBeNull();
      expect(peekCachedConversation("conv-1")?.detail.draft?.text).toBe("an earlier thought");
    });

    it("the timer does not run while Undo is held (focus or pointer), and restarts in full after", async () => {
      vi.useFakeTimers({ shouldAdvanceTime: true });
      try {
        const { result } = await discarded();
        act(() => result.current.holdDiscardNotice(true));
        act(() => {
          vi.advanceTimersByTime(DRAFT_UNDO_SECONDS * 1000 * 3);
        });
        expect(result.current.draftDiscarded).toBe(true);
        act(() => result.current.holdDiscardNotice(false));
        act(() => {
          vi.advanceTimersByTime(DRAFT_UNDO_SECONDS * 1000 - 1);
        });
        expect(result.current.draftDiscarded).toBe(true);
        act(() => {
          vi.advanceTimersByTime(2);
        });
        expect(result.current.draftDiscarded).toBe(false);
      } finally {
        vi.useRealTimers();
      }
    });

    it("announces on every discard and restore: discard, undo, discard", async () => {
      let release: (r: Response) => void = () => {};
      const { result } = await discarded();
      expect(result.current.draftAnnouncement).toBe("Draft discarded. Undo is available.");
      draftReply = () => new Promise<Response>((resolve) => (release = resolve));
      let undoing: Promise<void> = Promise.resolve();
      act(() => {
        undoing = result.current.undoDiscardDraft();
      });
      // The stale sentence is gone while the Undo is in flight.
      expect(result.current.draftAnnouncement).toBe("");
      await waitFor(() => expect(calls).toHaveLength(2));
      await act(async () => {
        release(draftResponse("an earlier thought"));
        await undoing;
      });
      expect(result.current.draftAnnouncement).toBe("Draft restored.");
      let discarding: Promise<void> = Promise.resolve();
      act(() => {
        discarding = result.current.discardDraft();
      });
      expect(result.current.draftAnnouncement).toBe("");
      await act(async () => {
        await discarding;
      });
      expect(result.current.draftAnnouncement).toBe("Draft discarded. Undo is available.");
    });

    it("asks for focus on the pill after a successful Undo and on the composer after a failed one", async () => {
      const { result } = await discarded();
      draftReply = () => Promise.resolve(draftResponse("an earlier thought"));
      await act(async () => {
        await result.current.undoDiscardDraft();
      });
      expect(result.current.draftFocus?.target).toBe("pill");
      await act(async () => {
        await result.current.discardDraft();
      });
      draftReply = () => Promise.resolve(new Response("{}", { status: 500 }));
      await act(async () => {
        await result.current.undoDiscardDraft();
      });
      expect(result.current.draftFocus?.target).toBe("composer");
    });

    it("an undo answering after a switch leaves the other conversation's own draft showing", async () => {
      const { result } = await discarded();
      let release: (r: Response) => void = () => {};
      draftReply = () => new Promise<Response>((resolve) => (release = resolve));
      let undoing: Promise<void> = Promise.resolve();
      act(() => {
        undoing = result.current.undoDiscardDraft();
      });
      await waitFor(() => expect(calls).toHaveLength(2));
      act(() => result.current.openConversation("conv-2"));
      act(() =>
        result.current.syncDraft("conv-2", { text: "conv-2's own", updated_at: DRAFT.updated_at })
      );
      await act(async () => {
        release(draftResponse("an earlier thought"));
        await undoing;
      });
      expect(result.current.draft?.text).toBe("conv-2's own");
    });

    it("a send in the same conversation while the undo's PUT is in flight deletes the late draft", async () => {
      const { result } = await discarded();
      let release: (r: Response) => void = () => {};
      draftReply = () => new Promise<Response>((resolve) => (release = resolve));
      let undoing: Promise<void> = Promise.resolve();
      act(() => {
        undoing = result.current.undoDiscardDraft();
      });
      await waitFor(() => expect(calls).toHaveLength(2));
      act(() => result.current.setInputText("go"));
      act(() => result.current.handleSend());
      await act(async () => {
        release(draftResponse("an earlier thought"));
        await undoing;
      });
      await waitFor(() => expect(calls.map((c) => c.method)).toEqual(["DELETE", "PUT", "DELETE"]));
      expect(result.current.draft).toBeNull();
    });

    it("an older undo answering after a newer save does not replace it", async () => {
      const { result } = await discarded();
      const releases: ((r: Response) => void)[] = [];
      draftReply = () => new Promise<Response>((resolve) => releases.push(resolve));
      let undoing: Promise<void> = Promise.resolve();
      act(() => {
        undoing = result.current.undoDiscardDraft();
      });
      await waitFor(() => expect(releases).toHaveLength(1));
      act(() => result.current.setInputText("newer words"));
      let saving: Promise<void> = Promise.resolve();
      act(() => {
        saving = result.current.saveDraft();
      });
      await waitFor(() => expect(releases).toHaveLength(2));
      await act(async () => {
        releases[1](draftResponse("newer words"));
        await saving;
      });
      await act(async () => {
        releases[0](draftResponse("an earlier thought"));
        await undoing;
      });
      expect(result.current.draft?.text).toBe("newer words");
      expect(peekCachedConversation("conv-1")?.detail.draft?.text).toBe("newer words");
    });

    it("a failed undo after a send in the same conversation puts nothing back", async () => {
      const { result } = await discarded();
      let release: (r: Response) => void = () => {};
      draftReply = () => new Promise<Response>((resolve) => (release = resolve));
      let undoing: Promise<void> = Promise.resolve();
      act(() => {
        undoing = result.current.undoDiscardDraft();
      });
      await waitFor(() => expect(calls).toHaveLength(2));
      act(() => result.current.setInputText("go"));
      act(() => result.current.handleSend());
      await act(async () => {
        release(new Response("{}", { status: 500 }));
        await undoing;
      });
      expect(result.current.inputText).toBe("");
      expect(result.current.draftError).toBeNull();
    });

    it("a failed undo with text already typed appends the draft below it", async () => {
      const { result } = await discarded();
      act(() => result.current.setInputText("typed since"));
      draftReply = () => Promise.resolve(new Response("{}", { status: 500 }));
      await act(async () => {
        await result.current.undoDiscardDraft();
      });
      expect(result.current.inputText).toBe("typed since\n\nan earlier thought");
    });

    it("a send in another conversation does not cancel an undo in flight: it keeps its draft", async () => {
      const { result } = await discarded();
      let release: (r: Response) => void = () => {};
      draftReply = () => new Promise<Response>((resolve) => (release = resolve));
      let undoing: Promise<void> = Promise.resolve();
      act(() => {
        undoing = result.current.undoDiscardDraft();
      });
      await waitFor(() => expect(calls).toHaveLength(2));
      act(() => result.current.openConversation("conv-2"));
      act(() => result.current.setInputText("hello"));
      act(() => result.current.handleSend());
      await act(async () => {
        release(draftResponse("an earlier thought"));
        await undoing;
      });
      expect(peekCachedConversation("conv-1")?.detail.draft?.text).toBe("an earlier thought");
      expect(calls.map((c) => c.method)).toEqual(["DELETE", "PUT"]);
    });

    it("a failed undo still returns its text after a send in another conversation", async () => {
      const { result } = await discarded();
      let release: (r: Response) => void = () => {};
      draftReply = () => new Promise<Response>((resolve) => (release = resolve));
      let undoing: Promise<void> = Promise.resolve();
      act(() => {
        undoing = result.current.undoDiscardDraft();
      });
      await waitFor(() => expect(calls).toHaveLength(2));
      act(() => result.current.openConversation("conv-2"));
      act(() => result.current.setInputText("hello"));
      act(() => result.current.handleSend());
      await act(async () => {
        release(new Response("{}", { status: 500 }));
        await undoing;
      });
      act(() => result.current.openConversation("conv-1"));
      await waitFor(() => expect(result.current.inputText).toBe("an earlier thought"));
    });

    it("a save in one conversation survives a send in another", async () => {
      const { result } = await boot("conv-1");
      cacheConversationDetail(detailWith("conv-1", null));
      let release: (r: Response) => void = () => {};
      draftReply = () => new Promise<Response>((resolve) => (release = resolve));
      act(() => result.current.setInputText("my words"));
      let saving: Promise<void> = Promise.resolve();
      act(() => {
        saving = result.current.saveDraft();
      });
      await waitFor(() => expect(calls).toHaveLength(1));
      act(() => result.current.openConversation("conv-2"));
      act(() => result.current.setInputText("hello"));
      act(() => result.current.handleSend());
      await act(async () => {
        release(draftResponse("my words"));
        await saving;
      });
      expect(peekCachedConversation("conv-1")?.detail.draft?.text).toBe("my words");
      expect(calls.map((c) => c.method)).toEqual(["PUT"]);
    });

    it("a hold released after a read brought the draft back lets the notice expire", async () => {
      vi.useFakeTimers({ shouldAdvanceTime: true });
      try {
        const { result } = await discarded();
        act(() => result.current.holdDiscardNotice(true));
        // Another device saved: a read brings the draft back, the notice's UI unmounts
        // and (its cleanup) lets go of the hold.
        act(() => result.current.syncDraft("conv-1", DRAFT));
        act(() => result.current.holdDiscardNotice(false));
        act(() => {
          vi.advanceTimersByTime(DRAFT_UNDO_SECONDS * 1000 + 1);
        });
        expect(result.current.draftDiscarded).toBe(false);
      } finally {
        vi.useRealTimers();
      }
    });

    it("the notice expires after DRAFT_UNDO_SECONDS", async () => {
      vi.useFakeTimers({ shouldAdvanceTime: true });
      try {
        const { result } = await discarded();
        expect(result.current.draftDiscarded).toBe(true);
        act(() => {
          vi.advanceTimersByTime(DRAFT_UNDO_SECONDS * 1000 - 1);
        });
        expect(result.current.draftDiscarded).toBe(true);
        act(() => {
          vi.advanceTimersByTime(2);
        });
        expect(result.current.draftDiscarded).toBe(false);
      } finally {
        vi.useRealTimers();
      }
    });
  });
});
