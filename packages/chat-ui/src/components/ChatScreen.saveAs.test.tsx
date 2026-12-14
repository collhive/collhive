/**
 * The "Save as a skill" / "Automate this" chip under the latest answer, through
 * the real ChatScreen -> useChatSession -> useChatEngine -> MessageBubble path: a stored chip
 * shows on the LATEST answer only (the server sends it there only, the client holds the same
 * line), the request is its tooltip, a click sends the request as the employee's next message
 * (and the chip goes), the x PATCHes the message and hides it. Only the WebSocket and fetch
 * seams are faked.
 */

import type { PlatformAdapter } from "@collhive/chat-core";
import { PlatformAdapterProvider } from "@collhive/chat-core";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import ChatScreen from "./ChatScreen";

class FakeWebSocket {
  static lastInstance: FakeWebSocket | null = null;
  onopen: ((event: Event) => void) | null = null;
  onerror: ((event: Event) => void) | null = null;
  onclose: ((event: CloseEvent) => void) | null = null;
  onmessage: ((event: MessageEvent) => void) | null = null;
  readonly url: string;
  readonly sent: Record<string, unknown>[] = [];
  constructor(url: string) {
    this.url = url;
    FakeWebSocket.lastInstance = this;
  }
  send(data: string) {
    this.sent.push(JSON.parse(data));
  }
  close() {}
  triggerOpen() {
    this.onopen?.(new Event("open"));
  }
  triggerFrame(frame: unknown) {
    this.onmessage?.(new MessageEvent("message", { data: JSON.stringify(frame) }));
  }
}

const CONV_ID = "conv-1";
const REQUEST = "Save how we built the weekly report as a skill called Weekly report";
const OTHER_REQUEST = "Save the old one as a skill";

type Msg = Record<string, unknown>;

function message(sequence: number, role: "user" | "assistant", content: string, extra: Msg = {}) {
  return {
    retry: null,
    cut_off: false,
    id: `m-${sequence}`,
    sequence,
    role,
    content,
    created_at: "2026-11-24T10:00:00Z",
    trace_events: [],
    is_error: false,
    is_clarification: false,
    images: [],
    automation_run_id: null,
    ...extra,
  };
}

let MESSAGES: Msg[] = [];
const fetchCalls: { url: string; method: string; body: string | null }[] = [];

