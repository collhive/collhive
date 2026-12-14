import type { AutomationBlockOut, AutomationStepOut } from "@collhive/types";
import { useEffect, useState } from "react";
import { chatButtonStyle } from "../chatControlStyles";
import { describeInterval } from "../scheduleFormat";
import type { SchedulePreviewFn } from "../useSchedulePreview";
import ScheduleEditor, {
  defaultScheduleTimezone,
  type ScheduleEditorValue,
} from "./ScheduleEditor";

/**
 * The value an `AutomationParamsForm` submission produces — deliberately shaped as a thin, ungrouped edit rather than a
 * hand-built merge of blueprint defaults + overrides: the caller (the
 * enable flow in `AutomationNewScreen`, or the "edit params" flow in
 * `AutomationInstanceScreen`) sends this straight to `enableBlueprint`'s
 * `params`/`delivery_target_url` or `updateInstance`'s `params`/`schedule`
 * — the `normalize_trigger_schedule_override` rule (mutual exclusivity
 * of `cron`/`interval_seconds`, cross-key cursor recompute) happens
 * SERVER-SIDE. This form never computes an overlay itself.
 */
export interface AutomationParamsFormValue {
  /** step_id -> the full replacement params object for that (non-trigger)
   * step, for every step this form rendered fields for. */
  params: Record<string, Record<string, string>>;
  /** The scheduled trigger step's own id, or null when the blueprint has
   * no scheduled trigger step — the key the caller merges `schedule`
   * under for an enable-flow `BlueprintEnableRequest.params` (which has no
   * separate top-level schedule field; `InstanceUpdateRequest` callers can
   * ignore this and use `schedule` directly). */
  scheduleStepId: string | null;
  /** The (single) scheduled trigger step's new schedule, or null when the
   * blueprint has no scheduled trigger step (webhook-triggered) or the
   * caller left the field untouched at its existing value with nothing to
   * change. Always `{ cron, timezone? }` (`daily_at` was
   * retired into `cron`; the timezone of the existing schedule travels with
   * it); an `interval_seconds` automation keeps its existing schedule
   * untouched by this form. Edited with the shared `ScheduleEditor`
   * */
  schedule: { cron: string; timezone?: string; jitter_seconds?: number } | null;
}

interface Props {
  steps: AutomationStepOut[];
  blockById: Map<string, AutomationBlockOut>;
  submitLabel: string;
  submitting: boolean;
  error: string | null;
  onSubmit: (value: AutomationParamsFormValue) => void;
  onCancel: () => void;
  /** The backend's schedule preview (`client.previewSchedule`) behind the schedule editor. */
  previewSchedule?: SchedulePreviewFn;
  /** Whether any value differs from what the form opened with. */
  onDirtyChange?: (dirty: boolean) => void;
}

const fieldStyle: React.CSSProperties = { width: "100%", maxWidth: 480 };

const labelStyle: React.CSSProperties = {
  fontSize: 11,
  fontWeight: 600,
  letterSpacing: "0.06em",
  textTransform: "uppercase",
  color: "var(--color-text-secondary)",
  marginBottom: 8,
  display: "block",
};

function isScheduledTrigger(step: AutomationStepOut, blockById: Map<string, AutomationBlockOut>) {
  const block = blockById.get(step.block_id);
  return step.role === "trigger" && block?.subtype === "scheduled";
}

function paramProperties(
  step: AutomationStepOut,
  blockById: Map<string, AutomationBlockOut>
): string[] {
  const block = blockById.get(step.block_id);
  const properties = block?.parameter_schema?.properties as Record<string, unknown> | undefined;
  return properties ? Object.keys(properties) : [];
}

/**
 * A generic, block-agnostic params/schedule editor — used both by `AutomationNewScreen`'s enable flow and
 * `AutomationInstanceScreen`'s "edit params" flow. Renders one text input
 * per declared `parameter_schema` property for every non-delivery step
 * (skips delivery steps entirely — "post to chat" needs no configuration
 * here; a webhook delivery's target URL is a separate, admin/enable-time
 * concern not covered by this MVP form), plus the shared
 * `ScheduleEditor` for a scheduled trigger step. Every field is pre-filled from the
 * step's own current `params`, so submitting untouched is a no-op replay
 * of the existing values.
 */
