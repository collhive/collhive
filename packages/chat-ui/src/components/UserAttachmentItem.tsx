import { isImageMimeType, type UserAttachment } from "@collhive/chat-core";
import { useRasterObjectUrl } from "../hooks/useRasterObjectUrl";
import FileChip from "./FileChip";

interface Props {
  attachment: UserAttachment;
}

/**
 * One file the user sent that a model reads: a raster image inline (from the
 * stored base64, or the file just sent, through an object URL revoked on
 * unmount), a document as a chip.
 */
export default function UserAttachmentItem({ attachment }: Props) {
  const objectUrl = useRasterObjectUrl(attachment.blob, attachment.media_type);
  const src = attachment.data
    ? `data:${attachment.media_type};base64,${attachment.data}`
    : objectUrl;
  if (isImageMimeType(attachment.media_type)) {
    return src ? (
      <img
        src={src}
        alt={attachment.filename ?? "Attached image"}
        style={{
          maxWidth: 360,
          maxHeight: 360,
          border: "1px solid var(--color-border-dark)",
          objectFit: "contain",
        }}
      />
    ) : null;
  }
  return (
    <FileChip
      filename={attachment.filename ?? attachment.media_type}
      mediaType={attachment.media_type}
    />
  );
}
