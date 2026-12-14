import { useEffect, useId, useRef, useState } from "react";
import {
  DEFAULT_TIME,
  type PresetKind,
  parseCronToPreset,
  presetToCron,
  type SchedulePreset,
  switchPresetKind,
  WEEK_DAYS,
  WEEKDAYS,
  WEEKENDS,
} from "../scheduleCron";
import { type ScheduleEditorTone, scheduleEditorStyles } from "../scheduleEditorStyles";
import { listTimeZones, viewerTimeZone } from "../scheduleFormat";
import { type SchedulePreviewFn, useSchedulePreview } from "../useSchedulePreview";
import SchedulePreviewList from "./SchedulePreviewList";

/** What the editor reads and writes. `intervalSeconds` is only used where `allowInterval` is on. */
export interface ScheduleEditorValue {
  cron: string;
  timezone: string;
  intervalSeconds: number | null;
  /** A cron schedule's random spread, in seconds: each run lands up to this long after the cron time. */
  jitterSeconds?: number | null;
}

/**
 * The timezone a schedule is read in: its own when it has one, UTC for a saved
 * cron with none (what the scheduler does), and the viewer's zone for a NEW
 * schedule.
 */
export function defaultScheduleTimezone(cron: string, timezone: string | undefined): string {
  if (timezone) return timezone;
  return cron.trim() ? "UTC" : viewerTimeZone();
}

type Mode = PresetKind | "interval";

const MODE_LABEL: Record<Mode, string> = {
  daily: "Daily",
  weekly: "Weekly",
  monthly: "Monthly",
  custom: "Custom (cron)",
  interval: "Every N minutes or hours",
};

const MIN_INTERVAL_SECONDS = 60;
/** The backend's bounds for `jitter_seconds`; the preview gives the rest (the gap rule). */
const MIN_SPREAD_SECONDS = 60;
const MAX_SPREAD_SECONDS = 43200;

interface Props {
  value: ScheduleEditorValue;
  onChange: (value: ScheduleEditorValue) => void;
  /** The backend's preview (`client.previewSchedule`). Without it no preview is shown and nothing blocks. */
  previewSchedule?: SchedulePreviewFn;
  /** Offer the "every N minutes or hours" mode - only on a surface that already edited `interval_seconds`. */
  allowInterval?: boolean;
  tone?: ScheduleEditorTone;
  disabled?: boolean;
  /** A server-side message for this schedule (a pinned 422), shown under the fields. */
  externalError?: string;
  /** False while the schedule cannot be saved: invalid, or its preview has not come back valid yet. */
  onValidityChange?: (ok: boolean, invalid: boolean) => void;
}

function initialPreset(value: ScheduleEditorValue): SchedulePreset {
  return value.cron.trim() ? parseCronToPreset(value.cron) : { kind: "daily", time: DEFAULT_TIME };
}

function intervalParts(seconds: number | null): { amount: string; unit: 60 | 3600 } {
  if (seconds && seconds % 3600 === 0) return { amount: String(seconds / 3600), unit: 3600 };
  return { amount: seconds ? String(Math.round(seconds / 60)) : "15", unit: 60 };
}

/** The editor's value, with `jitterSeconds` present only when a spread is set. */
function withSpread(value: ScheduleEditorValue, jitter: number | null): ScheduleEditorValue {
  return jitter ? { ...value, jitterSeconds: jitter } : value;
}

/**
 * The spread inputs. `exact` is the stored value in seconds until the person edits
 * the amount or the unit: a value that is not whole minutes (90 s, set through the
 * chat tool or the API) is shown rounded to minutes but written back unchanged.
 */
interface Spread {
  amount: string;
  unit: 60 | 3600;
  exact: number | null;
}

function spreadParts(seconds: number | null | undefined): Spread {
  if (!seconds) return { amount: "2", unit: 3600, exact: null };
  if (seconds % 3600 === 0) return { amount: String(seconds / 3600), unit: 3600, exact: seconds };
  if (seconds % 60 === 0) return { amount: String(seconds / 60), unit: 60, exact: seconds };
  return { amount: String(Math.max(1, Math.round(seconds / 60))), unit: 60, exact: seconds };
}

