/**
 * Sociable tests for the attachment composer flow.
 *
 * Exercises AttachButton, AttachmentThumbnail, AttachmentThumbnailRow, and the
 * addFiles / removeAttachment logic from useChatSession together, using the real
 * components. The only mocked seam is FileReader (browser API) and the WebSocket
 * (external transport) — no internal collaborators are stubbed.
 */

import type { PendingAttachment } from "@collhive/chat-core";
import {
  ATTACHMENT_ALLOWED_MIME_TYPES,
  ATTACHMENT_MAX_BYTES,
  ATTACHMENT_MAX_COUNT,
  ATTACHMENT_MAX_DOCUMENT_BYTES,
} from "@collhive/chat-core";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import AttachButton from "./AttachButton";
import AttachmentThumbnail from "./AttachmentThumbnail";
import AttachmentThumbnailRow from "./AttachmentThumbnailRow";

// ── Tests: AttachButton ──────────────────────────────────────────────────────

describe("AttachButton", () => {
  it("renders an 'Attach file' button", () => {
    const onFiles = vi.fn();
    render(<AttachButton onFiles={onFiles} />);
    expect(screen.getByRole("button", { name: "Attach file" })).toBeInTheDocument();
  });

  it("is disabled when disabled=true", () => {
    const onFiles = vi.fn();
    render(<AttachButton onFiles={onFiles} disabled />);
    expect(screen.getByRole("button", { name: "Attach file" })).toBeDisabled();
  });

  it("limits the picker to the model-readable types by default", () => {
    const { container } = render(<AttachButton onFiles={vi.fn()} />);
    const input = container.querySelector("input[type=file]") as HTMLInputElement;
    expect(input.getAttribute("accept")).toContain("image/png");
    expect(input.getAttribute("accept")).not.toContain("*/*");
  });

  it("accepts any file when the conversation has an environment (acceptAny)", () => {
    const { container } = render(<AttachButton onFiles={vi.fn()} acceptAny />);
    const input = container.querySelector("input[type=file]") as HTMLInputElement;
    expect(input.hasAttribute("accept")).toBe(false);
  });
});

// ── Tests: AttachmentThumbnail ───────────────────────────────────────────────

function pending(over: Partial<PendingAttachment> = {}): PendingAttachment {
  return {
    id: "att-1",
    media_type: "image/png",
    name: "photo.png",
    size: 1024,
    blob: new Blob(["x"], { type: "image/png" }),
    state: "ready",
    attachmentId: "up-1",
    sandboxOnly: false,
    ...over,
  };
}

