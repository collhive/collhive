/**
 * The message to show inline for a failed write: the server's own `detail`
 * sentence when it sent one (the api-client throws `ApiError {status,
 * detail}`; `message` would read "API error 409: …"), else the error's
 * message, else `fallback`. Shared by the Chains tab and the model
 * settings.
 */
export function apiErrorText(e: unknown, fallback: string): string {
  if (e && typeof e === "object" && "detail" in e) {
    const detail = (e as { detail?: unknown }).detail;
    if (typeof detail === "string" && detail) return detail;
  }
  return e instanceof Error && e.message ? e.message : fallback;
}