function makeFakeFetch() {
  return vi.fn().mockImplementation((url: string, init?: RequestInit) => {
    const json = (body: unknown) =>
      Promise.resolve(new Response(JSON.stringify(body), { status: 200 }));
    fetchCalls.push({
      url,
      method: init?.method ?? "GET",
      body: typeof init?.body === "string" ? init.body : null,
    });
    if (url.includes("/api/tenant/config")) {
      return json({
        detailed_view_mode: "default_off",
        app_display_name: "CollHive",
        welcome_message: null,
        support_email: null,
      });
    }
    if (url.includes("/api/me")) {
      return json({ id: "u1", email: "u@test.com", display_name: "Test", role: "user" });
    }
    if (/\/api\/conversations\/[^/?]+\/draft$/.test(url)) {
      return Promise.resolve(new Response(null, { status: 204 }));
    }
    if (url.includes("/attachments") && init?.method === "POST") {
      return Promise.resolve(
        new Response(
          JSON.stringify({
            attachment_id: "up-1",
            filename: "a.png",
            media_type: "image/png",
            byte_size: 3,
          }),
          { status: 201 }
        )
      );
    }
    if (url.includes(`/messages/`) && init?.method === "PATCH") {
      return Promise.resolve(new Response(null, { status: 204 }));
    }
    if (url.includes(`/api/conversations/${CONV_ID}`)) {
      return json({
        id: CONV_ID,
        created_at: "2026-11-24T10:00:00Z",
        last_message_at: "2026-11-24T10:00:00Z",
        message_count: MESSAGES.length,
        title: "Weekly report",
        personas: [{ id: "p1", name: "Finance", icon_url: null, available: true }],
        is_monitoring: false,
        draft: { text: "my saved draft", updated_at: "2026-11-24T09:00:00Z" },
        messages: MESSAGES,
      });
    }
    if (url.includes("/api/conversations/groups")) {
      return Promise.resolve(new Response("[]", { status: 200 }));
    }
    if (url.includes("/api/conversations")) {
      return json([
        {
          id: CONV_ID,
          created_at: "2026-11-24T10:00:00Z",
          last_message_at: "2026-11-24T10:00:00Z",
          message_count: MESSAGES.length,
          title: "Weekly report",
          pinned: false,
          personas: [{ id: "p1", name: "Finance", icon_url: null, available: true }],
        },
      ]);
    }
    if (url.includes("/api/skills")) {
      return json([
        {
          id: "skill-digest",
          name: "weekly-digest",
          display_name: "Weekly digest",
          description: null,
          persona_ids: ["p1"],
          expects: null,
          tools: [],
        },
      ]);
    }
    if (url.includes("/api/personas")) {
      return json([
        { id: "p1", name: "Finance", description: null, icon_url: null, skill_count: 1 },
      ]);
    }
    if (url.includes("/api/automations")) {
      return json([]);
    }
    return Promise.resolve(new Response(JSON.stringify({ detail: "not found" }), { status: 404 }));
  });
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

let originalWebSocket: typeof WebSocket;
let originalFetch: typeof fetch;

beforeEach(() => {
  fetchCalls.length = 0;
  MESSAGES = [
    message(1, "user", "first question"),
    message(2, "assistant", "An earlier answer.", {
      // The server never sends this on a non-latest message; a client must not show it anyway.
      save_as_suggestion: { kind: "skill", request: OTHER_REQUEST },
    }),
    message(3, "user", "build the weekly report"),
    message(4, "assistant", "Here is the weekly report.", {
      save_as_suggestion: { kind: "skill", request: REQUEST },
    }),
  ];
  originalWebSocket = globalThis.WebSocket;
  originalFetch = globalThis.fetch;
  // biome-ignore lint/suspicious/noExplicitAny: replacing global for tests
  (globalThis as any).WebSocket = FakeWebSocket;
  FakeWebSocket.lastInstance = null;
  globalThis.fetch = makeFakeFetch() as unknown as typeof fetch;
  window.HTMLElement.prototype.scrollIntoView = vi.fn();
});

afterEach(() => {
  globalThis.WebSocket = originalWebSocket;
  globalThis.fetch = originalFetch;
  vi.restoreAllMocks();
});

async function renderLoaded(waitFor_ = "Here is the weekly report.") {
  function Wrapper({ children }: { children: ReactNode }) {
    return <PlatformAdapterProvider adapter={makeAdapter()}>{children}</PlatformAdapterProvider>;
  }
  render(
    <Wrapper>
      <ChatScreen onSignOut={vi.fn()} />
    </Wrapper>
  );
  await waitFor(() => expect(FakeWebSocket.lastInstance).not.toBeNull());
  await act(async () => {
    FakeWebSocket.lastInstance?.triggerOpen();
  });
  await waitFor(() => expect(screen.getByText(waitFor_)).toBeTruthy());
  return FakeWebSocket.lastInstance as FakeWebSocket;
}

describe("ChatScreen - the save-as chip", () => {
  it("shows the chip on the latest answer only, labelled by kind, with the request as its tooltip", async () => {
    await renderLoaded();
    const chips = screen.getAllByTestId("save-as-chip");
    expect(chips).toHaveLength(1);
    const use = screen.getByTestId("save-as-chip-use");
    expect(use).toHaveTextContent("Save as a skill");
    expect(use).toHaveAttribute("title", REQUEST);
    const describedBy = use.getAttribute("aria-describedby") as string;
    expect(document.getElementById(describedBy)).toHaveTextContent(REQUEST);
    // It sits under the latest answer, not the earlier one.
    const latest = screen.getByText("Here is the weekly report.");
    expect(
      latest.compareDocumentPosition(chips[0]) & Node.DOCUMENT_POSITION_FOLLOWING
    ).toBeTruthy();
    expect(screen.queryByTitle(OTHER_REQUEST)).toBeNull();
  });

  it("labels an automation suggestion 'Automate this'", async () => {
    MESSAGES[3] = {
      ...MESSAGES[3],
      save_as_suggestion: { kind: "automation", request: "Run this every Monday" },
    };
    await renderLoaded();
    expect(screen.getByTestId("save-as-chip-use")).toHaveTextContent("Automate this");
  });

  it("a click sends the request as the employee's next message and the chip goes", async () => {
    const user = userEvent.setup();
    const ws = await renderLoaded();

    await user.click(screen.getByTestId("save-as-chip-use"));
    const sent = ws.sent.filter((f) => "message" in f);
    expect(sent).toHaveLength(1);
    expect(sent[0]).toMatchObject({ message: REQUEST, conversation_id: CONV_ID });
    // It shows in the transcript as the employee's own message.
    await waitFor(() => expect(screen.getByText(REQUEST)).toBeTruthy());
    expect(screen.queryByTestId("save-as-chip")).toBeNull();
    // Nothing was created or patched by the click itself.
    expect(fetchCalls.some((c) => c.method === "PATCH")).toBe(false);
  });

  it("the x hides it, PATCHes the message so a reload does not bring it back", async () => {
    const user = userEvent.setup();
    const ws = await renderLoaded();

    await user.click(screen.getByTestId("save-as-chip-dismiss"));
    await waitFor(() => expect(screen.queryByTestId("save-as-chip")).toBeNull());
    const patch = fetchCalls.find((c) => c.method === "PATCH");
    expect(patch?.url).toContain(`/api/conversations/${CONV_ID}/messages/m-4`);
    expect(JSON.parse(patch?.body ?? "{}")).toEqual({ dismiss_save_as_suggestion: true });
    // Nothing was sent as a message.
    expect(ws.sent.filter((f) => "message" in f)).toHaveLength(0);
  });

  it("the chip stays when the PATCH fails", async () => {
    const user = userEvent.setup();
    await renderLoaded();
    const base = globalThis.fetch as unknown as ReturnType<typeof vi.fn>;
    globalThis.fetch = vi
      .fn()
      .mockImplementation((url: string, init?: RequestInit) =>
        init?.method === "PATCH"
          ? Promise.resolve(new Response("{}", { status: 500 }))
          : base(url, init)
      ) as unknown as typeof fetch;
    await user.click(screen.getByTestId("save-as-chip-dismiss"));
    await waitFor(() => expect(screen.getByTestId("save-as-chip-dismiss")).not.toBeDisabled());
    expect(screen.getByTestId("save-as-chip")).toBeTruthy();
  });

  it("a live answer's response frame brings a new chip, and only that one shows", async () => {
    const user = userEvent.setup();
    const ws = await renderLoaded();
    await user.click(screen.getByTestId("save-as-chip-use"));
    const turnId = ws.sent.filter((f) => "message" in f)[0].client_turn_id as string;
    // While the turn runs there is no chip.
    expect(screen.queryByTestId("save-as-chip")).toBeNull();

    await act(async () => {
      ws.triggerFrame({
        type: "response",
        turn_id: turnId,
        content: "Done - saved it. Want it weekly?",
        message_id: "m-6",
        save_as_suggestion: { kind: "automation", request: "Run it every Monday at 9" },
      });
    });
    await waitFor(() => expect(screen.getAllByTestId("save-as-chip")).toHaveLength(1));
    expect(screen.getByTestId("save-as-chip-use")).toHaveTextContent("Automate this");
    expect(screen.getByTestId("save-as-chip-use")).toHaveAttribute(
      "title",
      "Run it every Monday at 9"
    );
    // Dismissing it PATCHes the new answer's own message id.
    await user.click(screen.getByTestId("save-as-chip-dismiss"));
    await waitFor(() => expect(screen.queryByTestId("save-as-chip")).toBeNull());
    expect(fetchCalls.find((c) => c.method === "PATCH")?.url).toContain("/messages/m-6");
  });

  it("a click leaves the composer's typed text, attachment and invoked skill untouched, and sends no skill or file", async () => {
    const user = userEvent.setup();
    const ws = await renderLoaded();
    const box = document.querySelector("textarea") as HTMLTextAreaElement;

    // An invoked skill chip, an attached file and some typed text.
    fireEvent.change(box, { target: { value: "/weekly" } });
    fireEvent.keyDown(box, { key: "Enter" });
    await waitFor(() => expect(screen.getByTestId("invoked-skill-chip")).toBeTruthy());
    fireEvent.change(document.querySelector("input[type=file]") as HTMLInputElement, {
      target: { files: [new File(["png"], "a.png", { type: "image/png" })] },
    });
    await waitFor(() => expect(screen.getByLabelText("Remove a.png")).toBeTruthy());
    fireEvent.change(box, { target: { value: "half typed" } });

    await user.click(screen.getByTestId("save-as-chip-use"));

    const sent = ws.sent.filter((f) => "message" in f);
    expect(sent).toHaveLength(1);
    expect(sent[0].message).toBe(REQUEST);
    expect(sent[0].skill_id).toBeUndefined();
    expect(sent[0].attachment_ids).toBeUndefined();
    expect((document.querySelector("textarea") as HTMLTextAreaElement).value).toBe("half typed");
    expect(screen.getByTestId("invoked-skill-chip")).toBeTruthy();
    expect(screen.getByLabelText("Remove a.png")).toBeTruthy();
  });

  it("a click keeps the saved draft: the frame says so, the pill stays and survives a remount", async () => {
    const user = userEvent.setup();
    const ws = await renderLoaded();
    expect(screen.getByTestId("draft-pill")).toBeTruthy();

    await user.click(screen.getByTestId("save-as-chip-use"));
    const sent = ws.sent.filter((f) => "message" in f);
    expect(sent[0].keep_draft).toBe(true);
    expect(screen.getByTestId("draft-pill")).toBeTruthy();
    expect(fetchCalls.some((c) => /\/draft$/.test(c.url))).toBe(false);

    // A normal send does not set it.
    cleanup();
    FakeWebSocket.lastInstance = null;
    const ws2 = await renderLoaded();
    expect(screen.getByTestId("draft-pill")).toBeTruthy();
    const box = document.querySelector("textarea") as HTMLTextAreaElement;
    fireEvent.change(box, { target: { value: "a normal message" } });
    await act(async () => {
      screen.getByLabelText("Send").click();
    });
    const normal = ws2.sent.filter((f) => "message" in f);
    expect(normal[0].keep_draft).toBeUndefined();
  });

  it("a failed dismiss shows a small inline alert and keeps the chip", async () => {
    const user = userEvent.setup();
    await renderLoaded();
    const base = globalThis.fetch as unknown as ReturnType<typeof vi.fn>;
    globalThis.fetch = vi
      .fn()
      .mockImplementation((url: string, init?: RequestInit) =>
        init?.method === "PATCH"
          ? Promise.resolve(new Response("{}", { status: 500 }))
          : base(url, init)
      ) as unknown as typeof fetch;
    await user.click(screen.getByTestId("save-as-chip-dismiss"));
    expect(await screen.findByText("Could not hide the suggestion. Try again.")).toBeTruthy();
    expect(screen.getByTestId("save-as-chip")).toBeTruthy();
  });
});
