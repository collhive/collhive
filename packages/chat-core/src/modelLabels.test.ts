/**
 * The Detailed view lines that name models: every purpose, a
 * step that ran on several models, a backup from a chain, token counts only
 * when the payload carries them, and the identifier when a row has no
 * display name.
 */
import type { LlmStepModel, LlmStepModelsPayload } from "@collhive/types";
import { describe, expect, it } from "vitest";
import {
  describeConversationSummarised,
  describeConversationSummaryFailed,
  describeFallback,
  describeHistoryFit,
  describeRateLimit,
  describeRefusalCategory,
  describeRefused,
  describeRegenerated,
  describeRetryAttempt,
  describeRetrying,
  describeSkipped,
  describeStepModels,
  STEP_PURPOSE_LABELS,
} from "./modelLabels";

const opus: LlmStepModel = {
  display_name: "Claude Opus 4.7",
  identifier: "claude-opus-4-7",
  provider: "Anthropic",
  role: "primary",
  calls: 1,
  retries: 0,
  failed: false,
};

function step(purpose: string, models: LlmStepModel[] = [opus]): LlmStepModelsPayload {
  return { purpose, models };
}

describe("describeStepModels", () => {
  it.each([
    ["route", "Routed by Claude Opus 4.7"],
    ["policy_guard", "Screened by Claude Opus 4.7 (guard)"],
    ["tool_loop", "Answered by Claude Opus 4.7"],
    ["consult", "Consult answered by Claude Opus 4.7"],
    ["synthesise", "Summarised by Claude Opus 4.7"],
    ["title_generation", "Title by Claude Opus 4.7"],
    ["conversation_summary", "History summarised by Claude Opus 4.7"],
    ["admin_assistant", "Answered by Claude Opus 4.7"],
    ["skill_description_draft", "Skill description by Claude Opus 4.7"],
    ["wrapper_discovery", "Operations discovered by Claude Opus 4.7"],
    ["operation_autofill", "Operation drafted by Claude Opus 4.7"],
    ["answer_check", "Answer checked by Claude Opus 4.7"],
    ["prompt_improvement", "Prompt improved by Claude Opus 4.7"],
  ])("labels the %s purpose", (purpose, label) => {
    expect(describeStepModels(step(purpose))).toBe(label);
  });

  it("has a label for every purpose it is tested with", () => {
    expect(Object.keys(STEP_PURPOSE_LABELS).sort()).toEqual(
      [
        "admin_assistant",
        "answer_check",
        "consult",
        "conversation_summary",
        "operation_autofill",
        "prompt_improvement",
        "policy_guard",
        "route",
        "skill_description_draft",
        "synthesise",
        "title_generation",
        "tool_loop",
        "wrapper_discovery",
      ].sort()
    );
  });

  it("names every model a step ran on, in order, with its role", () => {
    const failedPrimary = { ...opus, failed: true };
    const backup: LlmStepModel = {
      display_name: "Mistral Large",
      identifier: "mistral-large-2411",
      provider: "Mistral",
      role: "backup",
      backup_position: 1,
      calls: 1,
      retries: 0,
      failed: false,
    };
    expect(describeStepModels(step("tool_loop", [failedPrimary, backup]))).toBe(
      "Answered by Claude Opus 4.7 (failed) → Mistral Large (backup 1)"
    );
  });

  it("names the chain a backup came from", () => {
    const backup: LlmStepModel = {
      ...opus,
      display_name: "Llama EU",
      role: "backup",
      backup_position: 2,
      via_chain: "EU only",
    };
    expect(describeStepModels(step("route", [backup]))).toBe(
      "Routed by Llama EU (backup 2, via chain EU only)"
    );
  });

  it("says no model answered when every one failed", () => {
    expect(describeStepModels(step("tool_loop", [{ ...opus, failed: true }]))).toBe(
      "No answer from Claude Opus 4.7 (failed)"
    );
  });

  it("appends token counts only when the payload carries usage", () => {
    expect(
      describeStepModels({
        ...step("tool_loop"),
        usage: [{ input_tokens: 1234, output_tokens: 56, requests: 2 }],
      })
    ).toBe("Answered by Claude Opus 4.7 (1,234 in / 56 out tokens)");
    expect(describeStepModels(step("tool_loop"))).not.toContain("tokens");
  });

  it("falls back to the identifier when a model has no display name", () => {
    expect(describeStepModels(step("route", [{ ...opus, display_name: "" }]))).toBe(
      "Routed by claude-opus-4-7"
    );
  });

  it("still reads an unknown purpose", () => {
    expect(describeStepModels(step("future_purpose"))).toBe("Model: Claude Opus 4.7");
  });
});

