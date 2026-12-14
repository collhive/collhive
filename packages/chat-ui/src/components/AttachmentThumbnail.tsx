import { formatBytes, isImageMimeType, type PendingAttachment } from "@collhive/chat-core";
import { X } from "lucide-react";
import { useRasterObjectUrl } from "../hooks/useRasterObjectUrl";
import FileChip from "./FileChip";

interface Props {
  attachment: PendingAttachment;
  onRemove: (id: string) => void;
  onRetry: (id: string) => void;
}

/**
 * One file in the composer. It is uploaded as soon as it is attached, so the
 * chip shows its state: "Uploading…", ready, or the error with a Retry when
 * trying again can help.
 */
export default function AttachmentThumbnail({ attachment, onRemove, onRetry }: Props) {
  const isImage = isImageMimeType(attachment.media_type);
  // Raster only; the URL is revoked when the chip goes away.
  const previewUrl = useRasterObjectUrl(attachment.blob, attachment.media_type);
  const failed = attachment.state === "error";

  return (
    <div
      style={{
        position: "relative",
        flexShrink: 0,
        overflow: "hidden",
        border: `1px solid ${failed ? "var(--color-error)" : "var(--color-border-dark)"}`,
        background: "color-mix(in srgb, var(--color-text-primary) 4%, transparent)",
        ...(isImage && previewUrl ? { width: 56, height: 56 } : { padding: "4px 8px 4px 4px" }),
      }}
    >
      {isImage && previewUrl ? (
        <img
          src={previewUrl}
          alt={attachment.name}
          style={{
            width: "100%",
            height: "100%",
            objectFit: "cover",
            display: "block",
            opacity: attachment.state === "uploading" ? 0.5 : 1,
          }}
        />
      ) : (
        <FileChip filename={attachment.name} mediaType={attachment.media_type} />
      )}
      {attachment.state === "uploading" && (
        <div
          style={{ fontSize: 10, color: "var(--color-text-secondary)", padding: "0 4px 2px" }}
          data-testid="upload-state"
        >
          Uploading…
        </div>
      )}
      {attachment.state === "ready" && attachment.sandboxOnly && (
        <div
          style={{ fontSize: 10, color: "var(--color-text-secondary)", padding: "0 4px 2px" }}
          title="The model does not see this file directly; the environment's tools read it."
        >
          for the environment · {formatBytes(attachment.size)}
        </div>
      )}
      {failed && (
        <div
          style={{
            display: "flex",
            gap: 6,
            alignItems: "center",
            fontSize: 10,
            color: "var(--color-error)",
            padding: "0 4px 2px",
          }}
        >
          <span>{attachment.error}</span>
          {attachment.retryable && (
            <button
              type="button"
              onClick={() => onRetry(attachment.id)}
              aria-label={`Retry upload of ${attachment.name}`}
              style={{
                fontSize: 10,
                padding: "1px 6px",
                border: "1px solid var(--color-error)",
                background: "transparent",
                color: "var(--color-error)",
                cursor: "pointer",
              }}
            >
              Retry
            </button>
          )}
        </div>
      )}
      <button
        type="button"
        onClick={() => onRemove(attachment.id)}
        aria-label={`Remove ${attachment.name}`}
        style={{
          position: "absolute",
          top: 2,
          right: 2,
          width: 16,
          height: 16,
          // An opaque chip that reads on a photo in either theme.
          border: "1px solid var(--color-border-dark)",
          background: "var(--color-surface-elevated)",
          color: "var(--color-text-primary)",
          fontSize: 10,
          lineHeight: 1,
          cursor: "pointer",
          display: "flex",
          alignItems: "center",
          justifyContent: "center",
          padding: 0,
        }}
      >
        <X size={12} aria-hidden="true" />
      </button>
    </div>
  );
}
