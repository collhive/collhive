import type { PendingAttachment } from "@collhive/chat-core";
import AttachmentThumbnail from "./AttachmentThumbnail";

interface Props {
  attachments: PendingAttachment[];
  onRemove: (id: string) => void;
  onRetry: (id: string) => void;
}

const VISUALLY_HIDDEN = {
  position: "absolute",
  width: 1,
  height: 1,
  overflow: "hidden",
  clip: "rect(0 0 0 0)",
  whiteSpace: "nowrap",
} as const;

/** What a screen reader hears for one chip's state; nothing for a ready file. */
function announcement(a: PendingAttachment): string | null {
  if (a.state === "uploading") return `Uploading ${a.name}`;
  if (a.state === "error") return `Upload failed: ${a.name}, ${a.error ?? "error"}`;
  return null;
}

export default function AttachmentThumbnailRow({ attachments, onRemove, onRetry }: Props) {
  const spoken = attachments.map(announcement).filter((s): s is string => s !== null);

  // The live region is always in the DOM, even with no chips: a region added
  // together with its first text is not announced reliably.
  return (
    <div
      style={{
        display: "flex",
        flexWrap: "wrap",
        gap: 6,
        padding: attachments.length === 0 ? 0 : "6px 12px 0",
        flexShrink: 0,
      }}
    >
      {/* Upload progress, announced politely */}
      <div role="status" aria-live="polite" style={VISUALLY_HIDDEN}>
        {spoken.join(". ")}
      </div>
      {attachments.map((attachment) => (
        <AttachmentThumbnail
          key={attachment.id}
          attachment={attachment}
          onRemove={onRemove}
          onRetry={onRetry}
        />
      ))}
    </div>
  );
}
