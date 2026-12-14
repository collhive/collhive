import type { ScheduleEditorStyles } from "../scheduleEditorStyles";
import { formatNextRun, formatWindow } from "../scheduleFormat";
import type { SchedulePreviewState } from "../useSchedulePreview";

interface Props {
  preview: SchedulePreviewState;
  timezone: string;
  styles: ScheduleEditorStyles;
}

/**
 * The backend's own words for a schedule: its summary and next 3 runs, the
 * runs shown in the viewer's local time (and in the schedule's zone when that
 * is a different one). Never computes either itself. With a
 * spread it lists windows instead, never a time.
 */
export default function SchedulePreviewList({ preview, timezone, styles }: Props) {
  if (preview.status !== "pending" && preview.status !== "valid") return null;
  return (
    <div style={styles.previewBox} aria-live="polite" data-testid="schedule-preview">
      {preview.status === "pending" && <span style={styles.hint}>Checking schedule…</span>}
      {preview.status === "valid" && (
        <>
          <span style={{ ...styles.text, fontWeight: 600 }} data-testid="schedule-preview-summary">
            {preview.summary}
          </span>
          {preview.windows.some((w) => w.windowEnd) && (
            <>
              <span style={styles.hint}>
                Next windows - each run happens at a random time inside its window
              </span>
              <ul
                style={{
                  margin: 0,
                  paddingLeft: 18,
                  display: "flex",
                  flexDirection: "column",
                  gap: 2,
                }}
                data-testid="schedule-preview-windows"
              >
                {preview.windows.map((w) => (
                  <li key={w.start} style={styles.text}>
                    {w.windowEnd ? formatWindow(w.start, w.windowEnd, timezone) : w.start}
                  </li>
                ))}
              </ul>
            </>
          )}
          {preview.nextRuns.length > 0 && !preview.windows.some((w) => w.windowEnd) && (
            <>
              <span style={styles.hint}>Next runs, in your local time</span>
              <ul
                style={{
                  margin: 0,
                  paddingLeft: 18,
                  display: "flex",
                  flexDirection: "column",
                  gap: 2,
                }}
                data-testid="schedule-preview-runs"
              >
                {preview.nextRuns.map((iso) => {
                  const run = formatNextRun(iso, timezone);
                  return (
                    <li key={iso} style={styles.text}>
                      {run.local}
                      {run.inScheduleZone && (
                        <span style={styles.hint}>{` · ${run.inScheduleZone}`}</span>
                      )}
                    </li>
                  );
                })}
              </ul>
            </>
          )}
        </>
      )}
    </div>
  );
}
