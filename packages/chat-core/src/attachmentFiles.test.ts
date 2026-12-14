import { ApiError } from "@collhive/api-client";
import { describe, expect, it, vi } from "vitest";
import {
  downloadAttachmentFile,
  fetchRasterPreview,
  formatBytes,
  isRasterPreviewType,
  NO_SANDBOX_FILES,
  sandboxFilePolicy,
  saveBlobInBrowser,
  uploadFailure,
  validateAttachableFiles,
} from "./attachmentFiles";

const file = (name: string, type: string, size: number) => ({
  blob: new Blob(["x"]),
  name,
  type,
  size,
});
const MB = 1024 * 1024;

describe("isRasterPreviewType", () => {
  it.each([
    "image/png",
    "image/jpeg",
    "image/webp",
    "image/gif",
    "IMAGE/PNG; charset=x",
  ])("previews %s", (t) => expect(isRasterPreviewType(t)).toBe(true));
  it.each([
    "image/svg+xml",
    "text/html",
    "application/pdf",
    "application/octet-stream",
    "",
    null,
  ])("never previews %s", (t) => expect(isRasterPreviewType(t)).toBe(false));
});

describe("sandboxFilePolicy", () => {
  const personas = [
    {
      id: "p1",
      attaches_environment: true,
      attaches_file_tools: true,
      sandbox_file_max_bytes: 32 * MB,
    },
    { id: "p2", attaches_environment: false, attaches_file_tools: false },
    // A service-only persona: no environment chip, but it takes files.
    {
      id: "p3",
      attaches_environment: false,
      attaches_file_tools: true,
      sandbox_file_max_bytes: 16 * MB,
    },
  ];
  it("follows the open conversation's detail flags", () => {
    expect(
      sandboxFilePolicy({
        detail: { accepts_sandbox_files: true, sandbox_file_max_bytes: 5 * MB },
        selectedPersonaIds: [],
        personas,
      })
    ).toEqual({ accepts: true, maxBytes: 5 * MB });
    expect(
      sandboxFilePolicy({
        detail: { accepts_sandbox_files: false },
        selectedPersonaIds: ["p1"],
        personas,
      }).accepts
    ).toBe(false);
  });
  it("before a conversation exists, follows the selected personas", () => {
    expect(sandboxFilePolicy({ selectedPersonaIds: ["p2"], personas })).toEqual(NO_SANDBOX_FILES);
    expect(sandboxFilePolicy({ selectedPersonaIds: ["p1", "p2"], personas })).toEqual({
      accepts: true,
      maxBytes: 32 * MB,
    });
  });
  it("a service-only persona accepts any file type on a new conversation", () => {
    expect(sandboxFilePolicy({ selectedPersonaIds: ["p3"], personas })).toEqual({
      accepts: true,
      maxBytes: 16 * MB,
    });
  });
  it("a just-created conversation follows its own personas, not the spent selection", () => {
    expect(
      sandboxFilePolicy({ conversationPersonaIds: ["p1"], selectedPersonaIds: [], personas })
        .accepts
    ).toBe(true);
  });
});

describe("validateAttachableFiles", () => {
  const sandbox = { accepts: true, maxBytes: 32 * MB };
  it("refuses an unlisted type without a sandbox persona", () => {
    expect(
      validateAttachableFiles([file("a.dxf", "application/dxf", 10)], 0, NO_SANDBOX_FILES)
    ).toMatch(/not a supported file type/);
  });
  it("accepts any type up to the server's cap with one", () => {
    expect(
      validateAttachableFiles([file("a.dxf", "application/dxf", 31 * MB)], 0, sandbox)
    ).toBeNull();
    expect(validateAttachableFiles([file("a.dxf", "application/dxf", 33 * MB)], 0, sandbox)).toBe(
      '"a.dxf" is too large (max 32 MB).'
    );
  });
  it("keeps the model-readable limits for the listed types, even with a sandbox", () => {
    expect(validateAttachableFiles([file("a.png", "image/png", 11 * MB)], 0, sandbox)).toMatch(
      /max 10 MB/
    );
    expect(
      validateAttachableFiles([file("a.pdf", "application/pdf", 24 * MB)], 0, sandbox)
    ).toBeNull();
  });
  it("treats a typeless file as octet-stream", () => {
    expect(validateAttachableFiles([file("blob", "", 1)], 0, NO_SANDBOX_FILES)).not.toBeNull();
    expect(validateAttachableFiles([file("blob", "", 1)], 0, sandbox)).toBeNull();
  });
  it("caps the count", () => {
    expect(validateAttachableFiles([file("a.png", "image/png", 1)], 5, NO_SANDBOX_FILES)).toMatch(
      /at most 5/
    );
  });
});

