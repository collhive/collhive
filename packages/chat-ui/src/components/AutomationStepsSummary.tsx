import type { AutomationBlockOut, AutomationStepOut } from "@collhive/types";
import { PERSONAL_SKILL_DELETED_MESSAGE, personalStepTitle } from "../automationBoardLogic";
import { spreadSuffix } from "../scheduleFormat";
import PersonalSkillMarker from "./PersonalSkillMarker";

interface Props {
  steps: AutomationStepOut[];
  blockById: Map<string, AutomationBlockOut>;
  /** Personal skill id -> name, for personal-skill steps. */
  personalSkillNames?: ReadonlyMap<string, string>;
}

function describeStep(step: AutomationStepOut, block: AutomationBlockOut | undefined): string {
  if (!block) return step.role;
  if (block.kind === "trigger" && block.subtype === "scheduled") {
    const cron = step.params?.cron as string | undefined;
    const timezone = step.params?.timezone as string | undefined;
    const intervalSeconds = step.params?.interval_seconds as number | undefined;
    if (intervalSeconds) return `Scheduled · every ${intervalSeconds}s`;
    if (step.schedule_summary) return `Scheduled · ${step.schedule_summary}`;
    if (cron)
      return `Scheduled · cron ${cron} · ${timezone ?? "UTC"}${spreadSuffix(step.params?.jitter_seconds)}`;
    return "Scheduled";
  }
  if (block.kind === "trigger" && block.subtype === "webhook") return "Webhook trigger";
  if (block.kind === "delivery") return block.display_name;
  const focus = step.params?.focus as string | undefined;
  return focus ? `${block.display_name} · focus: ${focus}` : block.display_name;
}

/**
 * The read-only "Steps" list — a flat, per-role summary row (TRIGGER / AI STEP / DELIVERY),
 * matching the Board rendering
 * exactly (a bordered flat list, not the admin/private composer's
 * card-grid `AutomationBoard`). Deliberately a purpose-built read view
 * rather than `AutomationBoard` itself: that component's "+" add-block
 * affordances have no read-only mode today, and retrofitting one is out
 * of this change's scope — see this component's own module docstring for
 * the decision. `AutomationGraphComposer`/`AutomationBoard` stay the
 * EDIT surface (a private automation's "Edit" button opens the real
 * composer; a blueprint instance's params are edited inline via
 * `AutomationParamsForm`, never here).
 *
 * An AI-step "skill" pill is NOT rendered here: it needs to
 * know whether the step's source is `library_skill` vs. `free_prompt`,
 * which `AutomationBlockOut` (the user-facing `GET /api/automations/blocks`
 * shape) does not expose — only the admin-facing `BlockResponse` carries
 * `source`. Left as a scope gap rather than guessed at from an unreliable
 * proxy (`blocked_write_tools` is about the read-only ceiling, not
 * source) — see UX.md's as-built note.
 */
export default function AutomationStepsSummary({ steps, blockById, personalSkillNames }: Props) {
  const ordered = [...steps].sort((a, b) => a.position - b.position);
  return (
    <div
      data-testid="automation-steps-summary"
      style={{ border: "1px solid var(--color-border-dark)", overflow: "hidden" }}
    >
      {ordered.map((step, i) => {
        const block = blockById.get(step.block_id);
        return (
          <div
            key={step.id}
            style={{
              display: "flex",
              alignItems: "center",
              gap: 12,
              padding: "10px 14px",
              borderBottom: i < ordered.length - 1 ? "1px solid var(--color-border-dark)" : "none",
            }}
          >
            <span
              style={{
                width: 64,
                flexShrink: 0,
                fontSize: 10,
                fontFamily: "var(--font-mono)",
                letterSpacing: "0.08em",
                color: "var(--color-text-secondary)",
              }}
            >
              {step.role.toUpperCase().replace("_", " ")}
            </span>
            <span style={{ flex: 1, fontSize: 12, color: "var(--color-text-secondary)" }}>
              {step.personal_skill_deleted
                ? `${personalStepTitle(step, personalSkillNames)} · ${PERSONAL_SKILL_DELETED_MESSAGE}`
                : step.personal_skill_id
                  ? `${personalStepTitle(step, personalSkillNames)} · `
                  : describeStep(step, block)}
              {step.personal_skill_id && !step.personal_skill_deleted && <PersonalSkillMarker />}
            </span>
          </div>
        );
      })}
    </div>
  );
}
