"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import {
  ADMIN_AGENT_FILE_MAX_BYTES,
  ADMIN_AGENT_FILE_MAX_PER_PROMPT,
  fileTooLargeText,
  uploadErrorText,
} from "@/lib/adminAgentFiles";
import { useClient } from "@/lib/client";
import type { AdminFileChip } from "./adminTurn";

export interface ComposerFile {
  /** Local key (the file has no server id until it is uploaded). */
  key: string;
  name: string;
  size: number;
  /** The browser's type for the file ("" when it has none). */
  mediaType: string;
  status: "uploading" | "ready" | "error";
  error?: string;
  /** The stored file, once uploaded. */
  chip?: AdminFileChip;
}

/**
 * The files attached to the Admin Assistant's next prompt: each is uploaded as it
 * is attached (`POST /api/admin/agent/files`), shown as a chip, and handed to the send by `take`.
 * A chip taken back is discarded server-side (an upload still in flight is aborted).
 */
export function useAdminAgentFiles() {
  const client = useClient();
  const clientRef = useRef(client);
  clientRef.current = client;
  const [files, setFiles] = useState<ComposerFile[]>([]);
  const [notice, setNotice] = useState<string | null>(null);
  const filesRef = useRef<ComposerFile[]>([]);
  filesRef.current = files;
  const aborts = useRef(new Map<string, AbortController>());

  useEffect(
    () => () => {
      for (const controller of aborts.current.values()) controller.abort();
    },
    []
  );

  const patch = useCallback((key: string, change: Partial<ComposerFile>) => {
    setFiles((prev) => prev.map((f) => (f.key === key ? { ...f, ...change } : f)));
  }, []);

  const add = useCallback(
    (list: File[]) => {
      setNotice(null);
      const room = ADMIN_AGENT_FILE_MAX_PER_PROMPT - filesRef.current.length;
      const accepted = list.slice(0, Math.max(room, 0));
      if (accepted.length < list.length) {
        setNotice(`A message carries at most ${ADMIN_AGENT_FILE_MAX_PER_PROMPT} files.`);
      }
      const fresh: ComposerFile[] = accepted.map((file) => ({
        key: crypto.randomUUID(),
        name: file.name,
        size: file.size,
        mediaType: file.type,
        status: file.size > ADMIN_AGENT_FILE_MAX_BYTES ? "error" : "uploading",
        error: file.size > ADMIN_AGENT_FILE_MAX_BYTES ? fileTooLargeText(file.name) : undefined,
      }));
      setFiles((prev) => [...prev, ...fresh]);
      accepted.forEach((file, index) => {
        const entry = fresh[index];
        if (entry.status !== "uploading") return;
        const controller = new AbortController();
        aborts.current.set(entry.key, controller);
        clientRef.current.admin
          .uploadAdminAgentFile(file, controller.signal)
          .then((stored) => {
            patch(entry.key, {
              status: "ready",
              chip: {
                id: stored.id,
                token: stored.token,
                name: stored.name,
                size: stored.size,
                contentType: stored.content_type,
              },
            });
          })
          .catch((e: unknown) => {
            if (controller.signal.aborted) return;
            patch(entry.key, { status: "error", error: uploadErrorText(e, "The upload failed.") });
          })
          .finally(() => aborts.current.delete(entry.key));
      });
    },
    [patch]
  );

  const remove = useCallback((key: string) => {
    const entry = filesRef.current.find((f) => f.key === key);
    aborts.current.get(key)?.abort();
    aborts.current.delete(key);
    setFiles((prev) => prev.filter((f) => f.key !== key));
    if (entry?.chip) {
      // Best effort: a file left behind is dropped by the server's retention anyway.
      clientRef.current.admin.discardAdminAgentFile(entry.chip.id).catch(() => {});
    }
  }, []);

  /** The ready files, for the send; the composer is emptied (the server keeps them with the prompt). */
  const take = useCallback((): AdminFileChip[] => {
    const ready = filesRef.current.flatMap((f) => (f.chip ? [f.chip] : []));
    filesRef.current = [];
    setFiles([]);
    setNotice(null);
    return ready;
  }, []);

  /** The ready files, without emptying the composer (a send that may be declined). */
  const peek = useCallback(
    (): AdminFileChip[] => filesRef.current.flatMap((f) => (f.chip ? [f.chip] : [])),
    []
  );

  return {
    files,
    peek,
    notice,
    add,
    remove,
    take,
    /** A file is still uploading: a send waits for it. */
    busy: files.some((f) => f.status === "uploading"),
  };
}
