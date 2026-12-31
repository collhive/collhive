/**
 * End to end through the real ChatScreen: the picker
 * widens to any file type when a persona in play attaches an execution
 * environment (from the server's flags), every file is uploaded through the
 * HTTP route as it is attached, and a delivered file downloads through the
 * platform's save with the name from Content-Disposition.
 * Seams: global WebSocket and fetch; the adapter's `saveFile`.
 */
import type { PlatformAdapter } from "@collhive/chat-core";
import { PlatformAdapterProvider } from "@collhive/chat-core";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import ChatScreen from "./ChatScreen";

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
    const frame = JSON.parse(data);
    // The bearer token's first frame is the transport's, not a chat frame.
    if (frame.type !== "auth" && frame.type !== "presence") this.sentFrames.push(frame);
  }
  close() {}
  triggerOpen() {
    this.onopen?.(new Event("open"));
  }
  triggerFrame(frame: unknown) {
    this.onmessage?.(new MessageEvent("message", { data: JSON.stringify(frame) }));
  }
}

const ENV_PERSONA = {
  id: "p-env",
  name: "Drafter",
  description: null,
  icon_url: null,
  skill_count: 0,
  attaches_environment: true,
  attaches_file_tools: true,
  sandbox_file_max_bytes: 32 * 1024 * 1024,
};
// A persona that attaches a service and no environment.
const SERVICE_PERSONA = {
  ...ENV_PERSONA,
  id: "p-svc",
  name: "Filer",
  attaches_environment: false,
};
const PLAIN_PERSONA = {
  id: "p-plain",
  name: "Helper",
  description: null,
  icon_url: null,
  skill_count: 0,
  attaches_environment: false,
  attaches_file_tools: false,
};

const json = (body: unknown, status = 200, headers: Record<string, string> = {}) =>
  new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json", ...headers },
  });

let calls: { url: string; init?: RequestInit }[] = [];

function makeFetch(persona: unknown) {
  return vi.fn((input: string | Request | URL, init?: RequestInit) => {
    const url = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
    calls.push({ url, init });
    if (url.includes("/api/tenant/config")) {
      return Promise.resolve(
        json({
          detailed_view_mode: "default_off",
          app_display_name: "CollHive",
          welcome_message: null,
          support_email: null,
        })
      );
    }
    if (url.includes("/api/skills")) return Promise.resolve(json([]));
    if (url.includes("/api/me")) {
      return Promise.resolve(json({ id: "u1", email: "u@t", display_name: "T", role: "user" }));
    }
    if (url.includes("/api/personas")) return Promise.resolve(json([persona]));
    if (url.includes("/attachments") && init?.method === "POST") {
      return Promise.resolve(
        json({ attachment_id: "up-1", filename: "a", media_type: "x/y", byte_size: 3 }, 201)
      );
    }
    if (/\/attachments\/f1$/.test(url)) {
      return Promise.resolve(
        new Response("<svg/>", {
          status: 200,
          headers: {
            "Content-Type": "application/octet-stream",
            "Content-Disposition": "attachment; filename*=UTF-8''plan%20v2.svg",
          },
        })
      );
    }
    if (url.includes("/api/conversations")) return Promise.resolve(json([]));
    return Promise.resolve(json({ detail: "not found" }, 404));
  });
}

const saveFile = vi.fn().mockResolvedValue(undefined);

function adapter(): PlatformAdapter {
  return {
    getAuthToken: () => Promise.resolve("test-token"),
    onAuthChange: () => () => {},
    openOAuthPopup: () => Promise.resolve({ closed: true as const, success: true }),
    getDeclinedConsents: () => Promise.resolve({}),
    setDeclinedConsent: () => Promise.resolve(),
    clearDeclinedConsent: () => Promise.resolve(),
    getWorkspaceUrl: () => "http://localhost:8000",
    saveFile,
  };
}

async function open(persona: unknown) {
  globalThis.fetch = makeFetch(persona) as unknown as typeof fetch;
  render(
    <PlatformAdapterProvider adapter={adapter()}>
      <ChatScreen onSignOut={vi.fn()} />
    </PlatformAdapterProvider>
  );
  await waitFor(() => expect(FakeWebSocket.lastInstance).not.toBeNull());
  await act(async () => {
    FakeWebSocket.lastInstance?.triggerOpen();
  });
  await waitFor(() => expect(screen.getByPlaceholderText("Message…")).not.toBeDisabled());
  // The single persona is preselected once the list loads; its Workforce card opens.
  await waitFor(() =>
    expect(screen.getByRole("button", { name: /^Collapse persona / })).toBeInTheDocument()
  );
  return FakeWebSocket.lastInstance as FakeWebSocket;
}

