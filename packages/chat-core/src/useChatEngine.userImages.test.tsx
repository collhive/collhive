/**
 * Sociable tests for useChatEngine — user-attached file display (extended).
 *
 * Verifies two paths:
 *   1. handleSend with attachments → the created optimistic turn has userAttachments populated.
 *   2. hydrateTurns with a user MessageOut that has images → the hydrated turn carries
 *      userAttachments.
 *
 * Reuses the same harness as useChatEngine.toolImage.test.tsx and
 * useChatEngine.hydrateTurns.test.tsx: real hook + real PlatformAdapter,
 * FakeWebSocket as the only WS seam, faked fetch for the three init() HTTP calls.
 */
import { act, renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { PlatformAdapter } from "./adapter";
import { PlatformAdapterProvider } from "./adapter";
import { NO_SANDBOX_FILES } from "./attachmentFiles";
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

  return { result };
}

// ---------------------------------------------------------------------------
// Setup / teardown
// ---------------------------------------------------------------------------

let originalWebSocket: typeof WebSocket;
let originalFetch: typeof fetch;

beforeEach(() => {
  originalWebSocket = globalThis.WebSocket;
  originalFetch = globalThis.fetch;
  // biome-ignore lint/suspicious/noExplicitAny: replacing the global for test purposes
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
// Tests — handleSend path (optimistic turn)
// ---------------------------------------------------------------------------

async function attach(
  result: { current: ReturnType<typeof useChatEngine> },
  files: { name: string; type: string; size?: number }[]
) {
  await act(async () => {
    result.current.attachFiles(
      files.map((f) => ({
        blob: new Blob(["x"], { type: f.type }),
        name: f.name,
        type: f.type,
        size: f.size ?? 1,
      })),
      NO_SANDBOX_FILES
    );
  });
  await waitFor(() =>
    expect(result.current.attachments.every((a) => a.state === "ready")).toBe(true)
  );
}

describe("useChatEngine.handleSend — userAttachments in optimistic turn", () => {
  it("turn has userAttachments (the file just sent) when attachments are present at send time", async () => {
    const { result } = await bootHook(makeAdapter());

    await act(async () => {
      result.current.setInputText("look at this");
    });
    await attach(result, [{ name: "screenshot.png", type: "image/png" }]);

    await act(async () => {
      result.current.handleSend();
    });

    await waitFor(() => expect(result.current.turns).toHaveLength(1));

    const turn = result.current.turns[0];
    expect(turn.userAttachments).toHaveLength(1);
    expect(turn.userAttachments?.[0].blob).toBeInstanceOf(Blob);
    expect(turn.userAttachments?.[0].data).toBeUndefined();
    expect(turn.userAttachments?.[0].media_type).toBe("image/png");
    expect(turn.userAttachments?.[0].filename).toBe("screenshot.png");
  });

  it("turn has userAttachments: undefined when no attachments are present", async () => {
    const { result } = await bootHook(makeAdapter());

    await act(async () => {
      result.current.setInputText("text only");
    });

    await act(async () => {
      result.current.handleSend();
    });

    await waitFor(() => expect(result.current.turns).toHaveLength(1));

    const turn = result.current.turns[0];
    expect(turn.userAttachments).toBeUndefined();
    expect(turn.userFiles).toBeUndefined();
  });

  it("turn carries all attachments when multiple images are sent", async () => {
    const { result } = await bootHook(makeAdapter());

    await act(async () => {
      result.current.setInputText("two images");
    });
    await attach(result, [
      { name: "a.jpg", type: "image/jpeg" },
      { name: "b.webp", type: "image/webp" },
    ]);

    await act(async () => {
      result.current.handleSend();
    });

    await waitFor(() => expect(result.current.turns).toHaveLength(1));

    const turn = result.current.turns[0];
    expect(turn.userAttachments).toHaveLength(2);
    expect(turn.userAttachments?.[0]).toMatchObject({
      filename: "a.jpg",
      media_type: "image/jpeg",
    });
    expect(turn.userAttachments?.[1]).toMatchObject({
      filename: "b.webp",
      media_type: "image/webp",
    });
  });

  it("turn has userAttachments with filename for a document attachment", async () => {
    const { result } = await bootHook(makeAdapter());

    await act(async () => {
      result.current.setInputText("summarize this");
    });
    await attach(result, [{ name: "report.pdf", type: "application/pdf" }]);

    await act(async () => {
      result.current.handleSend();
    });

    await waitFor(() => expect(result.current.turns).toHaveLength(1));

    const turn = result.current.turns[0];
    expect(turn.userAttachments).toHaveLength(1);
    expect(turn.userAttachments?.[0].media_type).toBe("application/pdf");
    expect(turn.userAttachments?.[0].filename).toBe("report.pdf");
  });
});

// ---------------------------------------------------------------------------
// Tests — hydrateTurns path (history reload)
// ---------------------------------------------------------------------------

describe("useChatEngine.hydrateTurns — userAttachments from history", () => {
  it("user message with images → hydrated turn has userAttachments with matching data and media_type", async () => {
    const { result } = await bootHook(makeAdapter());

    const b64 = "iVBORw0KGgo=";

    await act(async () => {
      result.current.hydrateTurns([
        {
          id: "msg-1",
          sequence: 1,
          role: "user",
          content: "here is my screenshot",
          created_at: "2025-01-01T00:00:00Z",
          images: [{ data: b64, media_type: "image/png", filename: null }],
        },
        {
          id: "msg-2",
          sequence: 2,
          role: "assistant",
          content: "I see it",
          created_at: "2025-01-01T00:00:01Z",
          images: [],
        },
      ]);
    });

    await waitFor(() => expect(result.current.turns).toHaveLength(1));

    const turn = result.current.turns[0];
    expect(turn.userAttachments).toHaveLength(1);
    expect(turn.userAttachments?.[0].data).toBe(b64);
    expect(turn.userAttachments?.[0].media_type).toBe("image/png");
  });

  it("user message with no images → userAttachments is undefined", async () => {
    const { result } = await bootHook(makeAdapter());

    await act(async () => {
      result.current.hydrateTurns([
        {
          id: "msg-1",
          sequence: 1,
          role: "user",
          content: "text only",
          created_at: "2025-01-01T00:00:00Z",
          images: [],
        },
        {
          id: "msg-2",
          sequence: 2,
          role: "assistant",
          content: "response",
          created_at: "2025-01-01T00:00:01Z",
          images: [],
        },
      ]);
    });

    await waitFor(() => expect(result.current.turns).toHaveLength(1));

    expect(result.current.turns[0].userAttachments).toBeUndefined();
  });

  it("user message with multiple images → all appear in userAttachments in order", async () => {
    const { result } = await bootHook(makeAdapter());

    const imgs = [
      { data: "Zmlyc3Q=", media_type: "image/png", filename: null },
      { data: "c2Vjb25k", media_type: "image/webp", filename: null },
    ];

    await act(async () => {
      result.current.hydrateTurns([
        {
          id: "msg-1",
          sequence: 1,
          role: "user",
          content: "two screenshots",
          created_at: "2025-01-01T00:00:00Z",
          images: imgs,
        },
        {
          id: "msg-2",
          sequence: 2,
          role: "assistant",
          content: "got them",
          created_at: "2025-01-01T00:00:01Z",
          images: [],
        },
      ]);
    });

    await waitFor(() => expect(result.current.turns).toHaveLength(1));

    const userAttachments = result.current.turns[0].userAttachments ?? [];
    expect(userAttachments).toHaveLength(2);
    expect(userAttachments[0]).toMatchObject({ data: "Zmlyc3Q=", media_type: "image/png" });
    expect(userAttachments[1]).toMatchObject({ data: "c2Vjb25k", media_type: "image/webp" });
  });

  it("user message with a document → hydrated turn has userAttachments with filename", async () => {
    const { result } = await bootHook(makeAdapter());

    await act(async () => {
      result.current.hydrateTurns([
        {
          id: "msg-1",
          sequence: 1,
          role: "user",
          content: "here is my report",
          created_at: "2025-01-01T00:00:00Z",
          images: [{ data: "JVBERi0x", media_type: "application/pdf", filename: "report.pdf" }],
        },
        {
          id: "msg-2",
          sequence: 2,
          role: "assistant",
          content: "I read it",
          created_at: "2025-01-01T00:00:01Z",
          images: [],
        },
      ]);
    });

    await waitFor(() => expect(result.current.turns).toHaveLength(1));

    const turn = result.current.turns[0];
    expect(turn.userAttachments).toHaveLength(1);
    expect(turn.userAttachments?.[0].media_type).toBe("application/pdf");
    expect(turn.userAttachments?.[0].filename).toBe("report.pdf");
  });
});
