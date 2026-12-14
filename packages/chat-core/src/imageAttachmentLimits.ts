/**
 * Client-side mirrors of the server-enforced attachment limits.
 *
 * The server is always authoritative. These constants exist only for
 * UX-level early rejection (avoiding a round-trip for obviously invalid files).
 * If the server's limits change, update these to match.
 *
 * Server limits (backend/api/chat.py):
 *   Image MIME ∈ {image/png, image/jpeg, image/webp, image/gif}  ≤10 MB
 *   Doc MIME   ∈ ALLOWED_DOCUMENT_MEDIA_TYPES                   ≤25 MB
 *   ≤5 attachments per message (combined)
 */

/** Allowed MIME types for image attachments. */
export const ATTACHMENT_IMAGE_MIME_TYPES = new Set([
  "image/png",
  "image/jpeg",
  "image/webp",
  "image/gif",
]);

/** Allowed MIME types for document attachments (mirrors pydantic_ai DocumentMediaType). */
export const ATTACHMENT_DOCUMENT_MIME_TYPES = new Set([
  "application/pdf",
  "text/plain",
  "text/csv",
  "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
  "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
  "text/html",
  "text/markdown",
  "application/msword",
  "application/vnd.ms-excel",
]);

/** All allowed attachment MIME types (images + documents). */
export const ATTACHMENT_ALLOWED_MIME_TYPES = new Set([
  ...ATTACHMENT_IMAGE_MIME_TYPES,
  ...ATTACHMENT_DOCUMENT_MIME_TYPES,
]);

/** Maximum size per image in bytes (10 MB). Server-authoritative. */
export const ATTACHMENT_MAX_BYTES = 10 * 1024 * 1024;

/** Maximum size per document in bytes (25 MB). Server-authoritative. */
export const ATTACHMENT_MAX_DOCUMENT_BYTES = 25 * 1024 * 1024;

/** Maximum number of attachments per message (images + documents combined). Server-authoritative. */
export const ATTACHMENT_MAX_COUNT = 5;

/** Return true if the given MIME type is an image. */
export function isImageMimeType(mimeType: string): boolean {
  return ATTACHMENT_IMAGE_MIME_TYPES.has(mimeType);
}

/** Return true if the given MIME type is a document. */
export function isDocumentMimeType(mimeType: string): boolean {
  return ATTACHMENT_DOCUMENT_MIME_TYPES.has(mimeType);
}
