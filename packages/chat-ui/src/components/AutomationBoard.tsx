import type { AutomationBlockOut, AutomationOut, AutomationStepOut } from "@collhive/types";
import { useEffect, useMemo } from "react";
import {
  BOARD_COLUMNS,
  type BoardColumnId,
  buildColumnCountLabel,
  computePathMembership,
  deriveBoardColumn,
  hasNoBranches,
} from "../automationBoardLogic";
import AutomationBoardColumn from "./AutomationBoardColumn";
import AutomationBoardStepCard from "./AutomationBoardStepCard";

interface Props {
  automation: AutomationOut;
  /** block_id -> block, merged across every kind the caller has fetched. */
  blockById: Map<string, AutomationBlockOut>;
  selectedStepId: string | null;
  onSelectStep: (id: string | null) => void;
  /**
   * Which column's "+" opened the block picker, or null if
   * the picker is closed. Optional (defaults to inert) so an existing
   * caller/test that only cares about render + select — not the picker —
   * doesn't have to thread these through.
   */
  armedColumn?: BoardColumnId | null;
  onArmColumn?: (column: BoardColumnId) => void;
  /**
   * Step ids named by the last failed save's validation issues
   * (`step_id` card pinning). Optional so an existing caller/test that
   * only cares about render + select doesn't have to thread it through.
   */
  issueStepIds?: ReadonlySet<string>;
  /**
   * Step ids the client-side draft-validation pass ("flagged on the Board via the draft-validation state") found to have no
   * live inbound path from a trigger. Optional so an
   * existing caller/test that only cares about render + select doesn't
   * have to thread it through.
   */
  unreachableStepIds?: ReadonlySet<string>;
  /**
   * True while a save is in flight —
   * every column's "+" renders disabled so a new insertion can never land
   * after `save()` has already captured its request body from the draft,
   * only to be silently discarded when the 200 response's `setDraft(server)`
   * lands. Merging concurrent edits into the server refresh instead was
   * considered and rejected — real complexity for a sub-second window
   * nobody needs. Defaults to false so an existing caller/test that only
   * cares about render + select doesn't have to thread it through.
   */
  frozen?: boolean;
  /** Step id -> the standing problem's text (marker name). */
  issueLabels?: ReadonlyMap<string, string>;
  /** Personal skill id -> display name, for personal-skill step titles. */
  personalSkillNames?: ReadonlyMap<string, string>;
}

/**
 * The graph-backed Board (`automation` here is the caller's DRAFT-merged view — see
 * `AutomationsScreen`). Drag/reorder/Canvas/Validate stay inert — only the
 * "+" pickers and selection are live.
 */
