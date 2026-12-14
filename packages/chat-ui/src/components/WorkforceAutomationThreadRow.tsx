import type { ConversationActivity, EmployeePersonaHistoryRun } from "@collhive/types";
import { formatRunDateTime, runStatusColorToken } from "../runFormatting";
import ConversationActivityDot from "./ConversationActivityDot";

/**
 * One result thread (or a run that made none) under an automation on the
 * persona card: the last run's date and status - "✓", "failed",
 * "running" or "paused", plus "cut off" when steps were cut - and, for a
 * thread, the conversation's own activity dot. Clicking a thread opens it and
 * the row is shown selected while it is the open conversation, so a click never
 * looks like nothing happened; a run with no thread opens the automation's page
 * (the caller decides, via `onOpen`).
 */
interface Props {
  run: EmployeePersonaHistoryRun;
  /** True for a row that opens a conversation; false for a run without a thread. */
  hasThread: boolean;
  selected: boolean;
  activity?: ConversationActivity | null;
  onOpen: () => void;
}

function statusMark(status: string): { text: string; spoken: string } {
  if (status === "success") return { text: "✓", spoken: "succeeded" };
  if (status === "running") return { text: "running", spoken: "running" };
  if (status === "paused_reconsent") return { text: "paused", spoken: "paused" };
  return { text: "failed", spoken: "failed" };
}

export default function WorkforceAutomationThreadRow({
  run,
  hasThread,
  selected,
  activity,
  onOpen,
}: Props) {
  const when = formatRunDateTime(run.started_at, " · ");
  const mark = statusMark(run.status);
  const cutOff = (run.cut_off_steps ?? 0) > 0;
  const spoken = `${mark.spoken}${cutOff ? ", cut off" : ""}`;
  return (
    <button
      type="button"
      onClick={onOpen}
      aria-current={selected ? "true" : undefined}
      aria-label={
        hasThread
          ? `Open the thread of ${run.display_name} from ${when}, ${spoken}`
          : `Open ${run.display_name}, its run on ${when}, ${spoken}, left no thread`
      }
      data-testid={hasThread ? "automation-thread-row" : "automation-run-row"}
      data-selected={selected ? "true" : undefined}
      style={{
        display: "flex",
        alignItems: "center",
        gap: 8,
        width: "100%",
        minHeight: 20,
        padding: "0 4px 0 18px",
        background: selected
          ? "color-mix(in srgb, var(--color-warm-authority) 10%, transparent)"
          : "none",
        border: "none",
        borderLeft: selected ? "2px solid var(--color-warm-authority)" : "2px solid transparent",
        cursor: "pointer",
        textAlign: "left",
        fontFamily: "inherit",
        fontSize: 11,
        color: selected ? "var(--color-accent-text)" : "var(--color-text-primary)",
      }}
    >
      {activity != null ? (
        <ConversationActivityDot activity={activity} />
      ) : (
        <span
          aria-hidden="true"
          style={{
            width: 6,
            height: 6,
            background: runStatusColorToken(run.status),
            flexShrink: 0,
          }}
        />
      )}
      <span style={{ flex: 1, whiteSpace: "nowrap", overflow: "hidden", textOverflow: "ellipsis" }}>
        {when}
      </span>
      <span
        aria-hidden="true"
        style={{
          fontSize: 9.5,
          color: "var(--color-text-secondary)",
          fontFamily: "var(--font-mono)",
          flexShrink: 0,
        }}
      >
        {mark.text}
        {cutOff ? " · cut off" : ""}
      </span>
    </button>
  );
}
