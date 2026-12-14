/**
 * Files in and out of the chat: the client-side rules
 * that mirror the server's upload/download behaviour, shared by the web,
 * desktop and mobile shells.
 *
 * The server is authoritative (it answers 413/409/429/400); everything here
 * is early refusal and presentation, and takes its numbers from the server's
 * own flags (`accepts_sandbox_files`, `sandbox_file_max_bytes`) rather than
 * duplicating them.
 */
import { ApiError } from "@collhive/api-client";
import {
  ATTACHMENT_ALLOWED_MIME_TYPES,
  ATTACHMENT_DOCUMENT_MIME_TYPES,
  ATTACHMENT_MAX_BYTES,
  ATTACHMENT_MAX_COUNT,
  ATTACHMENT_MAX_DOCUMENT_BYTES,
} from "./imageAttachmentLimits";

/**
 * The only types a client ever previews (a thumbnail through an object URL).
 * SVG, HTML and every other type are download-only: nothing the sandbox
 * wrote is rendered by the client.
 */
export const RASTER_PREVIEW_MIME_TYPES: ReadonlySet<string> = new Set([
  "image/png",
  "image/jpeg",
  "image/webp",
  "image/gif",
]);

export function isRasterPreviewType(mediaType: string | null | undefined): boolean {
  return !!mediaType && RASTER_PREVIEW_MIME_TYPES.has(mediaType.split(";")[0].trim().toLowerCase());
}

/** A model reads this type directly (the earlier allowlist). */
export function isModelReadableType(mediaType: string): boolean {
  return ATTACHMENT_ALLOWED_MIME_TYPES.has(mediaType);
}

/** What a composer may accept right now, from the server's flags. */
export type SandboxFilePolicy = {
  /** Any file type is accepted (a persona with an environment or a service is in play). */
  accepts: boolean;
  /** Size cap for a type no model reads, when `accepts`. */
  maxBytes: number;
};

export const NO_SANDBOX_FILES: SandboxFilePolicy = { accepts: false, maxBytes: 0 };

type FlagPersona = {
  id: string;
  attaches_environment?: boolean;
  /** An environment OR a service: what the first-turn rule reads. */
  attaches_file_tools?: boolean;
  sandbox_file_max_bytes?: number;
};

/**
 * The composer's policy: an open conversation's own flags when its detail is
 * loaded; otherwise the personas in play (the just-created conversation's
 * chips, or the first-turn selection) looked up in the employee persona list.
 */
export function sandboxFilePolicy(input: {
  detail?: { accepts_sandbox_files?: boolean; sandbox_file_max_bytes?: number } | null;
  /** The open conversation's persona ids when no detail is loaded yet. */
  conversationPersonaIds?: string[] | null;
  selectedPersonaIds: string[];
  personas: FlagPersona[];
}): SandboxFilePolicy {
  if (input.detail) {
    return {
      accepts: input.detail.accepts_sandbox_files === true,
      maxBytes: input.detail.sandbox_file_max_bytes ?? 0,
    };
  }
  const ids = input.conversationPersonaIds ?? input.selectedPersonaIds;
  const hits = input.personas.filter((p) => ids.includes(p.id) && p.attaches_file_tools === true);
  if (hits.length === 0) return NO_SANDBOX_FILES;
  return {
    accepts: true,
    maxBytes: Math.max(...hits.map((p) => p.sandbox_file_max_bytes ?? 0)),
  };
}

