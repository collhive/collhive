/**
 * Sociable tests for useChatEngine's file upload flow: every
 * attachment goes through the HTTP upload route as soon as it is attached,
 * and the chat frame names the uploads in `attachment_ids` (no inline base64).
 * Real hook, real api-client; the WebSocket and `fetch` are the only seams.
 */
import { act, renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { PlatformAdapter } from "./adapter";
import { PlatformAdapterProvider } from "./adapter";
import {
  type AttachableFile,
  NO_SANDBOX_FILES,
  type SandboxFilePolicy,
  UPLOAD_429_RETRY_DELAYS_MS,
} from "./attachmentFiles";
import { useChatEngine } from "./useChatEngine";

class FakeWebSocket {
  static lastInstance: FakeWebSocket | null = null;
  onopen: ((event: Event) => void) | null = null;
  onerror: ((event: Event) => void) | null = null;
  onclose: ((event: CloseEvent) => void) | null = null;
  onmessage: ((event: MessageEvent) => void) | null = null;
  readonly sentFrames: Record<string, unknown>[] = [];
  constructor(readonly url: string) {
    FakeWebSocket.lastInstance = this;
  }
  send(data: string) {
    this.sentFrames.push(JSON.parse(data));
  }
  close() {}
  triggerOpen() {
    this.onopen?.(new Event("open"));
  }
  triggerFrame(frame: unknown) {
    this.onmessage?.(new MessageEvent("message", { data: JSON.stringify(frame) }));
  }
}

const json = (status: number, body: unknown) =>
  new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });

type UploadCall = { url: string; init: RequestInit };
let uploads: UploadCall[] = [];
// The attachment ids the composer asked the server to delete.
let deletes: string[] = [];
// Each upload POST takes the next scripted outcome (the last one repeats).
let script: Array<() => Response | Promise<Response>> = [];
let nextId = 0;

function fakeFetch(input: string | Request | URL, init?: RequestInit): Promise<Response> {
  const url = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
  if (init?.method === "DELETE" && url.includes("/api/conversations/attachments/")) {
    deletes.push(url.split("/").pop() as string);
    return Promise.resolve(new Response(null, { status: 204 }));
  }
  if (url.includes("/attachments") && init?.method === "POST") {
    uploads.push({ url, init });
    const step = script.length > 1 ? (script.shift() as () => Response) : script[0];
    const answer = Promise.resolve(step());
    // An aborted request rejects, as fetch does.
    const signal = init.signal as AbortSignal | undefined;
    if (!signal) return answer;
    return new Promise((resolve, reject) => {
      const abort = () => reject(new DOMException("Aborted", "AbortError"));
      if (signal.aborted) return abort();
      signal.addEventListener("abort", abort);
      answer.then(resolve, reject);
    });
  }
  if (url.includes("/api/tenant/config")) {
    return Promise.resolve(
      json(200, {
        detailed_view_mode: "default_off",
        app_display_name: "CollHive",
        welcome_message: null,
        support_email: null,
      })
    );
  }
  if (url.includes("/api/me")) {
    return Promise.resolve(json(200, { id: "u1", email: "u@x", display_name: "U", role: "user" }));
  }
  return Promise.resolve(json(404, { detail: "not found" }));
}

const ok = () => {
  nextId += 1;
  return json(201, {
    attachment_id: `up-${nextId}`,
    filename: "x",
    media_type: "application/octet-stream",
    byte_size: 1,
  });
};

function makeAdapter(): PlatformAdapter {
  return {
    getAuthToken: () => Promise.resolve("test-token"),
    onAuthChange: () => () => {},
    openOAuthPopup: () => Promise.resolve({ closed: true as const, success: true }),
    getDeclinedConsents: () => Promise.resolve({}),
    setDeclinedConsent: () => Promise.resolve(),
    clearDeclinedConsent: () => Promise.resolve(),
    getWorkspaceUrl: () => "http://localhost:8000",
  };
}

