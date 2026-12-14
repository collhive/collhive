import {
  type FileActions,
  formatBytes,
  isRasterPreviewType,
  type TurnFile,
} from "@collhive/chat-core";
import { useEffect, useState } from "react";
import { useRasterObjectUrl } from "../hooks/useRasterObjectUrl";
import { fileIcon } from "./fileIcon";

interface Props {
  file: TurnFile;
  actions?: FileActions;
}

/**
 * A file attached to a message: icon, name, size and a Download action; a
 * raster image also shows a thumbnail. The chip is one button named
 * "Download plan.svg, 12 KB". Only raster types are ever previewed.
 */
export default function FileDownloadChip({ file, actions }: Props) {
  const [thumb, setThumb] = useState<Blob | null>(null);
  const [status, setStatus] = useState<"idle" | "busy" | "failed">("idle");
  const thumbUrl = useRasterObjectUrl(thumb, file.media_type);
  const fileId = file.id;
  const claimsRaster = isRasterPreviewType(file.media_type);

  useEffect(() => {
    if (!actions || !claimsRaster) return;
    let live = true;
    actions
      .preview({ id: fileId, byte_size: file.byte_size })
      .then((blob) => {
        if (live) setThumb(blob);
      })
      .catch(() => {
        // No thumbnail; the download still works.
      });
    return () => {
      live = false;
    };
  }, [actions, fileId, claimsRaster, file.byte_size]);

  async function download() {
    if (!actions || status === "busy") return;
    setStatus("busy");
    try {
      await actions.download(file);
      setStatus("idle");
    } catch {
      setStatus("failed");
    }
  }

  const size = formatBytes(file.byte_size);
  return (
    <div style={{ display: "flex", flexDirection: "column", gap: 4, maxWidth: 260 }}>
      {thumbUrl && (
        <img
          src={thumbUrl}
          alt={file.filename}
          style={{
            maxWidth: 260,
            maxHeight: 200,
            border: "1px solid var(--color-border-dark)",
            objectFit: "contain",
          }}
        />
      )}
      <button
        type="button"
        onClick={() => void download()}
        disabled={!actions || status === "busy"}
        aria-label={`Download ${file.filename}, ${size}`}
        style={{
          display: "inline-flex",
          alignItems: "center",
          gap: 6,
          padding: "5px 9px",
          border: "1px solid var(--color-border-dark)",
          background: "color-mix(in srgb, var(--color-text-primary) 6%, transparent)",
          color: "var(--color-text-secondary)",
          fontSize: 12,
          cursor: actions ? "pointer" : "default",
          textAlign: "left",
        }}
      >
        <span aria-hidden="true" style={{ flexShrink: 0 }}>
          {fileIcon(file.media_type)}
        </span>
        <span
          title={file.filename}
          style={{ overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}
        >
          {file.filename}
        </span>
        <span aria-hidden="true" style={{ flexShrink: 0 }}>
          {size} · {status === "busy" ? "Downloading…" : "Download"}
        </span>
      </button>
      <span aria-live="polite" style={{ fontSize: 11, color: "var(--color-error)" }}>
        {status === "failed" ? `Download failed: ${file.filename}` : ""}
      </span>
    </div>
  );
}
