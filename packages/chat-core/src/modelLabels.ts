/**
 * Detailed view lines that name models — one copy for web,
 * desktop and the Admin Assistant (chat-ui's TracePanel) and mobile
 * (`apps/mobile/src/traceLabels.ts`). Pure: no React, no DOM.
 *
 * Every line names a model by its display name, falling back to the
 * provider's identifier (a row written, or a model built
 * outside a model setting). Token counts appear only when the payload
 * carries `usage` — the server sends it to a DEBUG turn only.
 */
import type {
  ConversationSummarisedPayload,
  ConversationSummaryFailedPayload,
  HistoryFitPayload,
  LlmFallbackPayload,
  LlmFallbackSkippedPayload,
  LlmRateLimitInfo,
  LlmRefusalCategory,
  LlmRefusedPayload,
  LlmRetryingPayload,
  LlmStepModel,
  LlmStepModelsPayload,
  LlmStepUsage,
  LlmStreamRegeneratedPayload,
} from "@collhive/types";
import { formatDuration } from "./duration";
import { formatResetWhen } from "./resetTime";

type PurposeLabel = {
  /** Lead-in of a step one of whose models answered: "Answered by". */
  done: string;
  /** Lead-in of a step none of whose models answered. */
  failed: string;
  /** Appended after the models: " (guard)". */
  suffix?: string;
};

/**
 * Every `llm_step_models` purpose (`MODEL_STEP_PURPOSES` in
 * `backend/constants.py` — `backend/tests/unit/test_model_step_purposes.py`
 * fails when the two drift).
 */
export const STEP_PURPOSE_LABELS: Record<string, PurposeLabel> = {
  route: { done: "Routed by", failed: "Routing failed on" },
  policy_guard: { done: "Screened by", failed: "Screening failed on", suffix: " (guard)" },
  tool_loop: { done: "Answered by", failed: "No answer from" },
  consult: { done: "Consult answered by", failed: "Consult got no answer from" },
  synthesise: { done: "Summarised by", failed: "Summary failed on" },
  title_generation: { done: "Title by", failed: "Title failed on" },
  conversation_summary: { done: "History summarised by", failed: "History summary failed on" },
  admin_assistant: { done: "Answered by", failed: "No answer from" },
  skill_description_draft: { done: "Skill description by", failed: "Skill description failed on" },
  wrapper_discovery: { done: "Operations discovered by", failed: "Discovery failed on" },
  operation_autofill: { done: "Operation drafted by", failed: "Operation draft failed on" },
  answer_check: { done: "Answer checked by", failed: "Answer check failed on" },
  prompt_improvement: { done: "Prompt improved by", failed: "Prompt improvement failed on" },
};

const FALLBACK_PURPOSE: PurposeLabel = { done: "Model:", failed: "Failed on" };

function count(n: number): string {
  return n.toLocaleString("en-US");
}

function tokens(usage: LlmStepUsage | undefined): string | null {
  if (!usage) return null;
  return `${count(usage.input_tokens ?? 0)} in / ${count(usage.output_tokens ?? 0)} out tokens`;
}

/** "backup 2, via chain EU only" — the role notes of a backup. */
function backupNotes(position: number | null | undefined, viaChain: string | null | undefined) {
  const notes: string[] = [];
  notes.push(position ? `backup ${position}` : "backup");
  if (viaChain) notes.push(`via chain ${viaChain}`);
  return notes;
}

function describeStepModel(model: LlmStepModel, usage: LlmStepUsage | undefined): string {
  const name = model.display_name || model.identifier || "model";
  const notes: string[] = [];
  if (model.role === "backup") notes.push(...backupNotes(model.backup_position, model.via_chain));
  if (model.failed) notes.push("failed");
  const tokenNote = tokens(usage);
  if (tokenNote) notes.push(tokenNote);
  return notes.length ? `${name} (${notes.join(", ")})` : name;
}

/** "Answered by Claude Opus 4.7 → Mistral Large (backup 1, via chain EU only)". */
export function describeStepModels(payload: LlmStepModelsPayload | undefined): string {
  const models = payload?.models ?? [];
  const label = STEP_PURPOSE_LABELS[payload?.purpose ?? ""] ?? FALLBACK_PURPOSE;
  const answered = models.some((m) => !m.failed);
  const names = models.map((m, i) => describeStepModel(m, payload?.usage?.[i])).join(" → ");
  return `${answered ? label.done : label.failed} ${names || "model"}${label.suffix ?? ""}`;
}