describe("the failure lines, by display name", () => {
  it("names the retried model", () => {
    expect(
      describeRetrying({
        model_name: "claude-opus-4-7",
        model_display_name: "Claude Opus 4.7",
        status_code: 503,
        attempt: 1,
        retry_after_ms: 300,
      })
    ).toBe("Retrying Claude Opus 4.7 (unavailable, 503) — attempt 1, waiting 1 s");
    expect(
      describeRetrying({
        model_name: "claude-opus-4-7",
        status_code: null,
        attempt: 1,
        retry_after_ms: 1,
      })
    ).toBe("Retrying claude-opus-4-7 (network error) — attempt 1, waiting 1 s");
  });

  it("names the kind of a provider error reported inside the stream", () => {
    expect(
      describeRetrying({
        model_name: "nvidia/nemotron-ultra",
        model_display_name: "Nemotron Ultra",
        status_code: 502,
        error_kind: "overloaded",
        attempt: 1,
        retry_after_ms: 300,
      })
    ).toBe("Retrying Nemotron Ultra (overloaded) — attempt 1, waiting 1 s");
    // No code at all: the kind still says what happened — never "network error".
    expect(
      describeRetrying({
        model_name: "claude-opus-4-7",
        status_code: null,
        error_kind: "rate_limited",
        attempt: 1,
        retry_after_ms: 1,
      })
    ).toBe("Retrying claude-opus-4-7 (rate limited) — attempt 1, waiting 1 s");
    expect(
      describeRetrying({
        model_name: "m",
        status_code: null,
        error_kind: "provider_error",
        attempt: 1,
        retry_after_ms: 1,
      })
    ).toBe("Retrying m (provider error) — attempt 1, waiting 1 s");
  });

  it("names a retry's facts: the kind a status names, the attempt, the wait and its source", () => {
    expect(
      describeRetrying({
        model_name: "claude-sonnet-4-6",
        model_display_name: "Claude Sonnet",
        status_code: 429,
        error_kind: null,
        attempt: 2,
        max_attempts: 3,
        wait_ms: 17_000,
        retry_after_ms: 17_000,
        wait_source: "retry_after",
      })
    ).toBe(
      "Retrying Claude Sonnet (rate limited, 429) — attempt 2 of 3, waiting 17 s (Retry-After)"
    );
    expect(
      describeRetrying({
        model_name: "m",
        status_code: 503,
        attempt: 1,
        max_attempts: 5,
        wait_ms: 80_000,
        wait_source: "exponential_jitter",
      })
    ).toBe("Retrying m (unavailable, 503) — attempt 1 of 5, waiting 1 min 20 s (backoff)");
    expect(
      describeRetrying({
        model_name: "m",
        status_code: 500,
        attempt: 1,
        max_attempts: 1,
        wait_ms: 5_000,
        wait_source: "fixed",
      })
    ).toBe("Retrying m (500) — attempt 1 of 1, waiting 5 s (fixed)");
    // The in-stream error's kind still stands in place of the status.
    expect(
      describeRetryAttempt({
        model_name: "m",
        status_code: 529,
        error_kind: "overloaded",
        attempt: 1,
        max_attempts: 3,
        wait_ms: 300,
        wait_source: "exponential_jitter",
      })
    ).toBe("Retrying m (overloaded) — attempt 1 of 3, waiting 1 s (backoff)");
  });

  it("adds the rate-limit headers to the trace line, never to the attempt line", () => {
    const payload = {
      model_name: "gpt-5",
      model_display_name: "GPT-5",
      status_code: 429,
      attempt: 2,
      max_attempts: 3,
      wait_ms: 17_000,
      wait_source: "retry_after" as const,
      rate_limit: {
        retry_after: "17",
        remaining: { "x-ratelimit-remaining-requests": "0" },
        reset: { "x-ratelimit-reset-requests": "12s" },
      },
    };
    expect(describeRetrying(payload)).toBe(
      "Retrying GPT-5 (rate limited, 429) — attempt 2 of 3, waiting 17 s (Retry-After) · remaining 0 requests, resets in 12 s"
    );
    expect(describeRetryAttempt(payload)).toBe(
      "Retrying GPT-5 (rate limited, 429) — attempt 2 of 3, waiting 17 s (Retry-After)"
    );
  });

  it("reads every rate-limit header shape it is sent", () => {
    expect(
      describeRateLimit(
        {
          remaining: {
            "anthropic-ratelimit-requests-remaining": "0",
            "anthropic-ratelimit-input-tokens-remaining": "1200",
          },
          reset: {
            "anthropic-ratelimit-requests-reset": "2026-10-12T10:00:12Z",
            "anthropic-ratelimit-input-tokens-reset": "6m0s",
          },
          reset_at: {
            "anthropic-ratelimit-requests-reset": new Date(2026, 9, 12, 10, 0, 12).toISOString(),
            "anthropic-ratelimit-input-tokens-reset": new Date(2026, 9, 12, 10, 6, 0).toISOString(),
          },
        },
        null,
        new Date(2026, 9, 12, 9, 0, 0)
      )
    ).toBe(
      "remaining 0 requests, 1200 input tokens, requests reset at 10:00 today, input tokens reset at 10:06 today"
    );
    // A bare remaining header has no unit to name.
    expect(describeRateLimit({ remaining: { "x-ratelimit-remaining": "3" } })).toBe("remaining 3");
    // Beside named ones, a bare header's value stands alone — no empty label.
    expect(
      describeRateLimit({
        remaining: { "x-ratelimit-remaining": "0", "x-ratelimit-remaining-tokens": "900" },
        reset: { "x-ratelimit-reset": "12s", "x-ratelimit-reset-tokens": "1m" },
      })
    ).toBe("remaining 0, 900 tokens, reset in 12 s, tokens reset in 1 min");
    // Retry-After is named only when it did not set the wait.
    expect(describeRateLimit({ retry_after: "17" }, "retry_after")).toBeNull();
    expect(describeRateLimit({ retry_after: "1700ms" }, "exponential_jitter")).toBe(
      "Retry-After 1700ms"
    );
    expect(describeRateLimit(undefined)).toBeNull();
    expect(describeRateLimit({})).toBeNull();
  });

  it("says a switch was over the model's Retry-After limit", () => {
    expect(
      describeFallback({
        from_model: "gemini-2.5-pro",
        from_model_display_name: "Gemini 2.5 Pro",
        to_model: "mistral-large-2411",
        to_model_display_name: "Mistral Large",
        to_backup_position: 1,
        status_code: 429,
        reason: "retry_after_exceeds_cap",
        requested_wait_ms: 7_200_000,
      })
    ).toBe(
      "Provider asked to wait 2 h — over Gemini 2.5 Pro's limit; switched to Mistral Large (backup 1)"
    );
    expect(
      describeFallback({
        from_model: "m",
        to_model: "b",
        status_code: 429,
        reason: "retry_after_exceeds_cap",
      })
    ).toBe("Provider asked to wait — over m's limit; switched to b (backup)");
  });

  it("names both models of a switch, by display name, with the backup's position", () => {
    expect(
      describeFallback({
        from_model: "claude-opus-4-7",
        from_model_display_name: "Claude Opus 4.7",
        to_model: "mistral-large-2411",
        to_model_display_name: "Mistral Large",
        to_backup_position: 1,
        status_code: 503,
        reason: "retry_exhausted",
        via_chain: "EU only",
      })
    ).toBe("Switched from Claude Opus 4.7 to Mistral Large (backup 1, via chain EU only)");
  });

  it("falls back to the identifiers on a switch row written by an older version", () => {
    expect(
      describeFallback({
        from_model: "claude-opus-4-7",
        to_model: "mistral-large-2411",
        status_code: null,
        reason: "model_error",
      })
    ).toBe("Switched from claude-opus-4-7 to mistral-large-2411 (backup)");
  });

  it("names a skipped backup and why", () => {
    expect(
      describeSkipped({
        model: "GPT-5",
        model_display_name: "GPT-5",
        backup_position: 1,
        reason: "attachments_unreadable",
        via_chain: null,
      })
    ).toBe("Skipped GPT-5 (backup 1, can't read the attachments)");
  });

  it("names the model a dropped answer was regenerated on", () => {
    expect(
      describeRegenerated({
        reason: "connection_dropped",
        model: "backup",
        from_model: "claude-opus-4-7",
        to_model: "mistral-large-2411",
        to_model_display_name: "Mistral Large",
        status_code: null,
        error: "RemoteProtocolError",
      })
    ).toBe("Regenerated on Mistral Large after a dropped connection");
    expect(
      describeRegenerated({
        reason: "model_error",
        model: "same",
        from_model: "x",
        to_model: "x-1",
        status_code: 500,
        error: "ModelHTTPError",
      })
    ).toBe("Regenerated on x-1 after a model error");
  });
});

