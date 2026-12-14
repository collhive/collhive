import type { AutomationOut } from "@collhive/types";
import { useState } from "react";
import { PERSONAL_SKILL_DELETED_MESSAGE } from "../automationBoardLogic";
import { chatButtonStyle } from "../chatControlStyles";
import { spreadSuffix } from "../scheduleFormat";
import AutomationNameEditor from "./AutomationNameEditor";
import AutomationStatusBadge from "./AutomationStatusBadge";
import CopyButton from "./CopyButton";

interface Props {
  automation: AutomationOut;
  onToggle: (id: string, enabled: boolean) => Promise<void>;
  toggling: boolean;
  confirming: boolean;
  onConfirmDelete: (id: string) => void;
  onCancelDelete: () => void;
  onConfirmDeleteFinal: (id: string) => void;
  deleting: boolean;
  /** Trigger an immediate run, bypassing the schedule. */
  onRun: (id: string) => void;
  /** True while this automation's "Run now" request is in flight. */
  running: boolean;
  /**
   * Resume an automation stuck in status='error' — restores the schedule and
   * clears the error in one action (Part C). Omit to render the
   * row without a Resume button (e.g. a read-only context).
   */
  onResume?: (id: string) => void;
  /** True while this automation's "Resume" request is in flight. */
  resuming?: boolean;
  /**
   * Rotate this webhook automation's secret (rotation slice).
   * Only rendered when `automation.webhooks[0]` is present (the signal that
   * this automation is webhook-triggered) AND this prop is provided. Goes
   * through the same confirm-then-commit pattern as Delete — rotation is a
   * hard cutover (the old secret dies immediately), so a mis-click must not
   * be able to invalidate a live secret.
   */
  onConfirmRotate?: (id: string) => void;
  onCancelRotate?: () => void;
  onConfirmRotateFinal?: (id: string) => void;
  /** True while this row is in the rotate-confirm step. */
  confirmingRotate?: boolean;
  /** True while this automation's rotate request is in flight. */
  rotating?: boolean;
  /**
   * Open this automation in the full composer shell. Omit to
   * render the row without an Open affordance (e.g. the row is already
   * being rendered inside the opened shell itself).
   */
  onOpen?: (id: string) => void;
  /**
   * Rename this automation. Rejects when the server refuses (a
   * name another automation already has, too long, transport), which the
   * inline editor shows. Omit to render the row without a Rename affordance.
   */
  onRename?: (id: string, name: string) => Promise<void>;
}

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
 * Formats *nextRunAt* as "Next run: 14 Jul 08:00" in the viewer's local time,
 * built by hand (not `toLocale*String`) so the day-month order and 24-hour
 * clock stay consistent across every locale/environment — mirrors
 * RunDivider.tsx's date formatting. NULL means the scheduler will never pick
 * this automation up (a useful signal for an errored/disabled automation).
 */
function formatNextRun(nextRunAt: string | null | undefined): string {
  if (!nextRunAt) return "Not scheduled";
  const d = new Date(nextRunAt);
  if (Number.isNaN(d.getTime())) return "Not scheduled";
  const datePart = `${pad2(d.getDate())} ${MONTH_ABBREVIATIONS[d.getMonth()]}`;
  const timePart = `${pad2(d.getHours())}:${pad2(d.getMinutes())}`;
  return `Next run: ${datePart} ${timePart}`;
}

/**
 * The scheduler cursor moved from `AutomationOut.next_run_at` (automation-
 * wide) to `AutomationStepOut.next_run_at` (per TRIGGER step): the graph model allows N triggers, so "next run" is now derived
 * as the EARLIEST non-null `next_run_at` among the automation's trigger
 * step(s). Today's automations still have exactly one trigger step, so this
 * is behaviourally identical to reading the old top-level field.
 */
function earliestTriggerNextRun(automation: AutomationOut): string | null {
  const dueTimes = (automation.steps ?? [])
    .filter((s) => s.role === "trigger")
    .map((s) => s.next_run_at)
    .filter((t): t is string => Boolean(t));
  if (dueTimes.length === 0) return null;
  return dueTimes.reduce((earliest, t) => (new Date(t) < new Date(earliest) ? t : earliest));
}