/**
 * Plain words for a provider error's kind: `rate_limited` ->
 * "rate limited". The backend's kinds are a short closed set of
 * snake_case words, so replacing the underscores is enough.
 */
function errorKindWords(kind: string): string {
  return kind.replace(/_/g, " ");
}

/**
 * The kind a temporary HTTP status names — the temporary half
 * of `backend/agents/llm.py::_STATUS_KINDS`, so a 429 reads "rate limited,
 * 429". A status not listed shows as its bare code.
 */
const STATUS_KIND_WORDS: Record<number, string> = {
  429: "rate limited",
  502: "unavailable",
  503: "unavailable",
  504: "timeout",
  529: "overloaded",
};

/**
 * Why a retry happened: an in-stream provider error's kind in
 * place of the status — "overloaded"; else the status, with the kind it
 * names — "rate limited, 429"; with neither, a network error. `null` when
 * the payload says nothing about the error (a retry known only from the
 * `recovery` frame).
 */
function retryReason(payload: LlmRetryingPayload): string | null {
  if (payload.error_kind) return errorKindWords(payload.error_kind);
  if (payload.status_code) {
    const words = STATUS_KIND_WORDS[payload.status_code];
    return words ? `${words}, ${payload.status_code}` : `${payload.status_code}`;
  }
  return "status_code" in payload ? "network error" : null;
}

/** "(Retry-After)" — what set the wait. */
const WAIT_SOURCE_WORDS: Record<string, string> = {
  retry_after: "Retry-After",
  exponential_jitter: "backoff",
  fixed: "fixed",
  // No Retry-After, but an exhausted quota's reset set the wait.
  rate_limit_reset: "quota resets",
};

/**
 * "Retrying Claude Sonnet (rate limited, 429) — attempt 2 of 3, waiting
 * 17 s (Retry-After)" — the retry's facts, one line. The
 * details-on recovery line in the bubble and the start of the Detailed view
 * trace line. A row written before those fields existed has no maximum, wait source or
 * `wait_ms` (its `retry_after_ms` stands in); what is missing is left out.
 */
export function describeRetryAttempt(payload: LlmRetryingPayload | undefined): string {
  const p = payload ?? ({} as LlmRetryingPayload);
  // No name (the frame withheld it, or details were turned on mid-wait):
  // None is shown, never a placeholder.
  const name = p.model_display_name || p.model_name;
  const reason = payload ? retryReason(p) : "network error";
  const subject = name ? `Retrying ${name}` : "Retrying";
  const head = reason ? `${subject} (${reason})` : subject;
  const facts: string[] = [];
  if (p.attempt)
    facts.push(
      p.max_attempts ? `attempt ${p.attempt} of ${p.max_attempts}` : `attempt ${p.attempt}`
    );
  const wait = p.wait_ms ?? p.retry_after_ms;
  if (typeof wait === "number") {
    const source = p.wait_source ? WAIT_SOURCE_WORDS[p.wait_source] : undefined;
    facts.push(`waiting ${formatDuration(wait)}${source ? ` (${source})` : ""}`);
  }
  return facts.length ? `${head} — ${facts.join(", ")}` : head;
}

/**
 * "requests" from `x-ratelimit-remaining-requests` /
 * `anthropic-ratelimit-requests-remaining`; "" for a bare
 * `x-ratelimit-remaining` / `x-ratelimit-reset`, which names no unit — the
 * callers then show the value alone ("remaining 0", "reset in 12 s").
 */
function rateLimitLabel(header: string, word: "remaining" | "reset"): string {
  return header
    .toLowerCase()
    .replace(new RegExp(`^x-ratelimit-${word}-?`), "")
    .replace(/^anthropic-ratelimit-/, "")
    .replace(new RegExp(`-?${word}$`), "")
    .replace(/-/g, " ")
    .trim();
}

/**
 * "remaining 0 requests, resets in 12 min" — the rate-limit headers a
 * retried reply carried, for the Detailed view trace line. A
 * reset reads as a clock time or a relative wait (`formatResetWhen`),
 * from the backend's parsed `reset_at` when the row has it. The
 * Retry-After header is named only when it did not set the wait (the box
 * was off, or the loop level retried).
 */