async function boot(conversationId: string | null = null) {
  const adapter = makeAdapter();
  const { result } = renderHook(() => useChatEngine(vi.fn(), { conversationId }), {
    wrapper: ({ children }: { children: ReactNode }) => (
      <PlatformAdapterProvider adapter={adapter}>{children}</PlatformAdapterProvider>
    ),
  });
  await waitFor(() => expect(FakeWebSocket.lastInstance).not.toBeNull());
  await act(async () => {
    FakeWebSocket.lastInstance?.triggerOpen();
  });
  await waitFor(() => expect(result.current.wsStatus).toBe("open"));
  return { result, ws: FakeWebSocket.lastInstance as FakeWebSocket };
}

const f = (name: string, type: string, size = 4): AttachableFile => ({
  blob: new Blob(["data"], { type }),
  name,
  type,
  size,
});

const SANDBOX: SandboxFilePolicy = { accepts: true, maxBytes: 32 * 1024 * 1024 };

let originalWebSocket: typeof WebSocket;
let originalFetch: typeof fetch;
beforeEach(() => {
  originalWebSocket = globalThis.WebSocket;
  originalFetch = globalThis.fetch;
  // biome-ignore lint/suspicious/noExplicitAny: replacing the global for tests
  (globalThis as any).WebSocket = FakeWebSocket;
  FakeWebSocket.lastInstance = null;
  globalThis.fetch = vi.fn(fakeFetch) as typeof fetch;
  uploads = [];
  deletes = [];
  script = [ok];
  nextId = 0;
});
afterEach(() => {
  globalThis.WebSocket = originalWebSocket;
  globalThis.fetch = originalFetch;
  vi.useRealTimers();
  vi.restoreAllMocks();
});

const chatFrames = (ws: FakeWebSocket) => ws.sentFrames.filter((x) => "message" in x);

describe("upload on attach", () => {
  it("posts the raw file with its type and percent-encoded name, then is ready", async () => {
    const { result } = await boot("conv-1");
    await act(async () => {
      expect(result.current.attachFiles([f("plan é.dxf", "application/dxf")], SANDBOX)).toBeNull();
    });
    expect(result.current.attachments[0].state).toMatch(/uploading|ready/);
    await waitFor(() => expect(result.current.attachments[0].state).toBe("ready"));

    expect(uploads).toHaveLength(1);
    expect(uploads[0].url).toBe("http://localhost:8000/api/conversations/conv-1/attachments");
    const headers = uploads[0].init.headers as Record<string, string>;
    expect(headers["Content-Type"]).toBe("application/dxf");
    expect(headers["X-CollHive-Filename"]).toBe(encodeURIComponent("plan é.dxf"));
    expect(uploads[0].init.body).toBeInstanceOf(Blob);
    expect(result.current.attachments[0]).toMatchObject({
      attachmentId: "up-1",
      sandboxOnly: true,
    });
  });

  it("a model-readable type is not sandbox-only", async () => {
    const { result } = await boot("conv-1");
    await act(async () => {
      result.current.attachFiles([f("a.png", "image/png")], NO_SANDBOX_FILES);
    });
    await waitFor(() => expect(result.current.attachments[0].state).toBe("ready"));
    expect(result.current.attachments[0].sandboxOnly).toBe(false);
  });

  it("a first turn uses the persona_ids form with the selected personas", async () => {
    const { result } = await boot(null);
    await act(async () => {
      result.current.setSelectedPersonaIds(["p1", "p2"]);
    });
    await act(async () => {
      result.current.attachFiles([f("a.dxf", "application/dxf")], SANDBOX);
    });
    await waitFor(() => expect(result.current.attachments[0].state).toBe("ready"));
    expect(uploads[0].url).toBe(
      "http://localhost:8000/api/conversations/attachments?persona_ids=p1%2Cp2"
    );
  });

  it("refuses a batch the policy rejects, adding nothing and uploading nothing", async () => {
    const { result } = await boot("conv-1");
    let refusal: string | null = null;
    await act(async () => {
      refusal = result.current.attachFiles([f("a.dxf", "application/dxf")], NO_SANDBOX_FILES);
    });
    expect(refusal).toMatch(/not a supported file type/);
    expect(result.current.attachments).toHaveLength(0);
    expect(uploads).toHaveLength(0);
  });
});

