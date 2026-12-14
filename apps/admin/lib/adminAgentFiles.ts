import { formatBytes } from "@/lib/runningSandboxes";

/**
 * The Admin Assistant's attachment limits. The server is authoritative
 * (`backend/constants.py`: `ADMIN_CHAT_FILE_MAX_BYTES`, `ADMIN_CHAT_FILE_MAX_PER_PROMPT`); the
 * composer only refuses early what the upload route would refuse.
 */
export const ADMIN_AGENT_FILE_MAX_BYTES = 16 * 1024 * 1024;
export const ADMIN_AGENT_FILE_MAX_PER_PROMPT = 10;

export function fileTooLargeText(name: string): string {
  return `${name} is larger than ${formatBytes(ADMIN_AGENT_FILE_MAX_BYTES)}.`;
}

/** The sentence for a failed upload: the route's `{code, field, message}` refusal or string
 * `detail`, else the error's message, else the fallback. */
export function uploadErrorText(e: unknown, fallback: string): string {
  if (e && typeof e === "object" && "detail" in e) {
    const detail = (e as { detail?: unknown }).detail;
    if (typeof detail === "string" && detail) return detail;
    if (detail && typeof detail === "object") {
      const message = (detail as { message?: unknown }).message;
      if (typeof message === "string" && message) return message;
    }
  }
  return e instanceof Error && e.message ? e.message : fallback;
}