describe("a permanent provider refusal", () => {
  it("reads the Gemini billing refusal with its status, code and message", () => {
    expect(
      describeRefused({
        model: "gemini-3.8-flash",
        model_display_name: "Gemini Flash",
        status_code: 402,
        provider_code: "RESOURCE_EXHAUSTED",
        category: "billing",
        message: "Your prepayment credits are depleted.",
      })
    ).toBe(
      "Gemini Flash refused: billing or credits problem (402 RESOURCE_EXHAUSTED) — Your prepayment credits are depleted."
    );
  });

  it("falls back to the identifier, and drops what the row lacks", () => {
    expect(
      describeRefused({
        model: "nvidia/nemotron",
        status_code: null,
        provider_code: null,
        category: "rejected",
        message: "",
      })
    ).toBe("nvidia/nemotron refused: request rejected");
    expect(describeRefused(undefined)).toBe("The model refused: request rejected");
  });

  it("names every category in plain words through the one formatter", () => {
    expect(describeRefusalCategory("billing")).toBe("billing or credits problem");
    expect(describeRefusalCategory("auth")).toBe("API key rejected");
    expect(describeRefusalCategory("forbidden")).toBe("access denied");
    expect(describeRefusalCategory("not_found")).toBe("model not found");
    expect(describeRefusalCategory("too_long")).toBe("conversation too long for the model");
    expect(describeRefusalCategory("rejected")).toBe("request rejected");
    expect(describeRefusalCategory("something_new")).toBe("request rejected");
  });
});