describe("upload errors", () => {
  it("413 -> Too large (max X), not retryable", async () => {
    script = [() => json(413, { detail: "too big" })];
    const { result } = await boot("conv-1");
    await act(async () => {
      result.current.attachFiles([f("a.dxf", "application/dxf")], SANDBOX);
    });
    await waitFor(() => expect(result.current.attachments[0].state).toBe("error"));
    expect(result.current.attachments[0]).toMatchObject({
      error: "Too large (max 32 MB)",
      retryable: false,
    });
  });

  it("409 -> too many files waiting to be sent", async () => {
    script = [() => json(409, { detail: "20 pending" })];
    const { result } = await boot("conv-1");
    await act(async () => {
      result.current.attachFiles([f("a.dxf", "application/dxf")], SANDBOX);
    });
    await waitFor(() => expect(result.current.attachments[0].state).toBe("error"));
    expect(result.current.attachments[0].error).toBe(
      "Too many files waiting to be sent; send a message or try again later"
    );
  });

  it("network error -> Retry uploads again and succeeds", async () => {
    script = [
      () => {
        throw new TypeError("Failed to fetch");
      },
      ok,
    ];
    const { result } = await boot("conv-1");
    await act(async () => {
      result.current.attachFiles([f("a.dxf", "application/dxf")], SANDBOX);
    });
    await waitFor(() => expect(result.current.attachments[0].state).toBe("error"));
    expect(result.current.attachments[0]).toMatchObject({
      error: "Network error",
      retryable: true,
    });
    const id = result.current.attachments[0].id;
    await act(async () => {
      result.current.retryUpload(id, SANDBOX);
    });
    await waitFor(() => expect(result.current.attachments[0].state).toBe("ready"));
    expect(uploads).toHaveLength(2);
  });

  it("429 is retried with a backoff, then succeeds", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    script = [() => json(429, { detail: "busy" }), () => json(429, { detail: "busy" }), ok];
    const { result } = await boot("conv-1");
    await act(async () => {
      result.current.attachFiles([f("a.dxf", "application/dxf")], SANDBOX);
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(
        UPLOAD_429_RETRY_DELAYS_MS[0] + UPLOAD_429_RETRY_DELAYS_MS[1]
      );
    });
    await waitFor(() => expect(result.current.attachments[0].state).toBe("ready"));
    expect(uploads).toHaveLength(3);
  });

  it("429 retries are bounded, then an error with a Retry", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    script = [() => json(429, { detail: "busy" })];
    const { result } = await boot("conv-1");
    await act(async () => {
      result.current.attachFiles([f("a.dxf", "application/dxf")], SANDBOX);
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(60_000);
    });
    await waitFor(() => expect(result.current.attachments[0].state).toBe("error"));
    // The first try plus exactly one retry per configured delay.
    expect(uploads).toHaveLength(1 + UPLOAD_429_RETRY_DELAYS_MS.length);
    expect(result.current.attachments[0]).toMatchObject({
      error: "The server is busy; try again",
      retryable: true,
    });
  });
});

