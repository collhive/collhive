/**
 * Divider drawn between automation runs in a conversation.
 *
 * The run boundary IS the context boundary: a scheduled run always starts
 * with a clean context, and a follow-up the owner types picks up history
 * only from the most recent run boundary onward. This divider makes that
 * boundary visible — the user can see what the AI can see.
 */

const MONTH_ABBREVIATIONS = [
  "Jan",
  "Feb",
  "Mar",
  "Apr",
  "May",
  "Jun",
  "Jul",
  "Aug",
  "Sep",
  "Oct",
  "Nov",
  "Dec",
];

function pad2(n: number): string {
  return String(n).padStart(2, "0");
}

/**
 * Formats *createdAt* as "New run — 14 Jul 08:00" in the viewer's local time,
 * built by hand (not `toLocale*String`) so the day-month order and 24-hour
 * clock are consistent across every locale/environment rather than varying
 * with the host's default locale.
 */
function formatRunLabel(createdAt?: string): string {
  if (!createdAt) return "New run";
  const d = new Date(createdAt);
  if (Number.isNaN(d.getTime())) return "New run";
  const datePart = `${pad2(d.getDate())} ${MONTH_ABBREVIATIONS[d.getMonth()]}`;
  const timePart = `${pad2(d.getHours())}:${pad2(d.getMinutes())}`;
  return `New run — ${datePart} ${timePart}`;
}

interface Props {
  /** ISO-8601 timestamp of the run's first message. */
  createdAt?: string;
  /**
   * Shown as a "Branch" affordance on the divider when supplied.
   * Copies this run's messages into a new, ordinary conversation the caller
   * navigates to. Omit to render the divider with no branch action (e.g. if
   * the run id somehow isn't available).
   */
  onBranch?: () => void;
  /** True while the branch request is in flight — disables the button. */
  branching?: boolean;
}

export default function RunDivider({ createdAt, onBranch, branching }: Props) {
  const label = formatRunLabel(createdAt);
  return (
    <div
      data-testid="run-divider"
      style={{
        display: "flex",
        alignItems: "center",
        gap: 10,
        margin: "4px 0",
      }}
    >
      <hr
        aria-hidden
        style={{ flex: 1, height: 1, border: "none", background: "var(--color-border-dark)" }}
      />
      <span
        style={{
          fontSize: 10,
          fontFamily: "var(--font-mono)",
          letterSpacing: "0.06em",
          color: "var(--color-text-secondary)",
          textTransform: "uppercase",
          whiteSpace: "nowrap",
        }}
      >
        {label}
      </span>
      {onBranch && (
        <button
          type="button"
          onClick={onBranch}
          disabled={branching}
          title="Branch this run into a new conversation"
          style={{
            fontSize: 10,
            fontFamily: "var(--font-mono)",
            letterSpacing: "0.04em",
            color: "var(--color-text-secondary)",
            background: "none",
            border: "1px solid var(--color-border-dark)",
            height: 22,
            padding: "0 8px",
            cursor: branching ? "default" : "pointer",
            opacity: branching ? 0.6 : 1,
            whiteSpace: "nowrap",
          }}
        >
          {branching ? "Branching…" : "Branch"}
        </button>
      )}
      <hr
        aria-hidden
        style={{ flex: 1, height: 1, border: "none", background: "var(--color-border-dark)" }}
      />
    </div>
  );
}