function formatSchedule(automation: AutomationOut): string {
  // Extract schedule from the automation's trigger step (role === "trigger")
  const triggerStep = automation.steps?.find((s) => s.role === "trigger");
  if (!triggerStep?.params) return "No schedule";

  const params = triggerStep.params as {
    cron?: string | null;
    timezone?: string | null;
    interval_seconds?: number | null;
    jitter_seconds?: number | null;
  };

  if (params.interval_seconds != null) {
    const mins = Math.round(params.interval_seconds / 60);
    return mins < 60 ? `Every ${mins} min` : `Every ${Math.round(mins / 60)} hr`;
  }
  if (triggerStep.schedule_summary) return triggerStep.schedule_summary;
  if (params.cron) {
    return `Cron ${params.cron} · ${params.timezone || "UTC"}${spreadSuffix(params.jitter_seconds)}`;
  }
  return "No schedule";
}

function formatLastRun(lastRunAt: string | null | undefined): string {
  if (!lastRunAt) return "Never run";
  const d = new Date(lastRunAt);
  if (Number.isNaN(d.getTime())) return "Unknown";
  return `Last run ${d.toLocaleDateString()}`;
}

export default function AutomationRow({
  automation,
  onToggle,
  toggling,
  confirming,
  onConfirmDelete,
  onCancelDelete,
  onConfirmDeleteFinal,
  deleting,
  onRun,
  running,
  onResume,
  resuming,
  onConfirmRotate,
  onCancelRotate,
  onConfirmRotateFinal,
  confirmingRotate,
  rotating,
  onOpen,
  onRename,
}: Props) {
  const [renaming, setRenaming] = useState(false);
  const scheduleSummary = formatSchedule(automation);
  const lastRunSummary = formatLastRun(automation.last_run_at);
  const nextRunSummary = formatNextRun(earliestTriggerNextRun(automation));
  // This compact list row shows only the
  // FIRST webhook credential (per-credential rows for every entry live on
  // the instance view, `AutomationInstanceScreen`'s `WebhookCredentialsSection`
  // — not duplicated here).
  const firstWebhookUrl = automation.webhooks?.[0]?.url ?? null;
  const isWebhookTriggered = Boolean(firstWebhookUrl);
  // An own automation whose persona the owner can no
  // longer reach is dormant — kept, not runnable, resumed only after the
  // persona is reachable again. The server refuses every run and resume
  // naming the persona; the row says so up front and disables them.
  const dormant = automation.persona_reachable === false;
  const dormantLabel = `Paused: can't reach ${automation.persona_name ?? "its persona"}`;

  return (
    <div
      style={{
        background: "color-mix(in srgb, var(--color-text-primary) 3%, transparent)",
        border: "1px solid var(--color-border-dark)",
        padding: 16,
        display: "flex",
        flexDirection: "column",
        gap: 8,
      }}
    >
      {/* Name + status badge */}
      <div
        style={{
          display: "flex",
          alignItems: "center",
          gap: 8,
          justifyContent: "space-between",
        }}
      >
        {renaming && onRename ? (
          <AutomationNameEditor
            initialName={automation.display_name}
            onSave={async (name) => {
              await onRename(automation.id, name);
              setRenaming(false);
            }}
            onCancel={() => setRenaming(false)}
          />
        ) : (
          <span
            style={{
              fontSize: 14,
              fontWeight: 500,
              color: "var(--color-text-primary)",
              flex: 1,
              minWidth: 0,
              overflow: "hidden",
              textOverflow: "ellipsis",
              whiteSpace: "nowrap",
            }}
          >
            {automation.display_name}
          </span>
        )}
        <AutomationStatusBadge status={automation.status} />
      </div>

      {/* Schedule summary + last run */}
      <div
        style={{
          display: "flex",
          gap: 12,
          fontSize: 11,
          fontFamily: "var(--font-mono)",
          color: "var(--color-text-secondary)",
        }}
      >
        <span>{scheduleSummary}</span>
        <span>·</span>
        <span>{lastRunSummary}</span>
        <span>·</span>
        <span>{nextRunSummary}</span>
      </div>

      {/* A step of this own automation has a tool its owner has not approved. */}
      {automation.needs_tool_approval === true && (
        <div
          data-testid="automation-needs-tool-approval"
          style={{ fontSize: 11, color: "var(--color-attention)" }}
        >
          Needs tool approval
        </div>
      )}

      {/* Webhook URL (read-only recovery affordance). Never the secret; just the opaque locator, which alone
          can't fire the automation. */}
      {isWebhookTriggered && (
        <div
          style={{
            display: "flex",
            alignItems: "center",
            gap: 4,
            fontSize: 11,
            fontFamily: "var(--font-mono)",
            color: "var(--color-text-secondary)",
          }}
        >
          <span
            style={{
              overflow: "hidden",
              textOverflow: "ellipsis",
              whiteSpace: "nowrap",
              minWidth: 0,
            }}
            title={firstWebhookUrl ?? undefined}
          >
            {firstWebhookUrl}
          </span>
          {firstWebhookUrl && (
            <CopyButton getText={() => firstWebhookUrl} title="Copy webhook URL" />
          )}
        </div>
      )}

      {dormant && (
        <div
          data-testid="automation-dormant-label"
          style={{
            fontSize: 11,
            color: "var(--color-attention)",
            fontFamily: "var(--font-mono)",
            lineHeight: 1.5,
          }}
        >
          {dormantLabel}
        </div>
      )}

      {/* A personal-skill step lost its skill */}
      {automation.broken_steps && (
        <div
          data-testid="automation-broken-steps"
          style={{
            fontSize: 11,
            color: "var(--color-error)",
            fontFamily: "var(--font-mono)",
            lineHeight: 1.5,
          }}
        >
          {PERSONAL_SKILL_DELETED_MESSAGE}
        </div>
      )}

      {/* paused_reconsent hint */}
      {automation.status === "paused_reconsent" && (
        <div
          style={{
            fontSize: 11,
            color: "var(--color-attention)",
            fontFamily: "var(--font-mono)",
            lineHeight: 1.5,
          }}
        >
          Reconnect your integration and re-enable this automation.
        </div>
      )}

      {/* Error detail (Part B) — why the automation stopped */}
      {automation.status === "error" && automation.last_error && (
        <div
          style={{
            fontSize: 11,
            color: "var(--color-error)",
            fontFamily: "var(--font-mono)",
            lineHeight: 1.5,
          }}
          title={automation.last_error}
        >
          {automation.last_error}
        </div>
      )}

      {/* Actions row */}
      {confirming ? (
        <div
          style={{
            display: "flex",
            alignItems: "center",
            gap: 8,
            marginTop: 4,
          }}
        >
          <span
            style={{
              fontSize: 11,
              color: "var(--color-text-secondary)",
              flex: 1,
            }}
          >
            Delete this automation?
          </span>
          <button
            type="button"
            onClick={onCancelDelete}
            style={chatButtonStyle("ghost", { small: true })}
          >
            Cancel
          </button>
          <button
            type="button"
            disabled={deleting}
            onClick={() => onConfirmDeleteFinal(automation.id)}
            style={chatButtonStyle("danger", { small: true, disabled: deleting })}
          >
            {deleting ? "Deleting…" : "Delete"}
          </button>
        </div>
      ) : confirmingRotate ? (
        <div
          style={{
            display: "flex",
            alignItems: "center",
            gap: 8,
            marginTop: 4,
          }}
        >
          <span
            style={{
              fontSize: 11,
              color: "var(--color-attention)",
              flex: 1,
            }}
          >
            Rotate secret? The current secret stops working immediately.
          </span>
          <button
            type="button"
            onClick={onCancelRotate}
            style={chatButtonStyle("ghost", { small: true })}
          >
            Cancel
          </button>
          <button
            type="button"
            disabled={rotating}
            onClick={() => onConfirmRotateFinal?.(automation.id)}
            style={{
              ...chatButtonStyle("ghost", { small: true, disabled: rotating }),
              color: "var(--color-attention)",
              borderColor: "color-mix(in srgb, var(--color-attention) 40%, transparent)",
            }}
          >
            {rotating ? "Rotating…" : "Rotate secret"}
          </button>
        </div>
      ) : (
        <div
          style={{
            display: "flex",
            alignItems: "center",
            justifyContent: "space-between",
            marginTop: 2,
          }}
        >
          {/* Enable/disable toggle */}
          <div
            style={{
              display: "flex",
              alignItems: "center",
              gap: 6,
              fontSize: 11,
              color: "var(--color-text-secondary)",
              fontFamily: "var(--font-mono)",
            }}
          >
            <button
              type="button"
              role="switch"
              aria-checked={automation.enabled}
              aria-label={automation.enabled ? "Disable automation" : "Enable automation"}
              disabled={toggling || (dormant && !automation.enabled)}
              title={dormant && !automation.enabled ? dormantLabel : undefined}
              onClick={() => void onToggle(automation.id, !automation.enabled)}
              style={{
                width: 28,
                height: 16,
                boxSizing: "border-box",
                background: automation.enabled
                  ? "var(--color-warm-authority)"
                  : "color-mix(in srgb, var(--color-text-primary) 10%, transparent)",
                position: "relative",
                cursor: toggling ? "default" : "pointer",
                transition: "background 0.2s",
                flexShrink: 0,
                border: automation.enabled
                  ? "1px solid transparent"
                  : "1px solid var(--color-border-dark)",
                padding: 0,
                opacity: toggling ? 0.6 : 1,
              }}
            >
              <div
                style={{
                  position: "absolute",
                  top: 1,
                  left: automation.enabled ? 13 : 1,
                  width: 12,
                  height: 12,
                  background: automation.enabled
                    ? "var(--color-on-accent)"
                    : "var(--color-text-secondary)",
                  transition: "left 0.2s",
                }}
              />
            </button>
            <span>{automation.enabled ? "Enabled" : "Disabled"}</span>
          </div>

          <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
            {/* Open in the full composer shell */}
            {onOpen && (
              <button
                type="button"
                onClick={() => onOpen(automation.id)}
                aria-label="Open automation"
                style={{
                  ...chatButtonStyle("ghost", { small: true }),
                  border: "1px solid transparent",
                  borderColor: "transparent",
                  color: "var(--color-accent-text)",
                }}
              >
                Open
              </button>
            )}

            {/* Resume button (Part C) — shown only when errored */}
            {automation.status === "error" && onResume && (
              <button
                type="button"
                disabled={resuming || dormant}
                title={dormant ? dormantLabel : undefined}
                onClick={() => onResume(automation.id)}
                aria-label="Resume automation"
                style={{
                  ...chatButtonStyle("ghost", { small: true, disabled: resuming }),
                  color: "var(--color-attention)",
                  borderColor: "color-mix(in srgb, var(--color-attention) 40%, transparent)",
                }}
              >
                {resuming ? "Resuming…" : "Resume"}
              </button>
            )}

            {/* Run now button */}
            <button
              type="button"
              disabled={running || dormant || Boolean(automation.broken_steps)}
              title={
                dormant
                  ? dormantLabel
                  : automation.broken_steps
                    ? PERSONAL_SKILL_DELETED_MESSAGE
                    : undefined
              }
              onClick={() => onRun(automation.id)}
              aria-label="Run automation now"
              style={chatButtonStyle("secondary", { small: true, disabled: running })}
            >
              {running ? "Running…" : "Run now"}
            </button>

            {/* Rotate secret button (rotation slice) — only for
                webhook-triggered automations, and only when the parent has
                wired up the confirm flow. */}
            {isWebhookTriggered && onConfirmRotate && (
              <button
                type="button"
                onClick={() => onConfirmRotate(automation.id)}
                aria-label="Rotate webhook secret"
                style={chatButtonStyle("secondary", { small: true })}
              >
                Rotate secret
              </button>
            )}

            {/* Rename: the inline editor above */}
            {onRename && (
              <button
                type="button"
                onClick={() => setRenaming(true)}
                aria-label="Rename automation"
                style={chatButtonStyle("secondary", { small: true })}
              >
                Rename
              </button>
            )}

            {/* Delete button */}
            <button
              type="button"
              onClick={() => onConfirmDelete(automation.id)}
              aria-label="Delete automation"
              style={chatButtonStyle("secondary", { small: true })}
            >
              Delete
            </button>
          </div>
        </div>
      )}
    </div>
  );
}