function spreadSecondsOf(spread: Spread): number {
  return spread.exact ?? Math.round(Number(spread.amount) * spread.unit);
}

/**
 * The schedule editor: Daily / Weekly / Monthly / Custom (and
 * where the surface had it, every N minutes), always saved as a 5-field cron
 * plus a timezone, with the backend's summary and next 3 runs as live preview.
 * A saved schedule re-opens on its matching preset.
 */
export default function ScheduleEditor({
  value,
  onChange,
  previewSchedule,
  allowInterval = false,
  tone = "chat",
  disabled = false,
  externalError,
  onValidityChange,
}: Props) {
  const styles = scheduleEditorStyles(tone);
  const id = useId();
  const [mode, setMode] = useState<Mode>(() =>
    allowInterval && value.intervalSeconds ? "interval" : initialPreset(value).kind
  );
  const [preset, setPreset] = useState<SchedulePreset>(() => initialPreset(value));
  const [timezone, setTimezone] = useState(() =>
    defaultScheduleTimezone(value.cron, value.timezone)
  );
  const [interval, setInterval_] = useState(() => intervalParts(value.intervalSeconds));
  const [spreadOn, setSpreadOn] = useState(() => !!value.jitterSeconds);
  const [spread, setSpread] = useState(() => spreadParts(value.jitterSeconds));

  const intervalSeconds = Math.round(Number(interval.amount) * interval.unit);
  const intervalOk = Number.isFinite(intervalSeconds) && intervalSeconds >= MIN_INTERVAL_SECONDS;
  const spreadSeconds = spreadSecondsOf(spread);
  const spreadOk =
    Number.isFinite(spreadSeconds) &&
    spreadSeconds >= MIN_SPREAD_SECONDS &&
    spreadSeconds <= MAX_SPREAD_SECONDS;
  // What is emitted: the spread only on a cron mode, only while its box is ticked.
  const currentSpread = spreadOn && spreadOk ? spreadSeconds : null;
  const jitter = mode !== "interval" ? currentSpread : null;
  const cron = mode === "interval" ? "" : presetToCron(preset);
  // What is previewed is exactly what is emitted: a blank zone is UTC in both.
  const zone = timezone.trim() || "UTC";
  const preview = useSchedulePreview(previewSchedule, cron, zone, mode !== "interval", jitter);
  const timeMissing =
    mode !== "interval" && mode !== "custom" && preset.kind !== "custom" && !preset.time;
  const dayMissing =
    mode === "monthly" &&
    preset.kind === "monthly" &&
    !(Number.isInteger(preset.day) && preset.day >= 1 && preset.day <= 31);
  const previewError = preview.status === "invalid" ? preview.error : null;
  const errorId = `${id}-err`;
  const timeErrorId = `${id}-time-err`;
  const dayErrorId = `${id}-dom-err`;
  const describedBy = previewError || externalError ? errorId : undefined;

  const spreadBad = mode !== "interval" && spreadOn && !spreadOk;
  const ok =
    mode === "interval"
      ? intervalOk
      : cron !== "" &&
        !spreadBad &&
        (!previewSchedule || preview.status === "valid" || preview.status === "failed");

  const onValidityRef = useRef(onValidityChange);
  onValidityRef.current = onValidityChange;
  // `invalid` is a DEFINITE verdict (a blank field, the backend's refusal); a
  // preview still in flight is not ok but not invalid either.
  const invalid =
    mode === "interval" ? !intervalOk : cron === "" || spreadBad || preview.status === "invalid";
  useEffect(() => {
    onValidityRef.current?.(ok, invalid);
  }, [ok, invalid]);

  // A schedule that has nothing yet starts as Daily 09:00 in the default zone,
  // written out so what the editor shows is what gets saved.
  const seeded = useRef(false);
  // biome-ignore lint/correctness/useExhaustiveDependencies: mount-only seed of an empty schedule.
  useEffect(() => {
    if (seeded.current) return;
    seeded.current = true;
    if (!value.cron.trim() && !(allowInterval && value.intervalSeconds)) {
      onChange({ cron: presetToCron(preset), timezone: zone, intervalSeconds: null });
    }
  }, []);

  function emitPreset(next: SchedulePreset) {
    setPreset(next);
    onChange(
      withSpread(
        { cron: presetToCron(next), timezone: zone, intervalSeconds: null },
        // from the editor's own state, not the render's mode-gated `jitter`: this also
        // runs on the way from "every N" back to a cron mode
        currentSpread
      )
    );
  }

  function emitSpread(on: boolean, next: Spread) {
    setSpreadOn(on);
    setSpread(next);
    const seconds = spreadSecondsOf(next);
    const usable = Number.isFinite(seconds) && seconds >= MIN_SPREAD_SECONDS;
    onChange(
      withSpread(
        { cron: presetToCron(preset), timezone: zone, intervalSeconds: null },
        on && usable ? seconds : null
      )
    );
  }

  function emitInterval(next: { amount: string; unit: 60 | 3600 }) {
    setInterval_(next);
    const seconds = Math.round(Number(next.amount) * next.unit);
    onChange({
      cron: "",
      timezone: "",
      intervalSeconds: Number.isFinite(seconds) && seconds > 0 ? seconds : null,
    });
  }

  function handleModeChange(next: Mode) {
    setMode(next);
    if (next === "interval") {
      emitInterval(interval);
    } else {
      emitPreset(switchPresetKind(preset, next));
    }
  }

  function handleTimezone(next: string) {
    setTimezone(next);
    if (mode !== "interval") {
      onChange(
        withSpread(
          { cron: presetToCron(preset), timezone: next.trim() || "UTC", intervalSeconds: null },
          jitter
        )
      );
    }
  }

  function toggleDay(day: number) {
    if (preset.kind !== "weekly") return;
    const days = preset.days.includes(day)
      ? preset.days.filter((d) => d !== day)
      : [...preset.days, day];
    emitPreset({ ...preset, days });
  }

  const sameDays = (a: number[], b: number[]) =>
    a.length === b.length && [...a].sort().join() === [...b].sort().join();

  const timeField = (kind: "daily" | "weekly" | "monthly") =>
    preset.kind === kind && (
      <div>
        <label style={styles.label} htmlFor={`${id}-time`}>
          Time
        </label>
        <input
          id={`${id}-time`}
          type="time"
          className={styles.fieldClass}
          style={{ ...styles.field, maxWidth: 160 }}
          value={preset.time}
          disabled={disabled}
          aria-invalid={timeMissing || undefined}
          aria-describedby={timeMissing ? timeErrorId : undefined}
          onChange={(e) => emitPreset({ ...preset, time: e.target.value })}
        />
        {timeMissing && (
          <div id={timeErrorId} style={styles.error} role="alert">
            Pick a time.
          </div>
        )}
      </div>
    );

  const zones = listTimeZones([timezone]);

  return (
    <div
      style={{ display: "flex", flexDirection: "column", gap: 12 }}
      data-testid="schedule-editor"
    >
      <div>
        <label style={styles.label} htmlFor={`${id}-mode`}>
          Repeat
        </label>
        <select
          id={`${id}-mode`}
          className={styles.fieldClass}
          style={{ ...styles.field, maxWidth: 260 }}
          value={mode}
          disabled={disabled}
          onChange={(e) => handleModeChange(e.target.value as Mode)}
        >
          {(
            [
              "daily",
              "weekly",
              "monthly",
              "custom",
              ...(allowInterval ? ["interval"] : []),
            ] as Mode[]
          ).map((m) => (
            <option key={m} value={m}>
              {MODE_LABEL[m]}
            </option>
          ))}
        </select>
      </div>

      {preset.kind === "weekly" && mode === "weekly" && (
        <fieldset
          style={{ border: 0, margin: 0, padding: 0 }}
          aria-describedby={preset.days.length === 0 ? `${id}-days-err` : undefined}
        >
          <legend style={styles.label}>Days</legend>
          <div style={{ display: "flex", flexWrap: "wrap", gap: 6 }}>
            {WEEK_DAYS.map((d) => (
              <button
                key={d.cron}
                type="button"
                aria-pressed={preset.days.includes(d.cron)}
                aria-label={d.long}
                disabled={disabled}
                style={styles.chip(preset.days.includes(d.cron))}
                onClick={() => toggleDay(d.cron)}
              >
                {d.short}
              </button>
            ))}
          </div>
          <div style={{ display: "flex", gap: 6, marginTop: 6 }}>
            <button
              type="button"
              aria-pressed={sameDays(preset.days, WEEKDAYS)}
              disabled={disabled}
              style={styles.shortcut}
              onClick={() => emitPreset({ ...preset, days: [...WEEKDAYS] })}
            >
              Weekdays
            </button>
            <button
              type="button"
              aria-pressed={sameDays(preset.days, WEEKENDS)}
              disabled={disabled}
              style={styles.shortcut}
              onClick={() => emitPreset({ ...preset, days: [...WEEKENDS] })}
            >
              Weekends
            </button>
          </div>
        </fieldset>
      )}

      {preset.kind === "monthly" && mode === "monthly" && (
        <div>
          <label style={styles.label} htmlFor={`${id}-dom`}>
            Day of the month
          </label>
          <input
            id={`${id}-dom`}
            type="number"
            min={1}
            max={31}
            className={styles.fieldClass}
            style={{ ...styles.field, maxWidth: 120 }}
            value={preset.day > 0 ? preset.day : ""}
            disabled={disabled}
            aria-invalid={dayMissing || undefined}
            aria-describedby={dayMissing ? dayErrorId : undefined}
            onChange={(e) => emitPreset({ ...preset, day: Number(e.target.value) })}
          />
          <div style={{ ...styles.hint, marginTop: 4 }}>
            Months without that day are skipped (day 31 does not run in April).
          </div>
          {dayMissing && (
            <div id={dayErrorId} style={styles.error} role="alert">
              Enter a day of the month from 1 to 31.
            </div>
          )}
        </div>
      )}

      {mode !== "custom" && mode !== "interval" && timeField(mode)}

      {mode === "custom" && preset.kind === "custom" && (
        <div>
          <label style={styles.label} htmlFor={`${id}-cron`}>
            Cron expression
          </label>
          <input
            id={`${id}-cron`}
            className={styles.fieldClass}
            style={styles.field}
            value={preset.cron}
            disabled={disabled}
            placeholder="0 9 * * 1-5"
            spellCheck={false}
            aria-invalid={previewError ? true : undefined}
            aria-describedby={describedBy}
            onChange={(e) => emitPreset({ kind: "custom", cron: e.target.value })}
          />
          <div style={{ ...styles.hint, marginTop: 4 }}>
            Five fields: minute, hour, day of month, month, day of week.
          </div>
        </div>
      )}

      {mode === "interval" && (
        <div>
          <label style={styles.label} htmlFor={`${id}-every`}>
            Every
          </label>
          <div style={{ display: "flex", gap: 8 }}>
            <input
              id={`${id}-every`}
              type="number"
              min={1}
              className={styles.fieldClass}
              style={{ ...styles.field, maxWidth: 100 }}
              value={interval.amount}
              disabled={disabled}
              aria-invalid={!intervalOk || undefined}
              aria-describedby={intervalOk ? undefined : `${id}-every-err`}
              onChange={(e) => emitInterval({ ...interval, amount: e.target.value })}
            />
            <label htmlFor={`${id}-unit`} style={{ ...styles.hint, alignSelf: "center" }}>
              Unit
            </label>
            <select
              id={`${id}-unit`}
              className={styles.fieldClass}
              style={{ ...styles.field, maxWidth: 140 }}
              value={interval.unit}
              disabled={disabled}
              onChange={(e) =>
                emitInterval({ ...interval, unit: Number(e.target.value) === 3600 ? 3600 : 60 })
              }
            >
              <option value={60}>minutes</option>
              <option value={3600}>hours</option>
            </select>
          </div>
          <div style={{ ...styles.hint, marginTop: 4 }}>
            Counted from the end of the previous run. At least 1 minute.
          </div>
          {!intervalOk && (
            <div id={`${id}-every-err`} style={styles.error} role="alert">
              The interval must be at least 1 minute.
            </div>
          )}
        </div>
      )}

      {mode !== "interval" && (
        <div>
          <label style={styles.label} htmlFor={`${id}-tz`}>
            Timezone
          </label>
          <input
            id={`${id}-tz`}
            list={`${id}-tz-list`}
            className={styles.fieldClass}
            style={styles.field}
            value={timezone}
            disabled={disabled}
            spellCheck={false}
            autoComplete="off"
            aria-invalid={previewError ? true : undefined}
            aria-describedby={describedBy}
            onChange={(e) => handleTimezone(e.target.value)}
          />
          <datalist id={`${id}-tz-list`}>
            {zones.map((z) => (
              <option key={z} value={z} />
            ))}
          </datalist>
        </div>
      )}

      {mode !== "interval" && (
        <div>
          <label
            style={{ ...styles.text, display: "flex", alignItems: "center", gap: 8 }}
            htmlFor={`${id}-spread-on`}
          >
            <input
              id={`${id}-spread-on`}
              type="checkbox"
              checked={spreadOn}
              disabled={disabled}
              onChange={(e) => emitSpread(e.target.checked, spread)}
            />
            Run at a random time in a window
          </label>
          {spreadOn && (
            <div style={{ marginTop: 8 }}>
              <div style={{ display: "flex", gap: 8, alignItems: "center", flexWrap: "wrap" }}>
                <label style={styles.hint} htmlFor={`${id}-spread-amount`}>
                  Up to
                </label>
                <input
                  id={`${id}-spread-amount`}
                  type="number"
                  min={1}
                  className={styles.fieldClass}
                  style={{ ...styles.field, maxWidth: 100 }}
                  value={spread.amount}
                  disabled={disabled}
                  aria-invalid={!spreadOk || undefined}
                  aria-describedby={spreadOk ? undefined : `${id}-spread-err`}
                  onChange={(e) =>
                    emitSpread(true, { ...spread, amount: e.target.value, exact: null })
                  }
                />
                <label style={styles.hint} htmlFor={`${id}-spread-unit`}>
                  Unit
                </label>
                <select
                  id={`${id}-spread-unit`}
                  className={styles.fieldClass}
                  style={{ ...styles.field, maxWidth: 140 }}
                  value={spread.unit}
                  disabled={disabled}
                  onChange={(e) =>
                    emitSpread(true, {
                      ...spread,
                      unit: Number(e.target.value) === 3600 ? 3600 : 60,
                      exact: null,
                    })
                  }
                >
                  <option value={60}>minutes</option>
                  <option value={3600}>hours</option>
                </select>
                <span style={styles.hint}>after the time above</span>
              </div>
              <div style={{ ...styles.hint, marginTop: 4 }}>
                Each run picks a fresh random time in the window, so it does not land on the same
                clock time every day.
              </div>
              {!spreadOk && (
                <div id={`${id}-spread-err`} style={styles.error} role="alert">
                  The window must be from 1 minute to 12 hours.
                </div>
              )}
            </div>
          )}
        </div>
      )}
      {mode !== "interval" && preset.kind === "weekly" && preset.days.length === 0 && (
        <div id={`${id}-days-err`} style={styles.error} role="alert">
          Pick at least one day.
        </div>
      )}
      {externalError && (
        <div id={previewError ? undefined : errorId} style={styles.error} role="alert">
          {externalError}
        </div>
      )}
      {mode !== "interval" && (preview.status === "invalid" || preview.status === "failed") && (
        <div
          id={preview.status === "invalid" ? errorId : undefined}
          style={preview.status === "invalid" ? styles.error : styles.hint}
          role={preview.status === "invalid" ? "alert" : undefined}
          data-testid="schedule-error"
        >
          {preview.error}
        </div>
      )}
      {mode !== "interval" && (
        <SchedulePreviewList preview={preview} timezone={zone} styles={styles} />
      )}
    </div>
  );
}
