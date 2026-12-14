import type { AutomationBlockOut, AutomationOut, AutomationStepOut } from "@collhive/types";
import {
  computeLoopCap,
  deriveCardSubtitle,
  isPersonalSkillStep,
  isStepWriteBlocked,
  personalStepTitle,
} from "../automationBoardLogic";
import AutomationBoardCard from "./AutomationBoardCard";
import AutomationBoardConditionCard from "./AutomationBoardConditionCard";
import AutomationBoardLoopCard from "./AutomationBoardLoopCard";

interface Props {
  step: AutomationStepOut;
  automation: AutomationOut;
  paths: NonNullable<AutomationOut["paths"]>;
  block: AutomationBlockOut | undefined;
  isSelected: boolean;
  pathColor: string | null;
  /** True when the last failed save's validation issues named this step (`step_id` card pinning). */
  hasIssue?: boolean;
  /** The standing problem's text for this step, shown as the issue marker's name. */
  issueLabel?: string;
  /** Personal skill id -> display name, for a personal-skill step's title. */
  personalSkillNames?: ReadonlyMap<string, string>;
  /** True when the client-side draft-validation pass found no live inbound path from a trigger. */
  unreachable?: boolean;
  onSelect: () => void;
}

/**
 * Dispatches a single step to the right card component by role —
 * condition and for_each get bespoke bodies (`AutomationBoardConditionCard`
 * / `AutomationBoardLoopCard`); everything else gets the generic card
 * (`AutomationBoardCard`) with the rule-table subtitle
 * (`deriveCardSubtitle`).
 */
export default function AutomationBoardStepCard({
  step,
  automation,
  paths,
  block,
  isSelected,
  pathColor,
  hasIssue = false,
  issueLabel,
  personalSkillNames,
  unreachable = false,
  onSelect,
}: Props) {
  const isInLoop = Boolean(step.container_step_id);
  const isBlocked = isStepWriteBlocked(step);
  const blockedTools = step.blocked_write_tools ?? [];
  // Live personal skill only: a broken step (skill deleted) has no tools and
  // no skill to mark.
  const personal = Boolean(step.personal_skill_id);
  const title =
    personalStepTitle(step, personalSkillNames) ?? block?.display_name ?? `${step.role} step`;

  if (step.role === "condition") {
    const params = (step.params ?? {}) as {
      left_ref?: string;
      operator?: string;
      right?: string;
    };
    const expression = [params.left_ref, params.operator, params.right]
      .filter((v) => v !== undefined && v !== null && v !== "")
      .join(" ");
    const outcomes = paths.filter((p) => p.condition_step_id === step.id);
    return (
      <AutomationBoardConditionCard
        title={title}
        expression={expression}
        outcomes={outcomes}
        isSelected={isSelected}
        pathColor={pathColor}
        isInLoop={isInLoop}
        isBlocked={isBlocked}
        blockedTools={blockedTools}
        hasIssue={hasIssue}
        unreachable={unreachable}
        onSelect={onSelect}
      />
    );
  }

  if (step.role === "for_each") {
    const params = (step.params ?? {}) as { list_ref?: string; item_cap?: number };
    const maxItems = computeLoopCap(params.item_cap);
    return (
      <AutomationBoardLoopCard
        title={title}
        listRef={params.list_ref ?? ""}
        maxItems={maxItems}
        isSelected={isSelected}
        pathColor={pathColor}
        isBlocked={isBlocked}
        blockedTools={blockedTools}
        hasIssue={hasIssue}
        unreachable={unreachable}
        onSelect={onSelect}
      />
    );
  }

  return (
    <AutomationBoardCard
      title={title}
      subtitle={
        deriveCardSubtitle(step, block, automation) ||
        (isPersonalSkillStep(step) ? "your skill" : "")
      }
      personal={personal}
      issueLabel={issueLabel}
      isSelected={isSelected}
      pathColor={pathColor}
      isInLoop={isInLoop}
      isBlocked={isBlocked}
      blockedTools={blockedTools}
      hasIssue={hasIssue}
      unreachable={unreachable}
      onSelect={onSelect}
    />
  );
}
