/**
 * A personal-skill step reads as its skill's name ("Deleted
 * skill" once deleted) in every list that names steps — the container
 * select, the branch editor's chips and the feeds-into targets — from the
 * same source as the cards and the panel. Real components, no seams.
 */
import type { AutomationBlockOut, AutomationStepOut } from "@collhive/types";
import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { computeFeedsInto } from "../automationBoardLogic";
import AutomationBranchEditor from "./AutomationBranchEditor";
import AutomationContainerSelect from "./AutomationContainerSelect";

const generic = { id: "generic", display_name: "Your skill" } as AutomationBlockOut;
const blockById = new Map([["generic", generic]]);
const names = new Map([["skill-1", "Weekly recap"]]);

function step(id: string, extra: Partial<AutomationStepOut>): AutomationStepOut {
  return { id, block_id: "generic", role: "action", position: 0, params: {}, ...extra };
}

const live = step("live", { personal_skill_id: "skill-1" });
const gone = step("gone", { personal_skill_deleted: true });

describe("personal-skill step titles outside the cards", () => {
  it("the container select names a personal loop body's steps by skill", () => {
    render(
      <AutomationContainerSelect
        step={live}
        loopSteps={[{ ...live, id: "loop", role: "for_each" }, gone]}
        blockById={blockById}
        personalSkillNames={names}
        disabled={false}
        onSetContainer={() => {}}
        droppedEdges={null}
        steps={[live, gone]}
        onDismissNotice={() => {}}
      />
    );
    expect(screen.getByRole("option", { name: "Weekly recap" })).toBeTruthy();
    expect(screen.getByRole("option", { name: "Deleted skill" })).toBeTruthy();
  });

  it("the branch editor's chips use the skill's name", () => {
    render(
      <AutomationBranchEditor
        conditionStepId="cond"
        edges={[{ id: "e", from_step_id: "cond", to_step_id: "live", outcome_key: null }]}
        paths={[]}
        steps={[live]}
        blockById={blockById}
        personalSkillNames={names}
        disabled={false}
        onSetEdgeOutcome={() => {}}
      />
    );
    expect(screen.getByText("Weekly recap")).toBeTruthy();
    expect(screen.queryByText("Your skill")).toBeNull();
  });

  it("feeds-into targets use the skill's name, or 'Deleted skill'", () => {
    const edges = [
      { id: "1", from_step_id: "a", to_step_id: "live", outcome_key: null },
      { id: "2", from_step_id: "a", to_step_id: "gone", outcome_key: null },
    ];
    const targets = computeFeedsInto("a", [live, gone], edges, blockById, names);
    expect(targets.map((t) => t.title)).toEqual(["Weekly recap", "Deleted skill"]);
  });
});