describe("an exhausted quota's reset", () => {
  const NOW = new Date(2026, 9, 14, 14, 30, 0);
  const payload = {
    model_name: "nemotron",
    model_display_name: "Nemotron",
    status_code: 429,
    attempt: 1,
    max_attempts: 3,
    wait_ms: 30_000,
    wait_source: "rate_limit_reset" as const,
    rate_limit: {
      remaining: { "x-ratelimit-remaining": "0" },
      reset: { "x-ratelimit-reset": "1792022400000" },
      reset_at: { "x-ratelimit-reset": new Date(2026, 9, 14, 14, 30, 30).toISOString() },
    },
  };

  it("names the wait's source in the attempt line", () => {
    expect(describeRetryAttempt(payload)).toBe(
      "Retrying Nemotron (rate limited, 429) — attempt 1 of 3, waiting 30 s (quota resets)"
    );
    // ...and the other sources keep their words.
    expect(describeRetryAttempt({ ...payload, wait_source: "exponential_jitter" })).toContain(
      "(backoff)"
    );
  });

  it("shows the reset as a time, not the raw number, in the trace line", () => {
    expect(describeRetrying(payload, NOW)).toBe(
      "Retrying Nemotron (rate limited, 429) — attempt 1 of 3, waiting 30 s (quota resets) · remaining 0, resets in 30 s"
    );
    const far = {
      ...payload,
      rate_limit: {
        ...payload.rate_limit,
        reset_at: { "x-ratelimit-reset": new Date(2026, 9, 15).toISOString() },
      },
    };
    expect(describeRetrying(far, NOW)).toContain("remaining 0, resets at 00:00 (15 Oct)");
    expect(describeRetrying(far, NOW)).not.toContain("1792022400000");
  });

  it("a row without reset_at still shows an absolute raw reset as a time", () => {
    const old = {
      ...payload,
      rate_limit: {
        remaining: { "x-ratelimit-remaining": "0" },
        reset: { "x-ratelimit-reset": String(new Date(2026, 9, 15).getTime()) },
      },
    };
    expect(describeRateLimit(old.rate_limit, "rate_limit_reset", NOW)).toBe(
      "remaining 0, resets at 00:00 (15 Oct)"
    );
  });

  it("a header the backend rejected (row has reset_at) shows raw, not our parse", () => {
    expect(
      describeRateLimit(
        {
          reset: { "x-ratelimit-reset": "1792022400000000" },
          reset_at: {},
        },
        null,
        NOW
      )
    ).toBe("resets 1792022400000000");
  });

  it("a reset already past reads in the past tense", () => {
    expect(
      describeRateLimit(
        {
          reset: { "x-ratelimit-reset": "x" },
          reset_at: { "x-ratelimit-reset": new Date(2026, 9, 14, 9, 0, 0).toISOString() },
        },
        null,
        NOW
      )
    ).toBe("reset at 09:00 today");
  });

  it("an unreadable reset shows the raw text", () => {
    expect(describeRateLimit({ reset: { "x-ratelimit-reset": "soon" } }, null, NOW)).toBe(
      "resets soon"
    );
  });

  it("says a switch was because the quota resets too late", () => {
    expect(
      describeFallback({
        from_model: "nemotron",
        from_model_display_name: "Nemotron",
        to_model: "m",
        to_model_display_name: "Mistral Large",
        to_backup_position: 1,
        status_code: 429,
        reason: "retry_after_exceeds_cap",
        requested_wait_ms: 34_200_000,
        wait_source: "rate_limit_reset",
      })
    ).toBe(
      "Quota resets in 9 h 30 min — over Nemotron's limit; switched to Mistral Large (backup 1)"
    );
  });
});

