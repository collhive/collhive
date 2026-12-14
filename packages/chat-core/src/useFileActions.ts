import { ApiError, type createClient } from "@collhive/api-client";
import { useMemo } from "react";
import { useAdapter } from "./adapter";
import {
  downloadAttachmentFile,
  fetchRasterPreview,
  PREVIEW_MAX_BYTES,
  saveBlobInBrowser,
} from "./attachmentFiles";

/** What a file chip needs to fetch bytes for one conversation. */
export type FileActions = {
  /** Save the file under its server-given name (the platform's save path). */
  download: (file: { id: string; filename: string }) => Promise<void>;
  /**
   * The bytes of a raster thumbnail, or null when the server's type is not one
   * or the file is over `PREVIEW_MAX_BYTES` (then it is a plain chip). Each
   * file is fetched once per conversation.
   */
  preview: (file: { id: string; byte_size?: number }) => Promise<Blob | null>;
};

/**
 * Download and preview for the open conversation's files. The api-client's
 * auth (the web cookie, or the Electron/mobile Bearer token) rides every
 * fetch, so the same call works on every shell; only the save differs
 * (`adapter.downloadFile` streams to disk, else `adapter.saveFile`, else the
 * browser's own download). Previews are memoised per attachment id.
 */
export function useFileActions(
  client: ReturnType<typeof createClient> | null,
  conversationId: string | null | undefined
): FileActions | undefined {
  const adapter = useAdapter();
  return useMemo(() => {
    if (!client || !conversationId) return undefined;
    const save = adapter.saveFile ? adapter.saveFile.bind(adapter) : saveBlobInBrowser;
    const previews = new Map<string, Promise<Blob | null>>();
    return {
      download: async (file) => {
        if (adapter.downloadFile) {
          const request = await client.attachmentDownloadRequest(conversationId, file.id);
          try {
            await adapter.downloadFile({ ...request, filename: file.filename });
          } catch (err) {
            if (err instanceof ApiError && err.status === 401) client.notifyUnauthorized();
            throw err;
          }
          return;
        }
        await downloadAttachmentFile(client, conversationId, file, save);
      },
      preview: (file) => {
        if (file.byte_size !== undefined && file.byte_size > PREVIEW_MAX_BYTES) {
          return Promise.resolve(null);
        }
        let hit = previews.get(file.id);
        if (!hit) {
          hit = fetchRasterPreview(client, conversationId, file.id);
          previews.set(file.id, hit);
          // A failed fetch is not remembered.
          hit.catch(() => previews.delete(file.id));
        }
        return hit;
      },
    };
  }, [client, conversationId, adapter]);
}
