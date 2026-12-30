/**
 * "Improve my prompt" in the Studio Assistant's composer: the button follows `/api/me`'s
 * `can_improve_prompt` and a non-empty draft; one call per click carrying the open page; the
 * suggestion changes the draft only through Use, and Undo restores it exactly.
 */
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

const mockSend = vi.fn();
const mockAgent = {
  turns: [],
  isStreaming: false,
  ready: true,
  connection: "open",
  send: mockSend,
  reset: vi.fn(),
  respondConfirm: vi.fn(),
};
vi.mock("../_lib/useAdminAgent", () => ({ useAdminAgent: () => mockAgent }));

const mockGetMe = vi.fn();
const mockImprove = vi.fn();
const mockClient = { getMe: mockGetMe, admin: { improveAdminPrompt: mockImprove } };
vi.mock("@/lib/client", () => ({ useClient: () => mockClient }));
vi.mock("@/lib/auth", () => ({ useAuth: () => ({ token: "a-real-session" }) }));
vi.mock("next/navigation", () => ({ usePathname: () => "/admin/models" }));

import { AgentPanel } from "./AgentPanel";

const RESULT = {
  blocked: false,
  message: null,
  changes: [{ text: "Named the page" }],
  rewrite: "On the Models page, list the unused models.",
};

function me(can: boolean) {
  return {
    id: "u1",
    email: "a@example.com",
    display_name: "Admin",
    active: true,
    role: "admin",
    is_dev_seed: false,
    can_debug: false,
    can_improve_prompt: can,
    last_seen_at: null,
    created_at: "2026-01-01T00:00:00Z",
  };
}

async function renderPanel(can: boolean) {
  mockGetMe.mockResolvedValue(me(can));
  render(<AgentPanel />);
  await waitFor(() => expect(mockGetMe).toHaveBeenCalled());
  await act(async () => {});
}

const box = () => screen.getByPlaceholderText("Ask the assistant…") as HTMLTextAreaElement;
const type = (text: string) => fireEvent.change(box(), { target: { value: text } });
const improveBtn = () => screen.queryByRole("button", { name: "Improve my prompt" });

beforeEach(() => {
  vi.clearAllMocks();
  mockSend.mockReturnValue(true);
  mockImprove.mockResolvedValue(RESULT);
  window.HTMLElement.prototype.scrollIntoView = vi.fn();
});

describe("AgentPanel — Improve my prompt", () => {
  it("is drawn only when the feature is on and the box has text", async () => {
    await renderPanel(true);
    expect(improveBtn()).toBeNull();
    type("list unused models");
    expect(improveBtn()).not.toBeNull();
    type("   ");
    expect(improveBtn()).toBeNull();
  });

  it("is not drawn when the feature is off", async () => {
    await renderPanel(false);
    type("list unused models");
    expect(improveBtn()).toBeNull();
  });

  it("sends the draft and the open page, and leaves the draft until Use", async () => {
    await renderPanel(true);
    type("list unused models");
    fireEvent.click(improveBtn() as HTMLElement);
    await screen.findByTestId("improve-prompt-rewrite");
    expect(screen.getByTestId("improve-prompt-panel")).toHaveTextContent("Named the page");
    expect(mockImprove).toHaveBeenCalledWith({
      draft: "list unused models",
      page: "/admin/models",
      files: [],
    });
    expect(box().value).toBe("list unused models");
  });

  it("Use puts the rewrite in the box and Undo restores the exact draft", async () => {
    await renderPanel(true);
    type(" list unused models\n");
    fireEvent.click(improveBtn() as HTMLElement);
    await screen.findByTestId("improve-prompt-rewrite");
    fireEvent.click(screen.getByRole("button", { name: "Use" }));
    expect(box().value).toBe(RESULT.rewrite);
    fireEvent.click(screen.getByRole("button", { name: "Undo" }));
    expect(box().value).toBe(" list unused models\n");
    expect(screen.queryByRole("button", { name: "Undo" })).toBeNull();
  });

  it("Keep mine closes the panel, and sending ends Undo", async () => {
    await renderPanel(true);
    type("list unused models");
    fireEvent.click(improveBtn() as HTMLElement);
    await screen.findByTestId("improve-prompt-rewrite");
    fireEvent.click(screen.getByRole("button", { name: "Keep mine" }));
    expect(screen.queryByTestId("improve-prompt-panel")).toBeNull();
    expect(box().value).toBe("list unused models");

    fireEvent.click(improveBtn() as HTMLElement);
    await screen.findByTestId("improve-prompt-rewrite");
    fireEvent.click(screen.getByRole("button", { name: "Use" }));
    fireEvent.click(screen.getByRole("button", { name: "Send" }));
    expect(mockSend).toHaveBeenCalledWith(RESULT.rewrite, expect.anything());
    expect(screen.queryByRole("button", { name: "Undo" })).toBeNull();
  });

  it("shows one sentence and Try again when the call fails", async () => {
    await renderPanel(true);
    type("list unused models");
    mockImprove.mockRejectedValueOnce(new Error("boom"));
    fireEvent.click(improveBtn() as HTMLElement);
    expect(await screen.findByRole("alert")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    await screen.findByTestId("improve-prompt-rewrite");
    expect(mockImprove).toHaveBeenCalledTimes(2);
  });
});