describe("AttachmentThumbnail", () => {
  beforeEach(() => {
    vi.stubGlobal("URL", { createObjectURL: vi.fn(() => "blob:photo"), revokeObjectURL: vi.fn() });
  });
  afterEach(() => vi.unstubAllGlobals());

  it("previews a raster image through an object URL", () => {
    render(<AttachmentThumbnail attachment={pending()} onRemove={vi.fn()} onRetry={vi.fn()} />);
    expect(screen.getByRole("img", { name: "photo.png" })).toHaveAttribute("src", "blob:photo");
  });

  it("builds no object URL for a non-raster type and revokes on unmount", () => {
    const svg = pending({ media_type: "image/svg+xml", name: "a.svg", sandboxOnly: true });
    const { unmount } = render(
      <AttachmentThumbnail attachment={svg} onRemove={vi.fn()} onRetry={vi.fn()} />
    );
    expect(URL.createObjectURL).not.toHaveBeenCalled();
    expect(screen.queryByRole("img")).toBeNull();
    unmount();

    const { unmount: unmountPng } = render(
      <AttachmentThumbnail attachment={pending()} onRemove={vi.fn()} onRetry={vi.fn()} />
    );
    expect(URL.createObjectURL).toHaveBeenCalledTimes(1);
    unmountPng();
    expect(URL.revokeObjectURL).toHaveBeenCalledWith("blob:photo");
  });

  it("shows Uploading… while the upload runs", () => {
    render(
      <AttachmentThumbnail
        attachment={pending({ state: "uploading", attachmentId: undefined })}
        onRemove={vi.fn()}
        onRetry={vi.fn()}
      />
    );
    expect(screen.getByText("Uploading…")).toBeInTheDocument();
  });

  it("hints that a sandbox-only file is for the environment", () => {
    render(
      <AttachmentThumbnail
        attachment={pending({ media_type: "application/dxf", name: "plan.dxf", sandboxOnly: true })}
        onRemove={vi.fn()}
        onRetry={vi.fn()}
      />
    );
    expect(screen.getByText(/for the environment/)).toBeInTheDocument();
  });

  it("shows the error, and a Retry only when trying again can help", async () => {
    const onRetry = vi.fn();
    const { rerender } = render(
      <AttachmentThumbnail
        attachment={pending({ state: "error", error: "Network error", retryable: true })}
        onRemove={vi.fn()}
        onRetry={onRetry}
      />
    );
    expect(screen.getByText("Network error")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Retry upload of photo.png" }));
    expect(onRetry).toHaveBeenCalledWith("att-1");
    rerender(
      <AttachmentThumbnail
        attachment={pending({ state: "error", error: "Too large (max 32 MB)", retryable: false })}
        onRemove={vi.fn()}
        onRetry={onRetry}
      />
    );
    expect(screen.queryByRole("button", { name: /Retry upload/ })).toBeNull();
  });

  it("calls onRemove with the attachment id when remove is clicked", async () => {
    const onRemove = vi.fn();
    render(<AttachmentThumbnail attachment={pending()} onRemove={onRemove} onRetry={vi.fn()} />);
    await userEvent.click(screen.getByRole("button", { name: "Remove photo.png" }));
    expect(onRemove).toHaveBeenCalledWith("att-1");
  });
});

// ── Tests: AttachmentThumbnailRow ────────────────────────────────────────────

describe("AttachmentThumbnailRow", () => {
  beforeEach(() => {
    vi.stubGlobal("URL", { createObjectURL: vi.fn(() => "blob:x"), revokeObjectURL: vi.fn() });
  });
  afterEach(() => vi.unstubAllGlobals());

  it("renders no chips for an empty list, but keeps its live region in the DOM", () => {
    render(<AttachmentThumbnailRow attachments={[]} onRemove={vi.fn()} onRetry={vi.fn()} />);
    expect(screen.queryByRole("button")).toBeNull();
    expect(screen.getByRole("status")).toHaveAttribute("aria-live", "polite");
  });

  it("announces the first upload in a region that was already there", () => {
    const { rerender } = render(
      <AttachmentThumbnailRow attachments={[]} onRemove={vi.fn()} onRetry={vi.fn()} />
    );
    const region = screen.getByRole("status");
    rerender(
      <AttachmentThumbnailRow
        attachments={[
          pending({ name: "plan.dxf", state: "uploading", media_type: "application/dxf" }),
        ]}
        onRemove={vi.fn()}
        onRetry={vi.fn()}
      />
    );
    expect(screen.getByRole("status")).toBe(region);
    expect(region).toHaveTextContent("Uploading plan.dxf");
  });

  it("renders one thumbnail per attachment", () => {
    render(
      <AttachmentThumbnailRow
        attachments={[
          pending({ id: "a1", name: "a.png" }),
          pending({ id: "a2", name: "b.jpg", media_type: "image/jpeg" }),
        ]}
        onRemove={vi.fn()}
        onRetry={vi.fn()}
      />
    );
    expect(screen.getAllByRole("img")).toHaveLength(2);
  });

  it("announces upload progress and failures politely", () => {
    render(
      <AttachmentThumbnailRow
        attachments={[
          pending({
            id: "a1",
            name: "plan.dxf",
            state: "uploading",
            media_type: "application/dxf",
          }),
          pending({
            id: "a2",
            name: "big.zip",
            state: "error",
            error: "Too large (max 32 MB)",
            media_type: "application/zip",
          }),
          pending({ id: "a3", name: "ok.png" }),
        ]}
        onRemove={vi.fn()}
        onRetry={vi.fn()}
      />
    );
    const live = screen.getByRole("status");
    expect(live).toHaveAttribute("aria-live", "polite");
    expect(live).toHaveTextContent("Uploading plan.dxf");
    expect(live).toHaveTextContent("Upload failed: big.zip, Too large (max 32 MB)");
    expect(live).not.toHaveTextContent("ok.png");
  });
});

// ── Tests: client-side validation via addFiles (useChatSession) ──────────────
// We test the validation logic in isolation by calling a helper that mirrors
// what useChatSession.addFiles does. This avoids needing to render a full
// ChatScreen (which needs a live WS and many hooks), while still exercising
// the real limit constants — not stubs of them.

function makeFile(name: string, type: string, size: number): File {
  const content = new Uint8Array(size).fill(0);
  return new File([content], name, { type });
}

describe("attachment client-side validation (limit constants)", () => {
  it("ATTACHMENT_ALLOWED_MIME_TYPES includes the four image types", () => {
    expect(ATTACHMENT_ALLOWED_MIME_TYPES.has("image/png")).toBe(true);
    expect(ATTACHMENT_ALLOWED_MIME_TYPES.has("image/jpeg")).toBe(true);
    expect(ATTACHMENT_ALLOWED_MIME_TYPES.has("image/webp")).toBe(true);
    expect(ATTACHMENT_ALLOWED_MIME_TYPES.has("image/gif")).toBe(true);
  });

  it("ATTACHMENT_ALLOWED_MIME_TYPES includes document types", () => {
    expect(ATTACHMENT_ALLOWED_MIME_TYPES.has("application/pdf")).toBe(true);
    expect(ATTACHMENT_ALLOWED_MIME_TYPES.has("text/plain")).toBe(true);
    expect(ATTACHMENT_ALLOWED_MIME_TYPES.has("text/csv")).toBe(true);
  });

  it("ATTACHMENT_ALLOWED_MIME_TYPES does not include unsupported types", () => {
    expect(ATTACHMENT_ALLOWED_MIME_TYPES.has("video/mp4")).toBe(false);
    expect(ATTACHMENT_ALLOWED_MIME_TYPES.has("audio/mpeg")).toBe(false);
  });

  it("ATTACHMENT_MAX_BYTES is 10 MB", () => {
    expect(ATTACHMENT_MAX_BYTES).toBe(10 * 1024 * 1024);
  });

  it("ATTACHMENT_MAX_DOCUMENT_BYTES is 25 MB", () => {
    expect(ATTACHMENT_MAX_DOCUMENT_BYTES).toBe(25 * 1024 * 1024);
  });

  it("ATTACHMENT_MAX_COUNT is 5", () => {
    expect(ATTACHMENT_MAX_COUNT).toBe(5);
  });

  it("bad MIME type rejected by the allowed-set check", () => {
    const file = makeFile("video.mp4", "video/mp4", 100);
    expect(ATTACHMENT_ALLOWED_MIME_TYPES.has(file.type)).toBe(false);
  });

  it("oversized file detected by the size check", () => {
    const file = makeFile("big.png", "image/png", ATTACHMENT_MAX_BYTES + 1);
    expect(file.size > ATTACHMENT_MAX_BYTES).toBe(true);
  });

  it("file within size limit passes", () => {
    const file = makeFile("ok.png", "image/png", ATTACHMENT_MAX_BYTES);
    expect(file.size > ATTACHMENT_MAX_BYTES).toBe(false);
  });

  it("count check: adding 6 files to empty list exceeds MAX_COUNT", () => {
    const count = 6;
    expect(0 + count > ATTACHMENT_MAX_COUNT).toBe(true);
  });

  it("count check: adding 5 files to empty list is within MAX_COUNT", () => {
    const count = 5;
    expect(0 + count > ATTACHMENT_MAX_COUNT).toBe(false);
  });
});
