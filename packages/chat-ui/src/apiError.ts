import { ApiError } from "@collhive/api-client";

/**
 * Renders an error caught from an `@collhive/api-client` call as one
 * user-facing string — the single shared implementation (re-duplicated once already and flagged again
 * — "third patch to the same symptom" per docs/claude-roles/CLAUDE-REVIEWER.md: this time
 * the fix is deleting the duplicate, not writing a third copy).
 *
 * `ApiError.message` (built in its constructor as `` `API error ${status}:
 * ${detail}` ``) is NOT safe to render directly: `ApiError.detail` is
 * typed `string`, but `http.ts` never validates the wire shape, so at
 * runtime it can be whatever the backend actually sent. FastAPI's own
 * request-validation 422s (as opposed to a service-raised
 * `ValidationError`/`NotFoundError`, both of which carry a plain string)
 * carry `detail` as an ARRAY of Pydantic error objects — interpolating
 * that into a template literal renders the user-visible
 * `"API error 422: [object Object]"` this function exists to prevent.
 *
 * Also drops the `"API error <status>: "` prefix — leaking an HTTP status
 * code into user-facing copy was never the intent; callers that want it
 * for their own logging should read `err.status` directly.
 *
 * A THIRD wire shape: a service's structured
 * `ConflictError.detail` — e.g. the ambiguous-webhook-rotate 409
 * (`{code: "webhook_step_id_required", message, step_ids: [...]}`) — is a
 * plain OBJECT (neither a string nor an array) carrying a human-readable
 * `message` field. Read that field directly rather than falling through to
 * the caller's generic fallback, so a legacy credential row (whose
 * `step_id` is `null` and so can't be resolved to a `stepId` client-side at
 * all) still surfaces WHY the rotate was refused instead of a generic
 * "failed to rotate" message.
 */
export function apiErrorMessage(err: unknown, fallback: string): string {
  if (err instanceof ApiError) {
    if (typeof err.detail === "string" && err.detail) {
      return err.detail;
    }
    if (Array.isArray(err.detail) && err.detail.length > 0) {
      const messages = (err.detail as unknown[])
        .map((item) =>
          typeof item === "object" && item !== null && "msg" in item
            ? String((item as { msg: unknown }).msg)
            : null
        )
        .filter((m): m is string => m !== null && m.length > 0);
      if (messages.length > 0) return messages.join("; ");
    }
    if (
      typeof err.detail === "object" &&
      err.detail !== null &&
      !Array.isArray(err.detail) &&
      "message" in err.detail &&
      typeof (err.detail as { message: unknown }).message === "string" &&
      (err.detail as { message: string }).message
    ) {
      return (err.detail as { message: string }).message;
    }
  }
  return fallback;
}