export default function AutomationBoard({
  automation,
  blockById,
  selectedStepId,
  onSelectStep,
  armedColumn = null,
  onArmColumn = () => {},
  issueStepIds,
  unreachableStepIds,
  frozen = false,
  issueLabels,
  personalSkillNames,
}: Props) {
  const steps = automation.steps ?? [];
  const edges = automation.edges ?? [];
  const paths = automation.paths ?? [];

  const membership = useMemo(
    () => computePathMembership({ steps, edges, paths }),
    [steps, edges, paths]
  );

  const columns = useMemo(() => {
    const grouped = new Map<BoardColumnId, AutomationStepOut[]>();
    for (const c of BOARD_COLUMNS) grouped.set(c.id, []);
    for (const step of steps) {
      const column = deriveBoardColumn(step.role);
      if (!column) continue;
      grouped.get(column)?.push(step);
    }
    for (const list of grouped.values()) {
      list.sort((a, b) => a.position - b.position);
    }
    return grouped;
  }, [steps]);

  // Click-away deselects — both truly outside the Board (the toolbar/paths
  // bar above) AND inside it but off any card (column padding, headers,
  // the "+" affordances). Detected at `mousedown` (fires before the card's
  // own `click` handler, so a click that lands ON a card is left alone —
  // its own onSelect below runs afterwards and sets the new selection).
  //
  // A click inside the config panel (`AutomationStepConfigPanel`,
  // rendered by the caller as a SIBLING of this Board, not a card) is
  // spared too: `user.type`/a real click both dispatch `mousedown` on the
  // focused field FIRST, and that field lives outside
  // `[data-automation-board-card]` by construction (it's the docked panel
  // showing the selected step's OWN settings) — without this exclusion,
  // the very first click into any of its fields would deselect the step
  // and unmount the panel out from under itself before its own `onChange`
  // ever got a chance to fire (caught by the "editing a generic param
  // field..." sociable test, which typed into a real field and observed an
  // empty draft).
  //
  // The toolbar's Save button is spared too — it lives in `AutomationComposerToolbar`, outside both of
  // the selectors above, so without this a click on Save deselected the
  // card and closed the panel out from under a 422 response, hiding the
  // very field-pinning the response was meant to land on.
  //
  // The toolbar's Validate button is spared for the identical reason (same class as
  // the Save exclusion above) — without this,
  // clicking Validate deselected the card and closed the panel out from
  // under its own response, hiding the field-pinning a validate result is
  // meant to land on exactly as much as a failed Save's would.
  //
  // The Board/Canvas view toggle is spared too ("the
  // view toggle preserves selection... across the flip"): without this
  // exclusion, clicking "Canvas" fires this same document-level mousedown
  // first (it's outside every excluded selector), deselecting the very
  // card the flip was supposed to carry over.
  useEffect(() => {
    if (!selectedStepId) return;
    function handlePointerDown(e: MouseEvent) {
      const target = e.target as HTMLElement | null;
      if (
        target?.closest(
          "[data-automation-board-card], [data-automation-step-config-panel], [data-automation-composer-save], [data-automation-composer-validate], [data-automation-composer-view-toggle]"
        )
      ) {
        return;
      }
      onSelectStep(null);
    }
    document.addEventListener("mousedown", handlePointerDown);
    return () => document.removeEventListener("mousedown", handlePointerDown);
  }, [selectedStepId, onSelectStep]);

  const showHint = hasNoBranches(steps);

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: 10 }}>
      {showHint && (
        <div
          style={{
            fontFamily: "var(--font-composer-mono)",
            fontSize: 10.5,
            color: "var(--color-composer-text-ghost)",
          }}
        >
          This automation has no branches yet.
        </div>
      )}

      <div
        // On a narrow column the four columns keep a minimum width and the board scrolls
        // sideways in its own box.
        data-scroll-x
        style={{
          display: "grid",
          gridTemplateColumns: "repeat(4, minmax(8rem, 1fr))",
          overflowX: "auto",
          gap: 1,
          background: "var(--color-composer-hairline)",
          alignContent: "start",
        }}
      >
        {BOARD_COLUMNS.map(({ id, label, addLabel }) => {
          const columnSteps = columns.get(id) ?? [];
          const columnStepIds = columnSteps.map((s) => s.id);
          const count = buildColumnCountLabel(id, columnStepIds, membership);
          return (
            <AutomationBoardColumn
              key={id}
              label={label}
              count={count}
              addLabel={addLabel}
              armed={armedColumn === id}
              disabled={frozen}
              onAddClick={() => onArmColumn(id)}
            >
              {columnSteps.map((step) => (
                <AutomationBoardStepCard
                  key={step.id}
                  step={step}
                  automation={automation}
                  paths={paths}
                  block={blockById.get(step.block_id)}
                  isSelected={selectedStepId === step.id}
                  pathColor={membership.get(step.id)?.color ?? null}
                  hasIssue={issueStepIds?.has(step.id) ?? false}
                  issueLabel={issueLabels?.get(step.id)}
                  personalSkillNames={personalSkillNames}
                  unreachable={unreachableStepIds?.has(step.id) ?? false}
                  onSelect={() => onSelectStep(step.id)}
                />
              ))}
            </AutomationBoardColumn>
          );
        })}
      </div>
    </div>
  );
}