export default function AutomationParamsForm({
  steps,
  blockById,
  submitLabel,
  submitting,
  error,
  onSubmit,
  onCancel,
  previewSchedule,
  onDirtyChange,
}: Props) {
  const scheduledTriggerStep = steps.find((s) => isScheduledTrigger(s, blockById));
  const configurableSteps = steps.filter((s) => {
    const block = blockById.get(s.block_id);
    return block?.kind !== "delivery" && s.id !== scheduledTriggerStep?.id;
  });

  const existingCron = (scheduledTriggerStep?.params?.cron as string | undefined) ?? "";
  const existingInterval = scheduledTriggerStep?.params?.interval_seconds;
  // An interval schedule is not edited here, and it WINS over any cron the step
  // also carries (the scheduler's rule: interval_seconds > cron), so a step with
  // an interval is shown as-is and an untouched save keeps it.
  const intervalOnly = existingInterval != null && existingInterval !== "";
  const existingJitterRaw = Number(scheduledTriggerStep?.params?.jitter_seconds);
  const existingJitter =
    Number.isInteger(existingJitterRaw) && existingJitterRaw > 0 ? existingJitterRaw : null;
  const [schedule, setSchedule] = useState<ScheduleEditorValue>({
    cron: existingCron,
    timezone: defaultScheduleTimezone(
      existingCron,
      scheduledTriggerStep?.params?.timezone as string | undefined
    ),
    intervalSeconds: null,
    jitterSeconds: existingJitter,
  });
  const [scheduleOk, setScheduleOk] = useState(true);
  const [fieldValues, setFieldValues] = useState<Record<string, Record<string, string>>>(() => {
    const initial: Record<string, Record<string, string>> = {};
    for (const step of configurableSteps) {
      const keys = paramProperties(step, blockById);
      if (keys.length === 0) continue;
      const values: Record<string, string> = {};
      for (const key of keys) {
        const existing = step.params?.[key];
        values[key] = existing === undefined || existing === null ? "" : String(existing);
      }
      initial[step.id] = values;
    }
    return initial;
  });

  // What the form opened with, to tell an edit from an untouched form.
  const [opened] = useState(() => ({
    cron: schedule.cron,
    timezone: schedule.timezone,
    jitter: schedule.jitterSeconds ?? null,
    fields: JSON.stringify(fieldValues),
  }));
  const dirty =
    schedule.cron !== opened.cron ||
    schedule.timezone !== opened.timezone ||
    (schedule.jitterSeconds ?? null) !== opened.jitter ||
    JSON.stringify(fieldValues) !== opened.fields;
  // biome-ignore lint/correctness/useExhaustiveDependencies: the callback is the host's; only a change of `dirty` is reported
  useEffect(() => {
    onDirtyChange?.(dirty);
  }, [dirty]);
  // biome-ignore lint/correctness/useExhaustiveDependencies: runs on unmount only
  useEffect(() => () => onDirtyChange?.(false), []);

  function handleFieldChange(stepId: string, key: string, value: string) {
    setFieldValues((prev) => ({
      ...prev,
      [stepId]: { ...prev[stepId], [key]: value },
    }));
  }

  function handleSubmit(e: React.FormEvent) {
    e.preventDefault();
    // An optional `parameter_schema`
    // property this form pre-fills with "" (because the step never had a
    // value for it) must not be submitted as an explicit empty string —
    // on the edit path, `InstanceUpdateRequest.params` is a FULL
    // REPLACEMENT of that instance-step's params, so a literal "" there
    // would persist an empty string over a key that was previously simply
    // ABSENT. Every still-empty KEY is omitted — but the step's OWN entry
    // in `params` is always included, even when it ends up `{}`.
    // Dropping the whole step (the original shape) turned "clear this
    // step's last field and Save" into a silent 200 no-op instead of the
    // backend's own 400 for a cleared REQUIRED field (`update_instance`
    // treats an step id absent from `params` as "leave it untouched", not
    // "clear it") — and made an all-OPTIONAL step impossible to ever
    // clear at all, since its entry would always be dropped. `{}` for a
    // step reaches the backend as a real (empty) replacement, exactly
    // like `InstanceUpdateRequest.params`'s own "full replacement" model
    // expects.
    const params: Record<string, Record<string, string>> = {};
    for (const [stepId, values] of Object.entries(fieldValues)) {
      params[stepId] = Object.fromEntries(
        Object.entries(values).filter(([, v]) => v.trim() !== "")
      );
    }
    onSubmit({
      params,
      scheduleStepId: scheduledTriggerStep?.id ?? null,
      schedule:
        scheduledTriggerStep && !intervalOnly && schedule.cron.trim()
          ? {
              cron: schedule.cron.trim(),
              timezone: schedule.timezone,
              ...(schedule.jitterSeconds ? { jitter_seconds: schedule.jitterSeconds } : {}),
            }
          : null,
    });
  }

  return (
    <form
      onSubmit={handleSubmit}
      style={{ display: "flex", flexDirection: "column", gap: 16 }}
      data-testid="automation-params-form"
    >
      {scheduledTriggerStep && !intervalOnly && (
        <ScheduleEditor
          value={schedule}
          onChange={setSchedule}
          previewSchedule={previewSchedule}
          onValidityChange={setScheduleOk}
        />
      )}
      {scheduledTriggerStep && intervalOnly && (
        <div style={{ fontSize: 12, color: "var(--color-text-secondary)" }}>
          This automation repeats {describeInterval(Number(existingInterval))}.
        </div>
      )}
      {configurableSteps.map((step) => {
        const keys = paramProperties(step, blockById);
        if (keys.length === 0) return null;
        const block = blockById.get(step.block_id);
        return (
          <div
            key={step.id}
            style={{ display: "flex", flexDirection: "column", gap: 8 }}
            data-testid={`automation-params-step-${step.id}`}
          >
            <div style={{ fontSize: 12, color: "var(--color-text-primary)" }}>
              {block?.display_name ?? step.role}
            </div>
            {keys.map((key) => (
              <div key={key}>
                <label style={labelStyle} htmlFor={`automation-params-${step.id}-${key}`}>
                  {key}
                </label>
                <input
                  id={`automation-params-${step.id}-${key}`}
                  className="chat-field"
                  style={fieldStyle}
                  value={fieldValues[step.id]?.[key] ?? ""}
                  onChange={(e) => handleFieldChange(step.id, key, e.target.value)}
                />
              </div>
            ))}
          </div>
        );
      })}
      {error && (
        <div style={{ fontSize: 12, color: "var(--color-error)" }} role="alert">
          {error}
        </div>
      )}
      <div style={{ display: "flex", gap: 8 }}>
        <button
          type="submit"
          disabled={submitting || !scheduleOk}
          style={chatButtonStyle("primary", { small: true, disabled: submitting || !scheduleOk })}
        >
          {submitting ? "Saving…" : submitLabel}
        </button>
        <button
          type="button"
          onClick={onCancel}
          disabled={submitting}
          style={chatButtonStyle("ghost", { small: true })}
        >
          Cancel
        </button>
      </div>
    </form>
  );
}
