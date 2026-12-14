import { isRasterPreviewType } from "@collhive/chat-core";
import { useEffect, useState } from "react";

/**
 * An object URL for a thumbnail, built ONLY for a raster image type
 * (png, jpeg, webp, gif) and revoked when the blob changes or the component
 * unmounts. Any other type (SVG and HTML included) gets null: the client
 * never renders what a sandbox wrote.
 */
export function useRasterObjectUrl(
  blob: Blob | null | undefined,
  mediaType: string | null | undefined
): string | null {
  const [url, setUrl] = useState<string | null>(null);
  useEffect(() => {
    if (!blob || !isRasterPreviewType(mediaType)) {
      setUrl(null);
      return;
    }
    const made = URL.createObjectURL(blob);
    setUrl(made);
    return () => {
      URL.revokeObjectURL(made);
    };
  }, [blob, mediaType]);
  return url;
}