export function formatBytes(n: number): string {
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${Math.round(n / 1024)} KB`;
  const mb = n / (1024 * 1024);
  return `${mb >= 10 ? Math.round(mb) : mb.toFixed(1).replace(/\.0$/, "")} MB`;
}

/** The size cap that applies to one file, or null when its type is refused. */
export function maxBytesFor(mediaType: string, policy: SandboxFilePolicy): number | null {
  if (ATTACHMENT_DOCUMENT_MIME_TYPES.has(mediaType)) return ATTACHMENT_MAX_DOCUMENT_BYTES;
  if (ATTACHMENT_ALLOWED_MIME_TYPES.has(mediaType)) return ATTACHMENT_MAX_BYTES;
  return policy.accepts && policy.maxBytes > 0 ? policy.maxBytes : null;
}

export type AttachableFile = { blob: Blob; name: string; type: string; size: number };

export function unsupportedTypeMessage(name: string): string {
  return `"${name}" is not a supported file type. Supported: images (PNG, JPEG, WebP, GIF) and documents (PDF, TXT, CSV, DOCX, XLSX, HTML, Markdown, DOC, XLS).`;
}

/** The first reason a batch cannot be attached, or null. */
export function validateAttachableFiles(
  files: AttachableFile[],
  currentCount: number,
  policy: SandboxFilePolicy
): string | null {
  for (const f of files) {
    const cap = maxBytesFor(f.type || "application/octet-stream", policy);
    if (cap === null) return unsupportedTypeMessage(f.name);
    if (f.size > cap) return `"${f.name}" is too large (max ${formatBytes(cap)}).`;
  }
  if (currentCount + files.length > ATTACHMENT_MAX_COUNT) {
    return `You can attach at most ${ATTACHMENT_MAX_COUNT} files per message.`;
  }
  return null;
}

/** The chip error for a sandbox-only file once no environment persona is in play. */
export const NOT_ACCEPTED_WITHOUT_ENVIRONMENT =
  "Not accepted without an environment persona; remove it";

/** A 429 (too many uploads in flight) is retried this many times, then shown. */
export const UPLOAD_429_RETRY_DELAYS_MS: readonly number[] = [500, 1500, 3000];

export type UploadFailure = { message: string; retryable: boolean };

/** One chip error for an upload that failed (non-429, or 429 after retries). */
export function uploadFailure(err: unknown, maxBytes: number | null): UploadFailure {
  if (err instanceof ApiError) {
    if (err.status === 413) {
      return {
        message: maxBytes ? `Too large (max ${formatBytes(maxBytes)})` : "Too large",
        retryable: false,
      };
    }
    if (err.status === 409) {
      return {
        message: "Too many files waiting to be sent; send a message or try again later",
        retryable: true,
      };
    }
    if (err.status === 429) {
      return { message: "The server is busy; try again", retryable: true };
    }
    const detail = typeof err.detail === "string" && err.detail ? err.detail : "Upload refused";
    return { message: detail, retryable: false };
  }
  return { message: "Network error", retryable: true };
}

/** Ask to save bytes under a name (the platform's save path). */
export type SaveFile = (blob: Blob, filename: string) => Promise<void>;

/**
 * The browser's save path, for web and the Electron renderer: a blob forced
 * to `application/octet-stream` behind an `<a download>`, so the browser
 * never renders what the sandbox wrote.
 */
export const saveBlobInBrowser: SaveFile = async (blob, filename) => {
  const bytes = new Blob([blob], { type: "application/octet-stream" });
  const url = URL.createObjectURL(bytes);
  try {
    const a = document.createElement("a");
    a.href = url;
    a.download = filename;
    a.rel = "noopener";
    a.style.display = "none";
    document.body.appendChild(a);
    a.click();
    a.remove();
  } finally {
    // Give the download a tick to start before the URL goes away.
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  }
};

/** A file over this size is never previewed: it is just a download chip. */
export const PREVIEW_MAX_BYTES = 5 * 1024 * 1024;

type DownloadClient = {
  downloadAttachment: (
    conversationId: string,
    attachmentId: string
  ) => Promise<{ blob: Blob; contentType: string; filename: string | null; inline: boolean }>;
};

/** Fetch one attachment and save it, named from `Content-Disposition`. */
export async function downloadAttachmentFile(
  client: DownloadClient,
  conversationId: string,
  file: { id: string; filename: string },
  save: SaveFile
): Promise<void> {
  const got = await client.downloadAttachment(conversationId, file.id);
  await save(got.blob, got.filename ?? file.filename);
}

/**
 * The bytes of a raster preview, or null. Only a type in the client-side
 * raster allowlist, as the SERVER sent it, qualifies; the stored/claimed type
 * of the file is never trusted for this.
 */
export async function fetchRasterPreview(
  client: DownloadClient,
  conversationId: string,
  attachmentId: string
): Promise<Blob | null> {
  const got = await client.downloadAttachment(conversationId, attachmentId);
  // Raster by the server's own type AND served inline (the server inlines a
  // raster only when its bytes sniff as one).
  if (!got.inline || !isRasterPreviewType(got.contentType)) return null;
  return got.blob;
}