describe("sending", () => {
  it("names the uploads in attachment_ids and sends no inline base64", async () => {
    const { result, ws } = await boot("conv-1");
    await act(async () => {
      result.current.attachFiles([f("a.dxf", "application/dxf"), f("b.png", "image/png")], SANDBOX);
      result.current.setInputText("see these");
    });
    await waitFor(() =>
      expect(result.current.attachments.every((a) => a.state === "ready")).toBe(true)
    );
    await act(async () => {
      result.current.handleSend();
    });
    const frame = chatFrames(ws)[0];
    expect(frame.attachment_ids).toEqual(["up-1", "up-2"]);
    expect(frame.attachments).toBeUndefined();
    expect(JSON.stringify(frame)).not.toContain("base64");
    // The composer clears; the sandbox-only upload shows on the user bubble.
    expect(result.current.attachments).toHaveLength(0);
    const turn = result.current.turns[0];
    expect(turn.userFiles).toEqual([
      { id: "up-1", filename: "a.dxf", media_type: "application/dxf", byte_size: 4 },
    ]);
    expect(turn.userAttachments?.map((a) => a.filename)).toEqual(["b.png"]);
  });

  it("waits for an upload still in flight", async () => {
    let release: (r: Response) => void = () => {};
    script = [() => new Promise<Response>((r) => (release = r)) as unknown as Response];
    const { result, ws } = await boot("conv-1");
    await act(async () => {
      result.current.attachFiles([f("a.dxf", "application/dxf")], SANDBOX);
      result.current.setInputText("hi");
    });
    await act(async () => {
      result.current.handleSend();
    });
    expect(chatFrames(ws)).toHaveLength(0);
    await act(async () => {
      release(ok());
    });
    await waitFor(() => expect(result.current.attachments[0].state).toBe("ready"));
    await act(async () => {
      result.current.handleSend();
    });
    expect(chatFrames(ws)).toHaveLength(1);
  });

  it("a failed upload holds the send back until it is removed", async () => {
    script = [() => json(413, { detail: "x" })];
    const { result, ws } = await boot("conv-1");
    await act(async () => {
      result.current.attachFiles([f("a.dxf", "application/dxf")], SANDBOX);
      result.current.setInputText("hi");
    });
    await waitFor(() => expect(result.current.attachments[0].state).toBe("error"));
    await act(async () => {
      result.current.handleSend();
    });
    expect(chatFrames(ws)).toHaveLength(0);
    await act(async () => {
      result.current.removeAttachment(result.current.attachments[0].id);
    });
    await act(async () => {
      result.current.handleSend();
    });
    expect(chatFrames(ws)).toHaveLength(1);
    expect(chatFrames(ws)[0].attachment_ids).toBeUndefined();
  });

  it("a chip removed before sending is simply dropped from the frame", async () => {
    const { result, ws } = await boot("conv-1");
    await act(async () => {
      result.current.attachFiles(
        [f("a.dxf", "application/dxf"), f("b.dxf", "application/dxf")],
        SANDBOX
      );
      result.current.setInputText("hi");
    });
    await waitFor(() =>
      expect(result.current.attachments.every((a) => a.state === "ready")).toBe(true)
    );
    await act(async () => {
      result.current.removeAttachment(result.current.attachments[0].id);
    });
    await act(async () => {
      result.current.handleSend();
    });
    expect(chatFrames(ws)[0].attachment_ids).toEqual(["up-2"]);
  });
});

describe("reply files", () => {
  const file = { id: "f1", filename: "plan.svg", media_type: "image/svg+xml", byte_size: 12288 };

  it("the response frame's files land on the turn", async () => {
    const { result, ws } = await boot("conv-1");
    await act(async () => {
      result.current.setInputText("draw");
    });
    await act(async () => {
      result.current.handleSend();
    });
    const turnId = chatFrames(ws)[0].client_turn_id;
    await act(async () => {
      ws.triggerFrame({ type: "response", content: "done", files: [file], turn_id: turnId });
    });
    expect(result.current.turns[0].files).toEqual([file]);
  });

  it("a reload shows MessageOut.files on the reply and the user's sandbox-only uploads", async () => {
    const { result } = await boot("conv-1");
    await act(async () => {
      result.current.hydrateTurns([
        {
          id: "m1",
          sequence: 1,
          role: "user",
          content: "here",
          created_at: "2025-01-01T00:00:00Z",
          images: [],
          files: [
            {
              id: "u1",
              filename: "in.dxf",
              media_type: "application/dxf",
              byte_size: 9,
              origin: "upload",
            },
          ],
        },
        {
          id: "m2",
          sequence: 2,
          role: "assistant",
          content: "ok",
          created_at: "2025-01-01T00:00:01Z",
          images: [],
          files: [{ ...file, origin: "sandbox_output" }],
        },
      ]);
    });
    await waitFor(() => expect(result.current.turns).toHaveLength(1));
    expect(result.current.turns[0].files).toEqual([file]);
    expect(result.current.turns[0].userFiles).toEqual([
      { id: "u1", filename: "in.dxf", media_type: "application/dxf", byte_size: 9 },
    ]);
  });
});

