/**
 * AgentPanel — attaching files to a message and downloading what a tool produced. Same seams as AgentPanel.test.tsx: `useAdminAgent` (the WebSocket) and `@/lib/client`
 * (the upload/discard HTTP calls); `useAdminAgentFiles` and the chips run for real.
 */
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { AdminTurn } from "../_lib/adminTurn";

const mockSend = vi.fn();
const mockDownload = vi.fn();
const mockAgent = {
  turns: [] as AdminTurn[],
  isStreaming: false,
  ready: true,
  connection: "open",
  send: mockSend,
  reset: vi.fn(),
  respondConfirm: vi.fn(),
  downloadFile: mockDownload,
};
vi.mock("../_lib/useAdminAgent", () => ({
  useAdminAgent: () => mockAgent,
}));

const mockUpload = vi.fn();
const mockDiscard = vi.fn();
const mockClient = {
  getMe: vi.fn(),
  admin: { uploadAdminAgentFile: mockUpload, discardAdminAgentFile: mockDiscard },
};
vi.mock("@/lib/client", () => ({
  useClient: () => mockClient,
}));
vi.mock("@/lib/auth", () => ({
  useAuth: () => ({ token: "dev" }),
}));

import { AgentPanel } from "./AgentPanel";

const stored = (id: string, name: string) => ({
  id,
  number: 1,
  token: "<attachment:1>",
  direction: "upload",
  name,
  content_type: "application/zip",
  size: 2048,
  expired: false,
});

async function renderPanel() {
  mockClient.getMe.mockResolvedValue({
    id: "u1",
    email: "a@example.com",
    display_name: "Admin",
    active: true,
    role: "admin",
    is_dev_seed: false,
    can_debug: false,
    last_seen_at: null,
    created_at: "2026-01-01T00:00:00Z",
  });
  render(<AgentPanel />);
  await act(async () => {});
}

function attach(...files: File[]) {
  fireEvent.change(screen.getByLabelText("Attach files"), { target: { files } });
}

function type(text: string) {
  fireEvent.change(screen.getByPlaceholderText("Ask the assistant…"), { target: { value: text } });
}

beforeEach(() => {
  mockSend.mockReset();
  mockSend.mockReturnValue(true);
  mockAgent.ready = true;
  mockAgent.connection = "open";
  mockDownload.mockReset();
  mockUpload.mockReset();
  mockDiscard.mockReset().mockResolvedValue(undefined);
  mockAgent.turns = [];
  window.HTMLElement.prototype.scrollIntoView = vi.fn();
});

describe("AgentPanel — attaching files", () => {
  it("uploads an attached file, shows its chip, and sends it with the message", async () => {
    mockUpload.mockResolvedValue(stored("f1", "smb.zip"));
    await renderPanel();
    attach(new File(["zip"], "smb.zip", { type: "application/zip" }));
    expect(mockUpload).toHaveBeenCalledTimes(1);
    expect(await screen.findByText("smb.zip")).toBeTruthy();
    await waitFor(() => expect(screen.queryByText("Uploading…")).toBeNull());

    type("import this");
    fireEvent.click(screen.getByRole("button", { name: "Send" }));
    expect(mockSend).toHaveBeenCalledWith("import this", {
      detailed: false,
      debug: false,
      files: [
        {
          id: "f1",
          token: "<attachment:1>",
          name: "smb.zip",
          size: 2048,
          contentType: "application/zip",
        },
      ],
    });
    // The composer is emptied; the server keeps the file with the prompt (no discard).
    expect(screen.queryByText("smb.zip")).toBeNull();
    expect(mockDiscard).not.toHaveBeenCalled();
  });

  it("keeps the attached file on the composer when the prompt is declined", async () => {
    mockUpload.mockResolvedValue(stored("f1", "smb.zip"));
    mockSend.mockReturnValue(false);
    await renderPanel();
    attach(new File(["zip"], "smb.zip", { type: "application/zip" }));
    await waitFor(() => expect(screen.queryByText("Uploading…")).toBeNull());
    type("import this");
    fireEvent.click(screen.getByRole("button", { name: "Send" }));
    expect(mockSend).toHaveBeenCalledTimes(1);
    expect(screen.getByText("smb.zip")).toBeTruthy();

    mockSend.mockReturnValue(true);
    fireEvent.click(screen.getByRole("button", { name: "Send" }));
    expect(mockSend.mock.calls[1][1].files).toHaveLength(1);
    expect(screen.queryByText("smb.zip")).toBeNull();
  });

  it("waits for an upload in flight before it sends", async () => {
    let finish: (v: unknown) => void = () => {};
    mockUpload.mockReturnValue(new Promise((resolve) => (finish = resolve)));
    await renderPanel();
    attach(new File(["zip"], "smb.zip"));
    type("import this");
    const send = screen.getByRole("button", { name: "Send" }) as HTMLButtonElement;
    expect(send.disabled).toBe(true);
    await act(async () => finish(stored("f1", "smb.zip")));
    await waitFor(() => expect(send.disabled).toBe(false));
  });

  it("takes an attachment back with the chip's remove control", async () => {
    mockUpload.mockResolvedValue(stored("f1", "smb.zip"));
    await renderPanel();
    attach(new File(["zip"], "smb.zip"));
    await waitFor(() => expect(screen.queryByText("Uploading…")).toBeNull());
    fireEvent.click(screen.getByRole("button", { name: "Remove smb.zip" }));
    expect(screen.queryByText("smb.zip")).toBeNull();
    await waitFor(() => expect(mockDiscard).toHaveBeenCalledWith("f1"));
  });

  it("shows why an upload failed and does not send that file", async () => {
    mockUpload.mockRejectedValue(
      Object.assign(new Error("API error 413"), {
        status: 413,
        detail: { code: "file_too_large", message: "The file is larger than 16 MB." },
      })
    );
    await renderPanel();
    attach(new File(["zip"], "big.zip"));
    expect((await screen.findByRole("alert")).textContent).toContain("larger than 16 MB");
    type("go on");
    fireEvent.click(screen.getByRole("button", { name: "Send" }));
    expect(mockSend).toHaveBeenCalledWith("go on", { detailed: false, debug: false });
  });

  it("downloads a file a tool produced from the chip under the answer", async () => {
    mockAgent.turns = [
      {
        id: "t1",
        userText: "export it",
        responseText: "Exported.",
        status: "done",
        traceEvents: [],
        files: [
          {
            id: "f9",
            token: "<attachment:3>",
            name: "shares-1.0.0.zip",
            size: 900,
            contentType: "application/zip",
          },
        ],
      },
    ];
    await renderPanel();
    fireEvent.click(screen.getByRole("button", { name: "Download shares-1.0.0.zip" }));
    expect(mockDownload).toHaveBeenCalledWith(expect.objectContaining({ id: "f9" }));
  });

  it("says so when a download fails", async () => {
    mockDownload.mockRejectedValue(new Error("Network down"));
    mockAgent.turns = [
      {
        id: "t1",
        userText: "export it",
        responseText: "Exported.",
        status: "done",
        traceEvents: [],
        files: [{ id: "f9", token: "<attachment:3>", name: "x.zip", size: 9, contentType: "z" }],
      },
    ];
    await renderPanel();
    fireEvent.click(screen.getByRole("button", { name: "Download x.zip" }));
    expect((await screen.findByRole("alert")).textContent).toContain("Network down");
  });
});