describe("describeHistoryFit", () => {
  const base = {
    call: "persona_run" as const,
    messages_sent: 38,
    messages_available: 120,
    estimated_tokens: 14_200,
    room_tokens: 180_000,
    ratio: 4,
    ratio_source: "default" as const,
    model: "Claude Sonnet",
    model_identifier: "claude-sonnet",
    model_id: null,
    trimmed: false,
  };

  it("reads the messages sent, the size, the model and the room", () => {
    expect(describeHistoryFit({ ...base })).toBe(
      "History: 38 of 120 messages (≈14k tokens) · Claude Sonnet · room 180k"
    );
  });

  it("says when the history was trimmed to fit", () => {
    expect(describeHistoryFit({ ...base, trimmed: true })).toBe(
      "History: 38 of 120 messages (≈14k tokens) · Claude Sonnet · room 180k · trimmed to fit"
    );
  });

  it("says when the model has no window recorded", () => {
    expect(describeHistoryFit({ ...base, room_tokens: null })).toBe(
      "History: 38 of 120 messages (≈14k tokens) · Claude Sonnet · no window recorded, cap only"
    );
  });

  it("says how many unreadable messages the load skipped", () => {
    expect(
      describeHistoryFit({ ...base, skipped_unreadable: { count: 2, sequences: [4, 9] } })
    ).toBe(
      "History: 38 of 120 messages (≈14k tokens) · Claude Sonnet · room 180k · 2 unreadable skipped"
    );
  });

  it("names the call when it is not the persona's run", () => {
    expect(describeHistoryFit({ ...base, call: "routing", estimated_tokens: 640 })).toBe(
      "History (routing): 38 of 120 messages (≈640 tokens) · Claude Sonnet · room 180k"
    );
  });

  it("says routing got the summary plus the latest messages", () => {
    const routing = { ...base, call: "routing" as const, scope: "routing_tail" as const };
    expect(describeHistoryFit({ ...routing, messages_sent: 6, summary_tokens: 900 })).toBe(
      "History (routing): 6 of 120 messages (≈14k tokens) · Claude Sonnet · room 180k · summary + latest messages"
    );
    expect(describeHistoryFit({ ...routing, messages_sent: 6, summary_tokens: 0 })).toBe(
      "History (routing): 6 of 120 messages (≈14k tokens) · Claude Sonnet · room 180k · latest messages only"
    );
  });

  it("names a synthesis call", () => {
    expect(describeHistoryFit({ ...base, call: "synthesis" })).toBe(
      "History (synthesis): 38 of 120 messages (≈14k tokens) · Claude Sonnet · room 180k"
    );
  });

  it("reads one message in the singular and a window in millions", () => {
    expect(
      describeHistoryFit({
        ...base,
        messages_sent: 1,
        messages_available: 1,
        room_tokens: 1_048_576,
      })
    ).toBe("History: 1 of 1 message (≈14k tokens) · Claude Sonnet · room 1.0M");
  });

  it("says when the fixed part left no room", () => {
    expect(describeHistoryFit({ ...base, room_tokens: -300, trimmed: true })).toBe(
      "History: 38 of 120 messages (≈14k tokens) · Claude Sonnet · no room left · trimmed to fit"
    );
  });

  it("falls back to the identifier and survives a missing payload", () => {
    expect(describeHistoryFit({ ...base, model: "" })).toContain("claude-sonnet");
    expect(describeHistoryFit(undefined)).toBe("History");
  });
});

