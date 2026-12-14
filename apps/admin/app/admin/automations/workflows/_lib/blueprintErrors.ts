import { ApiError, AutomationGraphValidationError } from "@collhive/api-client";

/**
 * A blueprint write's refusal as display lines:
 * a graph-issue 422 (`persona_does_not_offer_skill` from a publish) gives
 * one line per issue — each names the step and
 * the skill — an `ApiError` its server detail, anything else its message.
 */
export function blueprintErrorLines(e: unknown, fallback: string): string[] {
  if (e instanceof AutomationGraphValidationError) {
    return e.issues.map((issue) => issue.message);
  }
  if (e instanceof ApiError && typeof e.detail === "string") {
    return [e.detail];
  }
  return [e instanceof Error ? e.message : fallback];
}