describe("removing and dropping chips frees the server-side upload", () => {
  it("removing an uploaded chip deletes its pending upload", async () => {
    const { result } = await boot("conv-1");
    await act(async () => {
      result.current.attachFiles([f("a.dxf", "application/dxf")], SANDBOX);
    });
    await waitFor(() => expect(result.current.attachments[0].state).toBe("ready"));
    await act(async () => {
      result.current.removeAttachment(result.current.attachments[0].id);
    });
    expect(result.current.attachments).toHaveLength(0);
    await waitFor(() => expect(deletes).toEqual(["up-1"]));
  });

  it("removing a chip whose upload is in flight aborts it", async () => {
    script = [() => new Promise<Response>(() => {}) as unknown as Response];
    const { result } = await boot("conv-1");
    await act(async () => {
      result.current.attachFiles([f("a.dxf", "application/dxf")], SANDBOX);
    });
    const signal = uploads[0].init.signal as AbortSignal;
    expect(signal.aborted).toBe(false);
    await act(async () => {
      result.current.removeAttachment(result.current.attachments[0].id);
    });
    expect(signal.aborted).toBe(true);
    // Nothing landed, so nothing is deleted and no error chip appears.
    expect(deletes).toEqual([]);
    expect(result.current.attachments).toHaveLength(0);
  });

  it("an upload that lands after its chip was removed is deleted when it resolves", async () => {
    let release: (r: Response) => void = () => {};
    // A transport that ignores the abort, as a response already on the wire does.
    script = [() => new Promise<Response>((r) => (release = r)) as unknown as Response];
    globalThis.fetch = vi.fn((input: string | Request | URL, init?: RequestInit) =>
      fakeFetch(input, init && { ...init, signal: undefined })
    ) as typeof fetch;
    const { result } = await boot("conv-1");
    await act(async () => {
      result.current.attachFiles([f("a.dxf", "application/dxf")], SANDBOX);
    });
    await act(async () => {
      result.current.removeAttachment(result.current.attachments[0].id);
    });
    expect(deletes).toEqual([]);
    await act(async () => {
      release(ok());
    });
    await waitFor(() => expect(deletes).toEqual(["up-1"]));
    expect(result.current.attachments).toHaveLength(0);
  });

  it("a failed delete is never shown", async () => {
    const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
    const inner = globalThis.fetch;
    globalThis.fetch = vi.fn((input: string | Request | URL, init?: RequestInit) => {
      if (init?.method === "DELETE") return Promise.reject(new TypeError("offline"));
      return (inner as typeof fetch)(input, init);
    }) as typeof fetch;
    const { result } = await boot("conv-1");
    await act(async () => {
      result.current.attachFiles([f("a.dxf", "application/dxf")], SANDBOX);
    });
    await waitFor(() => expect(result.current.attachments[0].state).toBe("ready"));
    await act(async () => {
      result.current.removeAttachment(result.current.attachments[0].id);
    });
    await waitFor(() => expect(warn).toHaveBeenCalled());
    expect(result.current.attachments).toHaveLength(0);
  });

  it("a send the server refuses (an error frame with no turn_id) deletes the uploads it named", async () => {
    const { result, ws } = await boot("conv-1");
    await act(async () => {
      result.current.attachFiles(
        [f("a.dxf", "application/dxf"), f("b.dxf", "application/dxf")],
        SANDBOX
      );
      result.current.setInputText("hi");
    });
    await waitFor(() =>
      expect(result.current.attachments.every((a) => a.state === "ready")).toBe(true)
    );
    await act(async () => {
      result.current.handleSend();
    });
    expect(deletes).toEqual([]);
    await act(async () => {
      ws.triggerFrame({ type: "error", code: "invalid_attachment", detail: "not available" });
    });
    await waitFor(() => expect(deletes.sort()).toEqual(["up-1", "up-2"]));
  });

  it("an accepted send deletes nothing, even when its turn later errors", async () => {
    const { result, ws } = await boot("conv-1");
    await act(async () => {
      result.current.attachFiles([f("a.dxf", "application/dxf")], SANDBOX);
      result.current.setInputText("hi");
    });
    await waitFor(() => expect(result.current.attachments[0].state).toBe("ready"));
    await act(async () => {
      result.current.handleSend();
    });
    const turnId = chatFrames(ws)[0].client_turn_id;
    await act(async () => {
      ws.triggerFrame({
        type: "trace_event",
        event_type: "x",
        sequence: 1,
        actor: "a",
        payload: {},
        turn_id: turnId,
      });
      ws.triggerFrame({ type: "error", detail: "model failed", turn_id: turnId });
    });
    expect(deletes).toEqual([]);
  });
});

