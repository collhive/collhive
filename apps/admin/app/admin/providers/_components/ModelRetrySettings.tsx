"use client";

import type { RetryWaitStrategy } from "@collhive/types";
import {
  type RetryDraft,
  type RetryErrors,
  retryBounds,
  retryFieldEnabled,
} from "@/lib/retrySettings";
import { Field } from "../../_components/Field";
import { Input } from "../../_components/Input";

const HELPER =
  "Retries before moving on, the Retry-After rule and the wait between retries apply to temporary failures (rate limited, overloaded, connection dropped). Permanent errors go straight to the next model in the list.";

const STRATEGIES: { value: RetryWaitStrategy; label: string }[] = [
  { value: "exponential_jitter", label: "Exponential backoff with random jitter" },
  { value: "fixed", label: "Fixed" },
];

const DISABLED_INPUT = "disabled:cursor-not-allowed";

/** A dependent input's wrapper: dimmed as a whole, label included, while
 * the input is disabled. */
const dimmedWhen = (disabled: boolean) => ({ opacity: disabled ? 0.4 : 1 });

const HONOR_ERROR_ID = "form-model-honor-retry-after-error";
const WAIT_ERROR_ID = "form-model-retry-wait-error";

const optionLabel = "flex items-center gap-2 text-xs cursor-pointer";

/**
 * The model form's retry settings: the model's own retry
 * policy for a temporary failure, the content of the model editor's Retries
 * tab (it was a collapsed "Advanced: retries" section before the
 * tabs). The bounds come from `lib/retrySettings.ts`, the one client copy of
 * `backend/constants.py`'s. The dependent inputs (the longest Retry-After
 * wait, the fixed wait) stay mounted and are only disabled, so a value the
 * admin typed survives a toggle.
 */
export function ModelRetrySettings({
  draft,
  errors,
  onChange,
}: {
  draft: RetryDraft;
  errors: RetryErrors;
  onChange: (next: RetryDraft) => void;
}) {
  const maxRetries = retryBounds("max_retries");
  const afterMax = retryBounds("retry_after_max_seconds");
  const fixedWait = retryBounds("retry_fixed_wait_seconds");
  const outputRetries = retryBounds("output_retries");
  const afterEnabled = retryFieldEnabled(draft, "retry_after_max_seconds");
  const fixedEnabled = retryFieldEnabled(draft, "retry_fixed_wait_seconds");

  return (
    <div className="flex flex-col gap-2.5">
      <p className="text-xs" style={{ color: "var(--color-text-muted)" }}>
        {HELPER}
      </p>
      <Input
        label="Retries before moving on"
        id="form-model-max-retries"
        type="number"
        inputMode="numeric"
        min={maxRetries.min}
        max={maxRetries.max}
        step={1}
        value={draft.max_retries}
        onChange={(e) => onChange({ ...draft, max_retries: e.target.value })}
        error={errors.max_retries}
      />
      <div className="flex flex-col gap-1">
        <label className={optionLabel} style={{ color: "var(--color-text-primary)" }}>
          <input
            type="checkbox"
            id="form-model-honor-retry-after"
            checked={draft.honor_retry_after}
            onChange={(e) => onChange({ ...draft, honor_retry_after: e.target.checked })}
            aria-invalid={errors.honor_retry_after ? true : undefined}
            aria-describedby={errors.honor_retry_after ? HONOR_ERROR_ID : undefined}
            className="h-3.5 w-3.5"
            style={{ accentColor: "var(--color-warm-authority)" }}
          />
          Respect the provider's Retry-After and quota reset
        </label>
        <p className="text-xs" style={{ color: "var(--color-text-muted)" }}>
          Off: this model's own wait rule is used instead, even when the provider says its quota
          resets hours later.
        </p>
        {errors.honor_retry_after && (
          <p id={HONOR_ERROR_ID} className="text-xs" style={{ color: "var(--color-error)" }}>
            {errors.honor_retry_after}
          </p>
        )}
      </div>
      <div style={dimmedWhen(!afterEnabled)}>
        <Input
          label="Longest wait to honour (seconds)"
          id="form-model-retry-after-max"
          type="number"
          inputMode="numeric"
          min={afterMax.min}
          max={afterMax.max}
          step={1}
          disabled={!afterEnabled}
          className={DISABLED_INPUT}
          value={draft.retry_after_max_seconds}
          onChange={(e) => onChange({ ...draft, retry_after_max_seconds: e.target.value })}
          error={errors.retry_after_max_seconds}
        />
      </div>
      <Field
        label="Wait between retries"
        id="form-model-retry-wait"
        labelFor={null}
        error={errors.retry_wait_strategy}
        errorId={errors.retry_wait_strategy ? WAIT_ERROR_ID : undefined}
      >
        <div
          role="radiogroup"
          aria-labelledby="form-model-retry-wait-label"
          aria-invalid={errors.retry_wait_strategy ? true : undefined}
          aria-describedby={errors.retry_wait_strategy ? WAIT_ERROR_ID : undefined}
          className="flex flex-col gap-1.5"
        >
          {STRATEGIES.map(({ value, label }) => (
            <label
              key={value}
              className={optionLabel}
              style={{ color: "var(--color-text-primary)" }}
            >
              <input
                type="radio"
                name="form-model-retry-wait"
                value={value}
                checked={draft.retry_wait_strategy === value}
                onChange={() => onChange({ ...draft, retry_wait_strategy: value })}
                className="h-3.5 w-3.5"
                style={{ accentColor: "var(--color-warm-authority)" }}
              />
              {label}
            </label>
          ))}
        </div>
      </Field>
      <div className="pl-5" style={dimmedWhen(!fixedEnabled)}>
        <Input
          label="Fixed wait (seconds)"
          id="form-model-retry-fixed-wait"
          type="number"
          inputMode="numeric"
          min={fixedWait.min}
          max={fixedWait.max}
          step={1}
          disabled={!fixedEnabled}
          className={DISABLED_INPUT}
          value={draft.retry_fixed_wait_seconds}
          onChange={(e) => onChange({ ...draft, retry_fixed_wait_seconds: e.target.value })}
          error={errors.retry_fixed_wait_seconds}
        />
      </div>
      <Input
        label="Output retries"
        id="form-model-output-retries"
        type="number"
        inputMode="numeric"
        min={outputRetries.min}
        max={outputRetries.max}
        step={1}
        value={draft.output_retries}
        onChange={(e) => onChange({ ...draft, output_retries: e.target.value })}
        error={errors.output_retries}
      />
      <p className="text-xs" style={{ color: "var(--color-text-muted)" }}>
        How many times this model is asked again when its reply is not in the form the call required
        (for example text where a tool call was required). Tool-call retries are separate and not
        changed by this.
      </p>
    </div>
  );
}