export function describeRateLimit(
  rateLimit: LlmRateLimitInfo | null | undefined,
  waitSource?: string | null,
  now: Date = new Date()
): string | null {
  if (!rateLimit) return null;
  const parts: string[] = [];
  const remaining = Object.entries(rateLimit.remaining ?? {});
  if (remaining.length) {
    parts.push(
      `remaining ${remaining
        .map(([h, v]) => `${v} ${rateLimitLabel(h, "remaining")}`.trim())
        .join(", ")}`
    );
  }
  const reset = Object.entries(rateLimit.reset ?? {});
  const when = (h: string, v: string) =>
    formatResetWhen(v, rateLimit.reset_at?.[h], now, rateLimit.reset_at !== undefined);
  if (reset.length === 1) {
    const [h, v] = reset[0];
    const w = when(h, v);
    parts.push(`${w.past ? "reset" : "resets"} ${w.text}`);
  } else if (reset.length > 1) {
    parts.push(
      reset
        .map(([h, v]) => {
          const label = rateLimitLabel(h, "reset");
          return `${label ? `${label} ` : ""}reset ${when(h, v).text}`;
        })
        .join(", ")
    );
  }
  if (rateLimit.retry_after && waitSource !== "retry_after") {
    parts.push(`Retry-After ${rateLimit.retry_after}`);
  }
  return parts.length ? parts.join(", ") : null;
}

/**
 * The Detailed view trace line of a retry: its facts
 * (`describeRetryAttempt`) and, when the reply carried them, the
 * rate-limit headers — "Retrying Claude Sonnet (rate limited, 429) —
 * attempt 2 of 3, waiting 17 s (Retry-After) · remaining 0 requests,
 * resets in 12 s". Without those fields it reads as before: "Retrying
 * Claude Opus 4.7 (unavailable, 503)".
 */
export function describeRetrying(
  payload: LlmRetryingPayload | undefined,
  now: Date = new Date()
): string {
  const line = describeRetryAttempt(payload);
  const limits = describeRateLimit(payload?.rate_limit, payload?.wait_source, now);
  return limits ? `${line} · ${limits}` : line;
}

/**
 * "Switched from Claude Opus 4.7 to Mistral Large (backup 1)" — or, when
 * the provider asked for a wait over the model's cap: "Provider
 * asked to wait 2 h — over Claude Opus 4.7's limit; switched to Mistral Large
 * (backup 1)".
 */
export function describeFallback(payload: LlmFallbackPayload | undefined): string {
  const from = payload?.from_model_display_name || payload?.from_model || "the model";
  const to = payload?.to_model_display_name || payload?.to_model || "the backup model";
  const notes = backupNotes(payload?.to_backup_position, payload?.via_chain);
  if (payload?.reason === "retry_after_exceeds_cap") {
    const quota = payload.wait_source === "rate_limit_reset";
    const asked =
      typeof payload.requested_wait_ms === "number"
        ? quota
          ? `Quota resets in ${formatDuration(payload.requested_wait_ms)}`
          : `Provider asked to wait ${formatDuration(payload.requested_wait_ms)}`
        : quota
          ? "Quota exhausted"
          : "Provider asked to wait";
    return `${asked} — over ${from}'s limit; switched to ${to} (${notes.join(", ")})`;
  }
  return `Switched from ${from} to ${to} (${notes.join(", ")})`;
}

/** Plain words for an `llm_fallback_skipped` reason. */
function skippedReason(reason: string | undefined): string {
  switch (reason) {
    case "model_disabled":
      return "model disabled";
    case "provider_disabled":
      return "provider disabled";
    case "attachments_unreadable":
      return "can't read the attachments";
    default:
      return "unavailable";
  }
}

/** "Skipped GPT-5 (backup 1, can't read the attachments)". */
export function describeSkipped(payload: LlmFallbackSkippedPayload | undefined): string {
  const name = payload?.model_display_name || payload?.model || "backup model";
  const notes = payload?.backup_position ? [`backup ${payload.backup_position}`] : [];
  if (payload?.via_chain) notes.push(`via chain ${payload.via_chain}`);
  notes.push(skippedReason(payload?.reason));
  return `Skipped ${name} (${notes.join(", ")})`;
}

/** "Regenerated on Mistral Large after a dropped connection". */
export function describeRegenerated(payload: LlmStreamRegeneratedPayload | undefined): string {
  const name = payload?.to_model_display_name || payload?.to_model || "the model";
  const why = payload?.reason === "model_error" ? "a model error" : "a dropped connection";
  return `Regenerated on ${name} after ${why}`;
}

/**
 * A refusal category in plain words — the one formatter every
 * Detailed view line uses. Mirrors `MODEL_REFUSAL_CATEGORY_WORDS` in
 * `backend/constants.py` for the log; an unknown category reads as a
 * rejection.
 */