describe("last-turn state and the refused-send bookkeeping", () => {
  it("a late frame from the previous turn does not forget the refused send's uploads", async () => {
    const { result, ws } = await boot("conv-1");
    await act(async () => {
      result.current.setInputText("first");
    });
    await act(async () => {
      result.current.handleSend();
    });
    const firstTurn = chatFrames(ws)[0].client_turn_id;
    await act(async () => {
      ws.triggerFrame({ type: "response", content: "ok", turn_id: firstTurn });
    });
    await act(async () => {
      result.current.attachFiles([f("a.dxf", "application/dxf")], SANDBOX);
      result.current.setInputText("second");
    });
    await waitFor(() => expect(result.current.attachments[0].state).toBe("ready"));
    await act(async () => {
      result.current.handleSend();
    });
    // The first turn's late title trace arrives, then the server refuses the send.
    await act(async () => {
      ws.triggerFrame({
        type: "trace_event",
        event_type: "title_generated",
        sequence: 9,
        actor: "a",
        payload: {},
        turn_id: firstTurn,
      });
    });
    await act(async () => {
      ws.triggerFrame({ type: "error", code: "invalid_attachment", detail: "not available" });
    });
    await waitFor(() => expect(deletes).toEqual(["up-1"]));
  });

  it("a send refused by the policy check leaves the last-turn state untouched", async () => {
    const { result, ws } = await boot(null);
    await act(async () => {
      result.current.attachFiles([f("a.dxf", "application/dxf")], SANDBOX);
      result.current.setInputText("hi");
    });
    await waitFor(() => expect(result.current.attachments[0].state).toBe("ready"));
    result.current.popupCountRef.current = 3;
    // The policy moves and the send happens in the same tick, before the chip's
    // own state has re-rendered: only handleSend's own check can stop it.
    await act(async () => {
      result.current.revalidateAttachments(NO_SANDBOX_FILES);
      result.current.handleSend();
    });
    expect(chatFrames(ws)).toHaveLength(0);
    expect(result.current.popupCountRef.current).toBe(3);
  });
});

