import { ApiError } from "@collhive/api-client";

/** The server's own message for a failed call (a 409 name clash, the last-admin guard), else *fallback*. */
export function apiErrorText(e: unknown, fallback: string): string {
  if (e instanceof ApiError) return e.detail || fallback;
  return e instanceof Error ? e.message || fallback : fallback;
}
