"use client";

import type { ServiceTrySentFile } from "@collhive/types";
import { Download } from "lucide-react";
import { Btn } from "@/app/admin/_components/Btn";
import { formatBytes } from "@/lib/runningSandboxes";
import { base64ToBlob } from "@/lib/services";

export const FILES_SENT_NOTE =
  "Not stored: these files exist only on this screen. Download what you need.";

function download(file: ServiceTrySentFile) {
  const url = URL.createObjectURL(base64ToBlob(file.data_base64, file.content_type));
  const link = document.createElement("a");
  link.href = url;
  link.download = file.name;
  link.click();
  // After a moment, so the browser has started the download (as chat-core does).
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

/** The files the tool sent with its answer (`context.send_file`): name, size and a download built from the response itself. */
export function TryFilesSent({ files }: { files: ServiceTrySentFile[] }) {
  return (
    <div className="flex flex-col gap-2 text-xs">
      <ul aria-label="Files the tool sent" className="flex flex-col gap-1">
        {files.map((f, i) => (
          // The same name can be sent twice; the position tells them apart.
          // biome-ignore lint/suspicious/noArrayIndexKey: a fixed list shown once
          <li key={`${i}-${f.name}`} className="flex items-center gap-2">
            <span className="font-mono" style={{ color: "var(--color-text-primary)" }}>
              {f.name}
            </span>
            <span style={{ color: "var(--color-text-muted)" }}>{formatBytes(f.size)}</span>
            <Btn
              variant="secondary"
              icon={<Download size={13} />}
              aria-label={`Download ${f.name}`}
              onClick={() => download(f)}
            >
              Download
            </Btn>
          </li>
        ))}
      </ul>
      <p style={{ color: "var(--color-text-muted)" }}>{FILES_SENT_NOTE}</p>
    </div>
  );
}