describe("chips follow the open conversation", () => {
  function bootSwitchable(initial: string | null) {
    const adapter = makeAdapter();
    let current = initial;
    const hook = renderHook(() => useChatEngine(vi.fn(), { conversationId: current }), {
      wrapper: ({ children }: { children: ReactNode }) => (
        <PlatformAdapterProvider adapter={adapter}>{children}</PlatformAdapterProvider>
      ),
    });
    return {
      ...hook,
      open: (id: string | null) => {
        current = id;
        hook.rerender();
      },
    };
  }

  async function ready(h: ReturnType<typeof bootSwitchable>) {
    await waitFor(() => expect(FakeWebSocket.lastInstance).not.toBeNull());
    await act(async () => {
      FakeWebSocket.lastInstance?.triggerOpen();
    });
    await waitFor(() => expect(h.result.current.wsStatus).toBe("open"));
  }

  it("switching to another conversation drops the chips and deletes them server-side", async () => {
    const h = bootSwitchable("conv-1");
    await ready(h);
    await act(async () => {
      h.result.current.attachFiles([f("a.dxf", "application/dxf")], SANDBOX);
    });
    await waitFor(() => expect(h.result.current.attachments[0].state).toBe("ready"));
    await act(async () => {
      h.open("conv-2");
    });
    expect(h.result.current.attachments).toHaveLength(0);
    await waitFor(() => expect(deletes).toEqual(["up-1"]));
  });

  it("going to New chat drops them too", async () => {
    const h = bootSwitchable("conv-1");
    await ready(h);
    await act(async () => {
      h.result.current.attachFiles([f("a.dxf", "application/dxf")], SANDBOX);
    });
    await waitFor(() => expect(h.result.current.attachments[0].state).toBe("ready"));
    await act(async () => {
      h.open(null);
    });
    expect(h.result.current.attachments).toHaveLength(0);
    await waitFor(() => expect(deletes).toEqual(["up-1"]));
  });

  it("an upload still in flight is aborted by a switch", async () => {
    script = [() => new Promise<Response>(() => {}) as unknown as Response];
    const h = bootSwitchable("conv-1");
    await ready(h);
    await act(async () => {
      h.result.current.attachFiles([f("a.dxf", "application/dxf")], SANDBOX);
    });
    const signal = uploads[0].init.signal as AbortSignal;
    await act(async () => {
      h.open("conv-2");
    });
    expect(signal.aborted).toBe(true);
    expect(h.result.current.attachments).toHaveLength(0);
  });

  it("the conversation the first send just created is not a switch", async () => {
    const h = bootSwitchable(null);
    await ready(h);
    await act(async () => {
      h.result.current.setSelectedPersonaIds(["p1"]);
      h.result.current.setInputText("hi");
    });
    await act(async () => {
      h.result.current.handleSend();
    });
    // A file attached for the next message while the first one runs.
    await act(async () => {
      h.result.current.attachFiles([f("a.dxf", "application/dxf")], SANDBOX);
    });
    await waitFor(() => expect(h.result.current.attachments[0].state).toBe("ready"));
    await act(async () => {
      FakeWebSocket.lastInstance?.triggerFrame({
        type: "conversation_created",
        conversation_id: "conv-new",
        personas: [],
      });
      h.open("conv-new");
    });
    expect(h.result.current.attachments).toHaveLength(1);
    expect(deletes).toEqual([]);
  });
});

describe("a sandbox-only chip is re-checked against the policy", () => {
  it("fails, without Retry, once no environment persona is in play, and blocks the send", async () => {
    const { result, ws } = await boot(null);
    await act(async () => {
      result.current.setSelectedPersonaIds(["p-env"]);
      result.current.attachFiles([f("a.dxf", "application/dxf"), f("b.png", "image/png")], SANDBOX);
      result.current.setInputText("hi");
    });
    await waitFor(() =>
      expect(result.current.attachments.every((a) => a.state === "ready")).toBe(true)
    );

    await act(async () => {
      result.current.revalidateAttachments(NO_SANDBOX_FILES);
    });
    const [dxf, png] = result.current.attachments;
    expect(dxf).toMatchObject({
      state: "error",
      error: "Not accepted without an environment persona; remove it",
      retryable: false,
    });
    expect(png.state).toBe("ready");

    await act(async () => {
      result.current.handleSend();
    });
    expect(chatFrames(ws)).toHaveLength(0);

    // Accepting again restores it; removing the chip also works.
    await act(async () => {
      result.current.revalidateAttachments(SANDBOX);
    });
    expect(result.current.attachments[0].state).toBe("ready");
  });

  it("an upload that lands after the policy turned off fails instead of becoming ready", async () => {
    let release: (r: Response) => void = () => {};
    script = [() => new Promise<Response>((r) => (release = r)) as unknown as Response];
    const { result } = await boot(null);
    await act(async () => {
      result.current.attachFiles([f("a.dxf", "application/dxf")], SANDBOX);
    });
    await act(async () => {
      result.current.revalidateAttachments(NO_SANDBOX_FILES);
    });
    await act(async () => {
      release(ok());
    });
    await waitFor(() => expect(result.current.attachments[0].state).toBe("error"));
    expect(result.current.attachments[0].error).toBe(
      "Not accepted without an environment persona; remove it"
    );
  });
});