const fileInput = () => document.querySelector("input[type=file]") as HTMLInputElement;

function pick(file: File) {
  fireEvent.change(fileInput(), { target: { files: [file] } });
}

let originalWebSocket: typeof WebSocket;
let originalFetch: typeof fetch;
beforeEach(() => {
  originalWebSocket = globalThis.WebSocket;
  originalFetch = globalThis.fetch;
  // biome-ignore lint/suspicious/noExplicitAny: replacing the global for tests
  (globalThis as any).WebSocket = FakeWebSocket;
  FakeWebSocket.lastInstance = null;
  calls = [];
  saveFile.mockClear();
  window.HTMLElement.prototype.scrollIntoView = vi.fn();
  vi.stubGlobal("URL", { createObjectURL: vi.fn(() => "blob:x"), revokeObjectURL: vi.fn() });
});
afterEach(() => {
  globalThis.WebSocket = originalWebSocket;
  globalThis.fetch = originalFetch;
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe("the picker follows the server's sandbox-files flags", () => {
  it("accepts any file type with an environment persona, and uploads it with the first-turn form", async () => {
    await open(ENV_PERSONA);
    expect(fileInput().hasAttribute("accept")).toBe(false);

    pick(new File(["dxf"], "plan.dxf", { type: "application/dxf" }));

    await waitFor(() => expect(screen.getByText(/for the environment/)).toBeInTheDocument());
    const upload = calls.find((c) => c.init?.method === "POST");
    expect(upload?.url).toBe(
      "http://localhost:8000/api/conversations/attachments?persona_ids=p-env"
    );
    expect((upload?.init?.headers as Record<string, string>)["X-CollHive-Filename"]).toBe(
      "plan.dxf"
    );
  });

  it("accepts a zip on a new conversation with a service-only persona, like the server does", async () => {
    await open(SERVICE_PERSONA);
    expect(fileInput().hasAttribute("accept")).toBe(false);
    pick(new File(["PK"], "bundle.zip", { type: "application/zip" }));
    await waitFor(() => expect(calls.some((c) => c.init?.method === "POST")).toBe(true));
    expect(calls.find((c) => c.init?.method === "POST")?.url).toBe(
      "http://localhost:8000/api/conversations/attachments?persona_ids=p-svc"
    );
  });

  it("keeps the model-readable list without one, and refuses another type before any upload", async () => {
    await open(PLAIN_PERSONA);
    expect(fileInput().getAttribute("accept")).toContain("image/png");

    pick(new File(["dxf"], "plan.dxf", { type: "application/dxf" }));

    await waitFor(() =>
      expect(screen.getByText(/"plan.dxf" is not a supported file type/)).toBeInTheDocument()
    );
    expect(calls.some((c) => c.init?.method === "POST")).toBe(false);
  });

  it("refuses a file over the server's cap before uploading", async () => {
    await open({ ...ENV_PERSONA, sandbox_file_max_bytes: 1024 });
    const big = new File([new Uint8Array(2048)], "big.dxf", { type: "application/dxf" });
    pick(big);
    await waitFor(() =>
      expect(screen.getByText('"big.dxf" is too large (max 1 KB).')).toBeInTheDocument()
    );
    expect(calls.some((c) => c.init?.method === "POST")).toBe(false);
  });
});

describe("a delivered file", () => {
  it("downloads with the Bearer token and is saved under the name from Content-Disposition", async () => {
    const ws = await open(ENV_PERSONA);
    await userEvent.type(screen.getByPlaceholderText("Message…"), "draw a plan");
    await userEvent.click(screen.getByLabelText("Send"));
    await waitFor(() => expect(ws.sentFrames).toHaveLength(1));
    const turnId = ws.sentFrames[0].client_turn_id;
    await act(async () => {
      ws.triggerFrame({
        type: "conversation_created",
        conversation_id: "conv-1",
        personas: [
          {
            id: "p-env",
            name: "Drafter",
            icon_url: null,
            available: true,
            attaches_environment: true,
          },
        ],
      });
      ws.triggerFrame({
        type: "response",
        content: "Done",
        turn_id: turnId,
        files: [{ id: "f1", filename: "plan.svg", media_type: "image/svg+xml", byte_size: 12288 }],
      });
    });

    await userEvent.click(await screen.findByRole("button", { name: "Download plan.svg, 12 KB" }));

    await waitFor(() => expect(saveFile).toHaveBeenCalledTimes(1));
    expect(saveFile.mock.calls[0][1]).toBe("plan v2.svg");
    const get = calls.find((c) => c.url.endsWith("/api/conversations/conv-1/attachments/f1"));
    expect((get?.init?.headers as Record<string, string>).Authorization).toBe("Bearer test-token");
  });
});
