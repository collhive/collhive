/**
 * The Studio Assistant's Debug toggle follows `/api/me`'s `can_debug` — the
 * caller's per-user debug grant — not the dev-bypass token. A
 * dev-bypass session without the grant gets no toggle and never sends
 * `debug: true`; the server gates the payloads on the same flag.
 *
 * External seams mocked: `useAdminAgent` (the WebSocket), `@/lib/client`
 * (`getMe()` is a real HTTP call) and `@/lib/auth` (the stored token).
 * `useCurrentAdmin` runs for real.
 */
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

const mockSend = vi.fn();
const mockAgent = {
  turns: [],
  isStreaming: false,
  send: mockSend,
  reset: vi.fn(),
  respondConfirm: vi.fn(),
};
vi.mock("../_lib/useAdminAgent", () => ({
  useAdminAgent: () => mockAgent,
}));

const mockGetMe = vi.fn();
// Stable identity — useCurrentAdmin's effect depends on the client object.
const mockClient = { getMe: mockGetMe };
vi.mock("@/lib/client", () => ({
  useClient: () => mockClient,
}));

let mockToken = "dev";
vi.mock("@/lib/auth", () => ({
  useAuth: () => ({ token: mockToken }),
}));

import { AgentPanel } from "./AgentPanel";

function me(canDebug: boolean) {
  return {
    id: "u1",
    email: "admin@example.com",
    display_name: "Admin",
    active: true,
    role: "admin",
    is_dev_seed: true,
    can_debug: canDebug,
    last_seen_at: null,
    created_at: "2026-01-01T00:00:00Z",
  };
}

async function renderPanel() {
  render(<AgentPanel />);
  await waitFor(() => expect(mockGetMe).toHaveBeenCalled());
  // Let the getMe() promise settle into state.
  await act(async () => {});
}

function sendPrompt(text: string) {
  fireEvent.change(screen.getByPlaceholderText("Ask the assistant…"), {
    target: { value: text },
  });
  fireEvent.click(screen.getByRole("button", { name: "Send" }));
}

beforeEach(() => {
  mockSend.mockReset();
  mockGetMe.mockReset();
  mockToken = "dev";
  window.HTMLElement.prototype.scrollIntoView = vi.fn();
});

describe("AgentPanel — the Debug toggle follows /api/me can_debug", () => {
  it("renders the toggle and sends debug when the caller holds the grant", async () => {
    mockToken = "a-real-session";
    mockGetMe.mockResolvedValue(me(true));
    await renderPanel();

    const toggle = await screen.findByRole("button", { name: "Debug" });
    fireEvent.click(toggle);
    sendPrompt("hello");

    expect(mockSend).toHaveBeenCalledWith("hello", { detailed: false, debug: true });
  });

  it("hides the toggle and never sends debug for a dev-bypass session without the grant", async () => {
    mockGetMe.mockResolvedValue(me(false));
    await renderPanel();

    expect(screen.queryByRole("button", { name: "Debug" })).toBeNull();
    sendPrompt("hello");
    expect(mockSend).toHaveBeenCalledWith("hello", { detailed: false, debug: false });
  });
});

describe("AgentPanel — the composer and the message list", () => {
  it("has no keyboard hint line under the composer", async () => {
    mockGetMe.mockResolvedValue(me(false));
    await renderPanel();
    expect(screen.queryByText(/Enter to send/)).toBeNull();
    expect(screen.queryByText(/Shift\+Enter/)).toBeNull();
  });

  it("Enter sends the prompt and Shift+Enter does not", async () => {
    mockGetMe.mockResolvedValue(me(false));
    await renderPanel();
    const box = screen.getByPlaceholderText("Ask the assistant…");
    fireEvent.change(box, { target: { value: "hello" } });

    fireEvent.keyDown(box, { key: "Enter", shiftKey: true });
    expect(mockSend).not.toHaveBeenCalled();

    fireEvent.keyDown(box, { key: "Enter" });
    expect(mockSend).toHaveBeenCalledWith("hello", { detailed: false, debug: false });
  });

  it("paints the message list --color-ink, the header and composer keep --color-chrome", async () => {
    mockGetMe.mockResolvedValue(me(false));
    const { container } = render(<AgentPanel />);
    await act(async () => {});
    const root = container.firstElementChild as HTMLElement;
    expect(root.style.background).toBe("var(--color-chrome)");
    const list = screen.getByText(/Ask me to help configure/).parentElement as HTMLElement;
    expect(list.style.background).toBe("var(--color-ink)");
  });
});
