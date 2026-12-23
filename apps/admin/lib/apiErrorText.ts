/**
 * The message to show inline for a failed write: the server's own `detail`
 * sentence when it sent one, or the `message` of a structured `detail`
 * (the api-client throws `ApiError {status, detail}`; `message` would read
 * "API error 409: …"), else the error's message, else `fallback`. Shared by the Chains tab and the model
 * settings.
 */
export function apiErrorText(e: unknown, fallback: string): string {
  if (e && typeof e === "object" && "detail" in e) {
    const detail = (e as { detail?: unknown }).detail;
    if (typeof detail === "string" && detail) return detail;
    // A structured refusal ({code, field, message}) reads as its message.
    if (detail && typeof detail === "object" && "message" in detail) {
      const message = (detail as { message?: unknown }).message;
      if (typeof message === "string" && message) return message;
    }
  }
  return e instanceof Error && e.message ? e.message : fallback;
}