describe("uploadFailure", () => {
  it("413 names the cap", () => {
    expect(uploadFailure(new ApiError(413, "x"), 32 * MB)).toEqual({
      message: "Too large (max 32 MB)",
      retryable: false,
    });
  });
  it("409 asks the user to send a message or try again later", () => {
    expect(uploadFailure(new ApiError(409, "x"), null).message).toBe(
      "Too many files waiting to be sent; send a message or try again later"
    );
  });
  it("a network error can be retried", () => {
    expect(uploadFailure(new TypeError("Failed to fetch"), null)).toEqual({
      message: "Network error",
      retryable: true,
    });
  });
  it("400 shows the server's reason", () => {
    expect(uploadFailure(new ApiError(400, "No environment"), null)).toEqual({
      message: "No environment",
      retryable: false,
    });
  });
});

describe("formatBytes", () => {
  it("is short", () => {
    expect(formatBytes(500)).toBe("500 B");
    expect(formatBytes(12 * 1024)).toBe("12 KB");
    expect(formatBytes(1.5 * MB)).toBe("1.5 MB");
    expect(formatBytes(32 * MB)).toBe("32 MB");
  });
});

describe("downloads and previews", () => {
  const got = (contentType: string, inline = true) => ({
    downloadAttachment: vi.fn().mockResolvedValue({
      blob: new Blob(["b"], { type: contentType }),
      contentType,
      filename: "from-header.svg",
      inline,
    }),
  });
  it("saves under the name from Content-Disposition", async () => {
    const save = vi.fn().mockResolvedValue(undefined);
    const client = got("application/octet-stream");
    await downloadAttachmentFile(client, "c1", { id: "a1", filename: "stored.svg" }, save);
    expect(client.downloadAttachment).toHaveBeenCalledWith("c1", "a1");
    expect(save).toHaveBeenCalledWith(expect.any(Blob), "from-header.svg");
  });
  it("falls back to the stored name", async () => {
    const save = vi.fn().mockResolvedValue(undefined);
    const client = got("application/octet-stream");
    client.downloadAttachment.mockResolvedValue({
      blob: new Blob(),
      contentType: "application/octet-stream",
      filename: null,
      inline: false,
    });
    await downloadAttachmentFile(client, "c1", { id: "a1", filename: "stored.svg" }, save);
    expect(save).toHaveBeenCalledWith(expect.any(Blob), "stored.svg");
  });
  it("previews a raster type the server sent, and nothing else", async () => {
    expect(await fetchRasterPreview(got("image/png"), "c", "a")).toBeInstanceOf(Blob);
    expect(await fetchRasterPreview(got("image/svg+xml"), "c", "a")).toBeNull();
    expect(await fetchRasterPreview(got("text/html"), "c", "a")).toBeNull();
    expect(await fetchRasterPreview(got("application/octet-stream"), "c", "a")).toBeNull();
  });
  it("does not preview a raster type the server did not serve inline", async () => {
    expect(await fetchRasterPreview(got("image/png", false), "c", "a")).toBeNull();
  });
  it("the browser save forces octet-stream so nothing is rendered", async () => {
    const made: Blob[] = [];
    vi.stubGlobal("URL", {
      createObjectURL: (b: Blob) => {
        made.push(b);
        return "blob:x";
      },
      revokeObjectURL: vi.fn(),
    });
    const click = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
    await saveBlobInBrowser(new Blob(["<svg/>"], { type: "image/svg+xml" }), "plan.svg");
    expect(made[0].type).toBe("application/octet-stream");
    expect(click).toHaveBeenCalled();
    vi.unstubAllGlobals();
    click.mockRestore();
  });
});