describe("the rolling summary lines", () => {
  const summarised = {
    call: "persona_run" as const,
    scope: "conversation" as const,
    from_sequence: 1,
    through_sequence: 40,
    messages_summarised: 40,
    batches: 1,
    input_tokens_estimate: 10_400,
    summary_tokens_before: 0,
    summary_tokens_after: 900,
    first: true,
    reactive: false,
    model: "Claude Haiku",
  };

  it("reads what was folded, how big the summary became and which model wrote it", () => {
    expect(describeConversationSummarised(summarised)).toBe(
      "Summarised 40 older messages (≈10k tokens) into a ≈900-token summary · Claude Haiku"
    );
  });

  it("says when a model rejected the request as too long, and when only part fit", () => {
    expect(describeConversationSummarised({ ...summarised, reactive: true, partial: true })).toBe(
      "Summarised 40 older messages (≈10k tokens) into a ≈900-token summary · Claude Haiku" +
        " · the model said the request was too long · the rest next turn"
    );
  });

  it("is singular for one message and holds no text", () => {
    expect(describeConversationSummarised({ ...summarised, messages_summarised: 1 })).toContain(
      "Summarised 1 older message ("
    );
    expect(describeConversationSummarised(undefined)).toBe("Older messages summarised");
  });

  it.each([
    ["no_model", "no model to write it"],
    ["model_error", "the model failed"],
    ["empty", "the model returned nothing"],
    ["race", "a newer summary was already saved"],
  ] as const)("names why an update failed: %s", (reason, why) => {
    expect(
      describeConversationSummaryFailed({
        call: "persona_run",
        scope: "conversation",
        reason,
        from_sequence: 1,
        through_sequence: 9,
        reactive: false,
      })
    ).toBe(`Summary not updated: ${why} - older messages were left out`);
  });
});