export function describeRefusalCategory(category: LlmRefusalCategory | string | undefined): string {
  switch (category) {
    case "billing":
      return "billing or credits problem";
    case "auth":
      return "API key rejected";
    case "forbidden":
      return "access denied";
    case "not_found":
      return "model not found";
    case "too_long":
      return "conversation too long for the model";
    default:
      return "request rejected";
  }
}

/**
 * "Gemini Flash refused: billing or credits problem (402 RESOURCE_EXHAUSTED)
 * — Your prepayment credits are depleted…". The provider's
 * message is already bounded by the server; nothing is added when it is empty.
 */
export function describeRefused(payload: LlmRefusedPayload | undefined): string {
  const name = payload?.model_display_name || payload?.model || "The model";
  const ident = [payload?.status_code, payload?.provider_code]
    .filter((v) => v !== null && v !== undefined && v !== "")
    .join(" ");
  const head = `${name} refused: ${describeRefusalCategory(payload?.category)}${
    ident ? ` (${ident})` : ""
  }`;
  return payload?.message ? `${head} — ${payload.message}` : head;
}

/** 14_200 -> "14k", 640 -> "640", 1_048_576 -> "1.0M". */
function compactTokens(n: number): string {
  if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(1)}M`;
  if (n >= 1000) return `${Math.round(n / 1000)}k`;
  return String(n);
}

/**
 * "Summarised 40 messages (≈10k tokens) into a ≈1k-token summary · Claude Haiku"
 *what a summary update folded and how big the summary became.
 * A reactive update (the model rejected the request as too long) says so. The
 * payload holds ranges and sizes, never the summary text.
 */
export function describeConversationSummarised(
  payload: ConversationSummarisedPayload | undefined
): string {
  if (!payload) return "Older messages summarised";
  const noun = payload.messages_summarised === 1 ? "message" : "messages";
  const parts = [
    `Summarised ${payload.messages_summarised} older ${noun} (≈${compactTokens(payload.input_tokens_estimate)} tokens) into a ≈${compactTokens(payload.summary_tokens_after)}-token summary`,
    payload.model || "model",
  ];
  if (payload.reactive) parts.push("the model said the request was too long");
  if (payload.partial) parts.push("the rest next turn");
  return parts.join(" · ");
}

const SUMMARY_FAILED_REASONS: Record<string, string> = {
  no_model: "no model to write it",
  model_error: "the model failed",
  empty: "the model returned nothing",
  race: "a newer summary was already saved",
};

/** "Summary not updated: the model failed - older messages were left out". */
export function describeConversationSummaryFailed(
  payload: ConversationSummaryFailedPayload | undefined
): string {
  const why = SUMMARY_FAILED_REASONS[payload?.reason ?? ""] ?? "it could not be written";
  return `Summary not updated: ${why} - older messages were left out`;
}

/**
 * The history one model call was sent: "History: 38 of 120
 * messages (≈14k tokens) · Claude Sonnet · room 180k", with "trimmed to fit"
 * when older messages were left out, and "no window recorded, cap only" when
 * the model has no context window on record. A call that is not the persona's
 * own run is named: "History (routing): ...". Names the model by its display
 * name; the payload holds no message text.
 */
export function describeHistoryFit(payload: HistoryFitPayload | undefined): string {
  if (!payload) return "History";
  const lead = payload.call === "persona_run" ? "History" : `History (${payload.call})`;
  const noun = payload.messages_available === 1 ? "message" : "messages";
  const parts = [
    `${lead}: ${payload.messages_sent} of ${payload.messages_available} ${noun} (≈${compactTokens(payload.estimated_tokens)} tokens)`,
    payload.model || payload.model_identifier || "model",
  ];
  if (payload.room_tokens === null) parts.push("no window recorded, cap only");
  else if (payload.room_tokens <= 0) parts.push("no room left");
  else parts.push(`room ${compactTokens(payload.room_tokens)}`);
  if (payload.scope === "routing_tail") {
    parts.push(
      (payload.summary_tokens ?? 0) > 0 ? "summary + latest messages" : "latest messages only"
    );
  }
  if (payload.trimmed) parts.push("trimmed to fit");
  const unreadable = payload.skipped_unreadable?.count ?? 0;
  if (unreadable > 0) parts.push(`${unreadable} unreadable skipped`);
  return parts.join(" · ");
}
