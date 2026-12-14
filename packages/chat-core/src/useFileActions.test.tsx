/**
 * The shared download/preview actions. Previews are
 * fetched once per file and never for a big one; a platform that streams to
 * disk (`downloadFile`) gets the URL and auth instead of a Blob.
 */
import { ApiError } from "@collhive/api-client";
import { renderHook } from "@testing-library/react";
import type { ReactNode } from "react";
import { describe, expect, it, vi } from "vitest";
import type { PlatformAdapter } from "./adapter";
import { PlatformAdapterProvider } from "./adapter";
import { PREVIEW_MAX_BYTES } from "./attachmentFiles";
import { useFileActions } from "./useFileActions";

function adapter(over: Partial<PlatformAdapter> = {}): PlatformAdapter {
  return {
    getAuthToken: () => Promise.resolve("t"),
    onAuthChange: () => () => {},
    openOAuthPopup: () => Promise.resolve({ closed: true as const, success: true }),
    getDeclinedConsents: () => Promise.resolve({}),
    setDeclinedConsent: () => Promise.resolve(),
    clearDeclinedConsent: () => Promise.resolve(),
    getWorkspaceUrl: () => "http://x",
    ...over,
  };
}

function client() {
  return {
    downloadAttachment: vi.fn().mockResolvedValue({
      blob: new Blob(["p"]),
      contentType: "image/png",
      filename: "n.png",
      inline: true,
    }),
    notifyUnauthorized: vi.fn(),
    attachmentDownloadRequest: vi.fn().mockResolvedValue({
      url: "http://x/api/conversations/c1/attachments/a1",
      headers: { Authorization: "Bearer t" },
    }),
  };
}

function setup(a: PlatformAdapter, c = client()) {
  const { result } = renderHook(
    // biome-ignore lint/suspicious/noExplicitAny: a structural fake of the api-client
    () => useFileActions(c as any, "c1"),
    {
      wrapper: ({ children }: { children: ReactNode }) => (
        <PlatformAdapterProvider adapter={a}>{children}</PlatformAdapterProvider>
      ),
    }
  );
  return { actions: result.current as NonNullable<typeof result.current>, c };
}

describe("useFileActions.preview", () => {
  it("fetches a file's preview once however often it is asked for", async () => {
    const { actions, c } = setup(adapter());
    await actions.preview({ id: "a1", byte_size: 10 });
    await actions.preview({ id: "a1", byte_size: 10 });
    await actions.preview({ id: "a2", byte_size: 10 });
    expect(c.downloadAttachment).toHaveBeenCalledTimes(2);
  });

  it("does not fetch a preview for a file over the size cap", async () => {
    const { actions, c } = setup(adapter());
    expect(await actions.preview({ id: "big", byte_size: PREVIEW_MAX_BYTES + 1 })).toBeNull();
    expect(c.downloadAttachment).not.toHaveBeenCalled();
    expect(await actions.preview({ id: "edge", byte_size: PREVIEW_MAX_BYTES })).toBeInstanceOf(
      Blob
    );
  });

  it("forgets a failed fetch so it can be tried again", async () => {
    const c = client();
    c.downloadAttachment.mockRejectedValueOnce(new Error("x"));
    const { actions } = setup(adapter(), c);
    await expect(actions.preview({ id: "a1", byte_size: 1 })).rejects.toThrow();
    await expect(actions.preview({ id: "a1", byte_size: 1 })).resolves.toBeInstanceOf(Blob);
  });
});

describe("useFileActions.download", () => {
  it("saves a Blob through the adapter's saveFile", async () => {
    const saveFile = vi.fn().mockResolvedValue(undefined);
    const { actions } = setup(adapter({ saveFile }));
    await actions.download({ id: "a1", filename: "stored.png" });
    expect(saveFile).toHaveBeenCalledWith(expect.any(Blob), "n.png");
  });

  it("hands a streaming platform the URL and auth, and never reads the body", async () => {
    const downloadFile = vi.fn().mockResolvedValue(undefined);
    const { actions, c } = setup(adapter({ downloadFile }));
    await actions.download({ id: "a1", filename: "plan.svg" });
    expect(downloadFile).toHaveBeenCalledWith({
      url: "http://x/api/conversations/c1/attachments/a1",
      headers: { Authorization: "Bearer t" },
      filename: "plan.svg",
    });
    expect(c.downloadAttachment).not.toHaveBeenCalled();
  });

  it("reports a 401 from the platform download through onUnauthorized, and still fails", async () => {
    const downloadFile = vi.fn().mockRejectedValue(new ApiError(401, "Download failed"));
    const { actions, c } = setup(adapter({ downloadFile }));
    await expect(actions.download({ id: "a1", filename: "x.svg" })).rejects.toMatchObject({
      status: 401,
    });
    expect(c.notifyUnauthorized).toHaveBeenCalledTimes(1);
  });

  it("does not report other failures as unauthorized", async () => {
    const downloadFile = vi.fn().mockRejectedValue(new ApiError(404, "Download failed"));
    const { actions, c } = setup(adapter({ downloadFile }));
    await expect(actions.download({ id: "a1", filename: "x.svg" })).rejects.toBeDefined();
    expect(c.notifyUnauthorized).not.toHaveBeenCalled();
  });
});
