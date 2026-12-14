import { ApiError } from "@collhive/api-client";
import { describe, expect, it } from "vitest";
import { apiErrorMessage } from "./apiError";

describe("apiErrorMessage", () => {
  it("returns a plain string detail as-is", () => {
    const err = new ApiError(404, "Automation not found.");
    expect(apiErrorMessage(err, "fallback")).toBe("Automation not found.");
  });

  it("joins every msg from an ARRAY-shaped 422 detail (FastAPI request validation)", () => {
    const err = new ApiError(422, "placeholder");
    // ApiError.detail is typed `string`, but http.ts never validates the
    // wire shape — a real 422 detail is an array at runtime (this is
    // exactly the bug: `err.message` renders "[object Object]" for this
    // shape since it was built via a template literal at construction).
    (err as { detail: unknown }).detail = [
      {
        type: "value_error",
        loc: ["body", "schedule", "cron"],
        msg: "Value error, cron '0 25 * * *' is not a valid 5-field expression.",
      },
    ];
    expect(apiErrorMessage(err, "fallback")).toBe(
      "Value error, cron '0 25 * * *' is not a valid 5-field expression."
    );
  });

  it("joins multiple array entries with '; '", () => {
    const err = new ApiError(422, "placeholder");
    (err as { detail: unknown }).detail = [{ msg: "first problem" }, { msg: "second problem" }];
    expect(apiErrorMessage(err, "fallback")).toBe("first problem; second problem");
  });

  it("falls back to the given message for an empty array detail", () => {
    const err = new ApiError(422, "placeholder");
    (err as { detail: unknown }).detail = [];
    expect(apiErrorMessage(err, "fallback")).toBe("fallback");
  });

  it("falls back for a non-ApiError", () => {
    expect(apiErrorMessage(new Error("boom"), "fallback")).toBe("fallback");
  });

  it("reads .message off an OBJECT-shaped detail (a service's structured ConflictError, e.g. the ambiguous webhook-rotate 409)", () => {
    const err = new ApiError(409, "placeholder");
    (err as { detail: unknown }).detail = {
      code: "webhook_step_id_required",
      message:
        "This automation instance has 2 webhook credentials — pass step_id to name which one to rotate.",
      step_ids: ["11111111-1111-1111-1111-111111111111", "22222222-2222-2222-2222-222222222222"],
    };
    expect(apiErrorMessage(err, "fallback")).toBe(
      "This automation instance has 2 webhook credentials — pass step_id to name which one to rotate."
    );
  });

  it("falls back for an OBJECT-shaped detail with no usable .message", () => {
    const err = new ApiError(409, "placeholder");
    (err as { detail: unknown }).detail = { code: "something", step_ids: [] };
    expect(apiErrorMessage(err, "fallback")).toBe("fallback");
  });

  it("never renders '[object Object]' for an array detail — the bug this helper fixes", () => {
    const err = new ApiError(422, "placeholder");
    (err as { detail: unknown }).detail = [{ msg: "real reason" }];
    const rendered = apiErrorMessage(err, "fallback");
    expect(rendered).not.toContain("[object Object]");
    // Also never leaks the "API error <status>: " prefix into user copy.
    expect(rendered).not.toMatch(/^API error \d+:/);
  });
});
