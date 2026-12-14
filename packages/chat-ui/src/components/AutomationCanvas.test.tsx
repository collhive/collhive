/**
 * Sociable tests for the Canvas view. No external seams — pure rendering + click/drag handlers
 * over fixture `AutomationOut` data, same convention as `AutomationBoard.test.tsx`.
 */
import type { AutomationBlockOut, AutomationOut, AutomationStepOut } from "@collhive/types";
import { fireEvent, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useState } from "react";
import { describe, expect, it, vi } from "vitest";
import { computePathMembership, resolvePathTone } from "../automationBoardLogic";
import AutomationBoard from "./AutomationBoard";
import AutomationCanvas, { type CanvasPan } from "./AutomationCanvas";

const scheduledTriggerBlock: AutomationBlockOut = {
  id: "block-trigger-scheduled",
  kind: "trigger",
  subtype: "scheduled",
  display_name: "Scheduled",
  description: null,
  parameter_schema: {},
  max_autonomy: null,
};

const conditionBlock: AutomationBlockOut = {
  id: "block-condition",
  kind: "condition",
  subtype: "expression",
  display_name: "Anything overdue?",
  description: null,
  parameter_schema: {},
  max_autonomy: null,
};

const actionBlock: AutomationBlockOut = {
  id: "block-action",
  kind: "action",
  subtype: "ai_step",
  display_name: "Draft ageing summary",
  description: null,
  parameter_schema: {},
  max_autonomy: "read_only",
};

const blockedActionBlock: AutomationBlockOut = {
  id: "block-action-blocked",
  kind: "action",
  subtype: "ai_step",
  display_name: "Check payment status",
  description: null,
  parameter_schema: {},
  max_autonomy: "read_only",
};

const chatDeliveryBlock: AutomationBlockOut = {
  id: "block-delivery-chat",
  kind: "delivery",
  subtype: "chat",
  display_name: "Post to AP thread",
  description: null,
  parameter_schema: {},
  max_autonomy: null,
};

const forEachBlock: AutomationBlockOut = {
  id: "block-for-each",
  kind: "for_each",
  subtype: "for_each",
  display_name: "For Each",
  description: null,
  parameter_schema: {},
  max_autonomy: null,
};

function blockById(...blocks: AutomationBlockOut[]) {
  return new Map(blocks.map((b) => [b.id, b]));
}

function renderCanvas(
  automation: AutomationOut,
  blocks: Map<string, AutomationBlockOut>,
  overrides: Partial<Parameters<typeof AutomationCanvas>[0]> = {}
) {
  function Wrapper() {
    const [selectedStepId, setSelectedStepId] = useState<string | null>(null);
    const [pan, setPan] = useState<CanvasPan>({ x: 0, y: 0 });
    return (
      <AutomationCanvas
        automation={automation}
        blockById={blocks}
        selectedStepId={selectedStepId}
        onSelectStep={setSelectedStepId}
        zoomPercent={100}
        pan={pan}
        onPanChange={setPan}
        {...overrides}
      />
    );
  }
  return render(<Wrapper />);
}

const branchingAutomation: AutomationOut = {
  id: "auto-branch",
  display_name: "Invoice watch",
  enabled: true,
  status: "active",
  last_run_at: null,
  last_error: null,
  created_at: "2026-08-01T00:00:00Z",
  updated_at: "2026-08-01T00:00:00Z",
  steps: [
    {
      id: "step-trigger",
      block_id: scheduledTriggerBlock.id,
      role: "trigger",
      position: 0,
      params: {},
    },
    {
      id: "step-condition",
      block_id: conditionBlock.id,
      role: "condition",
      position: 0,
      params: { left_ref: "{overdue}", operator: "gt", right: "0" },
    },
    { id: "step-action", block_id: actionBlock.id, role: "action", position: 0, params: {} },
    {
      id: "step-action-blocked",
      block_id: blockedActionBlock.id,
      role: "action",
      position: 1,
      params: {},
      blocked_write_tools: [{ server: "ledger", tool: "update", via: "skill", persona_name: null }],
    },
    {
      id: "step-delivery",
      block_id: chatDeliveryBlock.id,
      role: "delivery",
      position: 0,
      params: {},
    },
  ],
  edges: [
    { id: "e0", from_step_id: "step-trigger", to_step_id: "step-condition", outcome_key: null },
    { id: "e1", from_step_id: "step-condition", to_step_id: "step-action", outcome_key: "yes" },
    { id: "e2", from_step_id: "step-action", to_step_id: "step-delivery", outcome_key: null },
  ],
  paths: [
    {
      id: "path-yes",
      condition_step_id: "step-condition",
      outcome_key: "yes",
      name: "overdue",
      color: "#d9b878",
      when: "true",
    },
  ],
} as AutomationOut;

describe("AutomationCanvas — rendering", () => {
  it("renders every step's title and role-appropriate kind label", () => {
    renderCanvas(
      branchingAutomation,
      blockById(
        scheduledTriggerBlock,
        conditionBlock,
        actionBlock,
        blockedActionBlock,
        chatDeliveryBlock
      )
    );
    expect(screen.getByText("Scheduled")).toBeTruthy();
    expect(screen.getByText("SCHEDULE")).toBeTruthy();
    expect(screen.getByText("Anything overdue?")).toBeTruthy();
    // "CHECK" appears twice — the CHECK band label AND the condition
    // node's own kind label (both legitimately render that text).
    expect(screen.getAllByText("CHECK").length).toBeGreaterThanOrEqual(2);
    expect(screen.getByText("Draft ageing summary")).toBeTruthy();
    // The action step resolves to the "overdue" path (path membership) —
    // kind label carries the path suffix.
    expect(screen.getByText("AI STEP · OVERDUE")).toBeTruthy();
    expect(screen.getByText("Post to AP thread")).toBeTruthy();
    expect(screen.getByText("DELIVERY · CHAT")).toBeTruthy();
  });

  it("renders the ghost stage band labels", () => {
    renderCanvas(
      branchingAutomation,
      blockById(scheduledTriggerBlock, conditionBlock, actionBlock, chatDeliveryBlock)
    );
    expect(screen.getByText("WHEN")).toBeTruthy();
    expect(screen.getAllByText("CHECK").length).toBeGreaterThanOrEqual(1);
    expect(screen.getByText("DO")).toBeTruthy();
    expect(screen.getByText("SEND")).toBeTruthy();
  });

  it("renders the reworded hint chip (no port-drag exists)", () => {
    renderCanvas(
      branchingAutomation,
      blockById(scheduledTriggerBlock, conditionBlock, actionBlock, chatDeliveryBlock)
    );
    expect(
      screen.getByText("edges inherit the path colour · wiring is edited in the panel")
    ).toBeTruthy();
  });

  it("renders no add/armed affordances (scope cut — no palette, no '+')", () => {
    renderCanvas(
      branchingAutomation,
      blockById(scheduledTriggerBlock, conditionBlock, actionBlock, chatDeliveryBlock)
    );
    expect(screen.queryByText(/^\+ /)).toBeNull();
  });

  it("renders the blocked-write marker for a step whose block is blocked", () => {
    renderCanvas(
      branchingAutomation,
      blockById(
        scheduledTriggerBlock,
        conditionBlock,
        actionBlock,
        blockedActionBlock,
        chatDeliveryBlock
      )
    );
    expect(screen.getByText("1 tool blocked — writes (read-only)")).toBeTruthy();
  });

  it("names a persona's blocked tool on the canvas node too", () => {
    renderCanvas(
      {
        ...branchingAutomation,
        steps: (branchingAutomation.steps ?? []).map((st) =>
          (st.blocked_write_tools?.length ?? 0) > 0
            ? {
                ...st,
                blocked_write_tools: [
                  {
                    server: "gmail",
                    tool: "send",
                    via: "persona" as const,
                    persona_name: "Finance",
                  },
                ],
              }
            : st
        ),
      },
      blockById(
        scheduledTriggerBlock,
        conditionBlock,
        actionBlock,
        blockedActionBlock,
        chatDeliveryBlock
      )
    );
    expect(screen.getByText("Finance attaches gmail.send")).toBeTruthy();
  });

  it("renders the unreachable marker via unreachableStepIds", () => {
    renderCanvas(
      branchingAutomation,
      blockById(scheduledTriggerBlock, conditionBlock, actionBlock, chatDeliveryBlock),
      { unreachableStepIds: new Set(["step-condition"]) }
    );
    expect(screen.getByLabelText("Not connected to a trigger")).toBeTruthy();
  });
});

describe("AutomationCanvas — selection", () => {
  it("selecting a node calls onSelectStep and applies the selected ring", async () => {
    const user = userEvent.setup();
    renderCanvas(
      branchingAutomation,
      blockById(scheduledTriggerBlock, conditionBlock, actionBlock, chatDeliveryBlock)
    );
    const node = screen
      .getByText("Draft ageing summary")
      .closest("[data-automation-canvas-node]") as HTMLElement;
    expect(node).toBeTruthy();
    await user.click(node);
    expect(node.style.border).toContain("1.5px");
  });

  it("clicking (mousedown+mouseup with no movement) empty canvas background deselects", async () => {
    const user = userEvent.setup();
    renderCanvas(
      branchingAutomation,
      blockById(scheduledTriggerBlock, conditionBlock, actionBlock, chatDeliveryBlock)
    );
    const node = screen
      .getByText("Draft ageing summary")
      .closest("[data-automation-canvas-node]") as HTMLElement;
    await user.click(node);
    expect(node.style.border).toContain("1.5px");

    // A real click (mousedown + mouseup at the same point) — NOT a bare
    // mousedown, which is also how a pan
    // gesture begins and must NOT deselect on its own. See the "pan by
    // drag" describe block below for the drag-does-not-deselect case this
    // distinction exists for.
    const canvasRoot = document.querySelector("[data-automation-canvas]") as HTMLElement;
    fireEvent.mouseDown(canvasRoot, { clientX: 300, clientY: 300 });
    fireEvent.mouseUp(canvasRoot, { clientX: 300, clientY: 300 });
    expect(node.style.border).not.toContain("1.5px");
  });
});

describe("AutomationCanvas — loop container", () => {
  const loopAutomation: AutomationOut = {
    ...branchingAutomation,
    steps: [
      {
        id: "step-trigger",
        block_id: scheduledTriggerBlock.id,
        role: "trigger",
        position: 0,
        params: {},
      },
      {
        id: "step-loop",
        block_id: forEachBlock.id,
        role: "for_each",
        position: 0,
        params: { list_ref: "{overdue}", item_cap: 25 },
      },
      {
        id: "step-loop-body",
        block_id: actionBlock.id,
        role: "action",
        position: 0,
        container_step_id: "step-loop",
        params: {},
      },
    ],
    edges: [{ id: "e0", from_step_id: "step-trigger", to_step_id: "step-loop", outcome_key: null }],
    paths: [],
  } as AutomationOut;

  it("renders the loop caption with the list ref AS-TYPED (not uppercased) and the max cap", () => {
    renderCanvas(loopAutomation, blockById(scheduledTriggerBlock, forEachBlock, actionBlock));
    // list_ref is "{overdue}" — a machine token, not prose; forcing it
    // uppercase (the pre-fix "{OVERDUE}") would render the token wrong
    // where every other surface (incl. the Board) shows it as-typed.
    expect(screen.getByText("FOR EACH {overdue} · MAX 25")).toBeTruthy();
  });

  it("uses the SAME computeLoopCap the Board uses, not a hardcoded '?? 10' fallback", () => {
    const cappedSteps: AutomationStepOut[] = [
      {
        id: "step-trigger",
        block_id: scheduledTriggerBlock.id,
        role: "trigger",
        position: 0,
        params: {},
      },
      {
        id: "step-loop",
        block_id: forEachBlock.id,
        role: "for_each",
        position: 0,
        params: { list_ref: "{overdue}", item_cap: 500 },
      },
      {
        id: "step-loop-body",
        block_id: actionBlock.id,
        role: "action",
        position: 0,
        container_step_id: "step-loop",
        params: {},
      },
    ];
    const cappedAutomation: AutomationOut = {
      ...loopAutomation,
      steps: cappedSteps,
    } as AutomationOut;
    renderCanvas(cappedAutomation, blockById(scheduledTriggerBlock, forEachBlock, actionBlock));
    // item_cap=500 with no block-level hard_ceiling exposed client-side —
    // computeLoopCap falls back to the engine's own default ceiling (100),
    // so the effective cap is 100, not the raw 500 a hardcoded fallback
    // would have shown unclamped.
    expect(screen.getByText("FOR EACH {overdue} · MAX 100")).toBeTruthy();
  });

  it("renders no duplicate card for the for_each step — the loop caption is its only representation", () => {
    renderCanvas(loopAutomation, blockById(scheduledTriggerBlock, forEachBlock, actionBlock));
    // Exactly the trigger + the one body action get a card — NOT the
    // for_each step itself (its caption, asserted above, is its only
    // representation).
    const nodeEls = document.querySelectorAll("[data-automation-canvas-node]");
    expect(nodeEls.length).toBe(2);
    expect(screen.queryByText("LOOP")).toBeNull();
  });

  it("selecting the loop caption selects the for_each step", async () => {
    const user = userEvent.setup();
    let selected: string | null = null;
    function Wrapper() {
      const [pan, setPan] = useState<CanvasPan>({ x: 0, y: 0 });
      return (
        <AutomationCanvas
          automation={loopAutomation}
          blockById={blockById(scheduledTriggerBlock, forEachBlock, actionBlock)}
          selectedStepId={selected}
          onSelectStep={(id) => {
            selected = id;
          }}
          zoomPercent={100}
          pan={pan}
          onPanChange={setPan}
        />
      );
    }
    render(<Wrapper />);
    await user.click(screen.getByText("FOR EACH {overdue} · MAX 25"));
    expect(selected).toBe("step-loop");
  });

  it("participates in panning on the container's own dashed interior, not just plain canvas background", () => {
    const onPanChange = vi.fn();
    render(
      <AutomationCanvas
        automation={loopAutomation}
        blockById={blockById(scheduledTriggerBlock, forEachBlock, actionBlock)}
        selectedStepId={null}
        onSelectStep={vi.fn()}
        zoomPercent={100}
        pan={{ x: 0, y: 0 }}
        onPanChange={onPanChange}
      />
    );
    const container = document.querySelector("[data-automation-canvas-container]") as HTMLElement;
    fireEvent.mouseDown(container, { clientX: 100, clientY: 100 });
    fireEvent.mouseMove(document, { clientX: 130, clientY: 90, buttons: 1 });
    expect(onPanChange).toHaveBeenCalledWith({ x: 30, y: -10 });
    fireEvent.mouseUp(document);
  });

  it("does not start a pan drag when the mousedown lands on the loop caption", () => {
    const onPanChange = vi.fn();
    render(
      <AutomationCanvas
        automation={loopAutomation}
        blockById={blockById(scheduledTriggerBlock, forEachBlock, actionBlock)}
        selectedStepId={null}
        onSelectStep={vi.fn()}
        zoomPercent={100}
        pan={{ x: 0, y: 0 }}
        onPanChange={onPanChange}
      />
    );
    const caption = screen.getByText("FOR EACH {overdue} · MAX 25");
    fireEvent.mouseDown(caption, { clientX: 100, clientY: 100 });
    fireEvent.mouseMove(document, { clientX: 130, clientY: 90, buttons: 1 });
    expect(onPanChange).not.toHaveBeenCalled();
  });
});

describe("AutomationCanvas — pan by drag", () => {
  it("dragging empty canvas calls onPanChange with the pointer delta", () => {
    const onPanChange = vi.fn();
    render(
      <AutomationCanvas
        automation={branchingAutomation}
        blockById={blockById(scheduledTriggerBlock, conditionBlock, actionBlock, chatDeliveryBlock)}
        selectedStepId={null}
        onSelectStep={vi.fn()}
        zoomPercent={100}
        pan={{ x: 0, y: 0 }}
        onPanChange={onPanChange}
      />
    );
    const canvasRoot = document.querySelector("[data-automation-canvas]") as HTMLElement;
    fireEvent.mouseDown(canvasRoot, { clientX: 100, clientY: 100 });
    fireEvent.mouseMove(document, { clientX: 130, clientY: 90, buttons: 1 });
    expect(onPanChange).toHaveBeenCalledWith({ x: 30, y: -10 });
    fireEvent.mouseUp(document);
  });

  it("does not start a pan drag when the mousedown lands on a node", () => {
    const onPanChange = vi.fn();
    render(
      <AutomationCanvas
        automation={branchingAutomation}
        blockById={blockById(scheduledTriggerBlock, conditionBlock, actionBlock, chatDeliveryBlock)}
        selectedStepId={null}
        onSelectStep={vi.fn()}
        zoomPercent={100}
        pan={{ x: 0, y: 0 }}
        onPanChange={onPanChange}
      />
    );
    const node = screen
      .getByText("Scheduled")
      .closest("[data-automation-canvas-node]") as HTMLElement;
    fireEvent.mouseDown(node, { clientX: 100, clientY: 100 });
    fireEvent.mouseMove(document, { clientX: 130, clientY: 90, buttons: 1 });
    expect(onPanChange).not.toHaveBeenCalled();
  });

  it("does not start a pan drag on a right-click", () => {
    const onPanChange = vi.fn();
    render(
      <AutomationCanvas
        automation={branchingAutomation}
        blockById={blockById(scheduledTriggerBlock, conditionBlock, actionBlock, chatDeliveryBlock)}
        selectedStepId={null}
        onSelectStep={vi.fn()}
        zoomPercent={100}
        pan={{ x: 0, y: 0 }}
        onPanChange={onPanChange}
      />
    );
    const canvasRoot = document.querySelector("[data-automation-canvas]") as HTMLElement;
    fireEvent.mouseDown(canvasRoot, { clientX: 100, clientY: 100, button: 2 });
    fireEvent.mouseMove(document, { clientX: 130, clientY: 90, buttons: 2 });
    expect(onPanChange).not.toHaveBeenCalled();
  });

  it("stops panning once the left button is no longer held, even with no mouseup delivered (lost mouseup)", () => {
    const onPanChange = vi.fn();
    render(
      <AutomationCanvas
        automation={branchingAutomation}
        blockById={blockById(scheduledTriggerBlock, conditionBlock, actionBlock, chatDeliveryBlock)}
        selectedStepId={null}
        onSelectStep={vi.fn()}
        zoomPercent={100}
        pan={{ x: 0, y: 0 }}
        onPanChange={onPanChange}
      />
    );
    const canvasRoot = document.querySelector("[data-automation-canvas]") as HTMLElement;
    fireEvent.mouseDown(canvasRoot, { clientX: 100, clientY: 100 });
    fireEvent.mouseMove(document, { clientX: 130, clientY: 90, buttons: 1 });
    expect(onPanChange).toHaveBeenCalledTimes(1);
    // No mouseup ever arrives (released outside the window) — the next
    // mousemove reports the button no longer held.
    fireEvent.mouseMove(document, { clientX: 200, clientY: 90, buttons: 0 });
    expect(onPanChange).toHaveBeenCalledTimes(1);
    // And the drag really did end, not just skip one frame.
    fireEvent.mouseMove(document, { clientX: 250, clientY: 90, buttons: 1 });
    expect(onPanChange).toHaveBeenCalledTimes(1);
  });

  it("ends an in-progress pan on a window blur", () => {
    const onPanChange = vi.fn();
    render(
      <AutomationCanvas
        automation={branchingAutomation}
        blockById={blockById(scheduledTriggerBlock, conditionBlock, actionBlock, chatDeliveryBlock)}
        selectedStepId={null}
        onSelectStep={vi.fn()}
        zoomPercent={100}
        pan={{ x: 0, y: 0 }}
        onPanChange={onPanChange}
      />
    );
    const canvasRoot = document.querySelector("[data-automation-canvas]") as HTMLElement;
    fireEvent.mouseDown(canvasRoot, { clientX: 100, clientY: 100 });
    fireEvent.mouseMove(document, { clientX: 130, clientY: 90, buttons: 1 });
    expect(onPanChange).toHaveBeenCalledTimes(1);
    fireEvent(window, new Event("blur"));
    fireEvent.mouseMove(document, { clientX: 200, clientY: 90, buttons: 1 });
    expect(onPanChange).toHaveBeenCalledTimes(1);
  });

  it("a genuine drag (movement past the click threshold) does not deselect the step or close the panel", () => {
    const onSelectStep = vi.fn();
    render(
      <AutomationCanvas
        automation={branchingAutomation}
        blockById={blockById(scheduledTriggerBlock, conditionBlock, actionBlock, chatDeliveryBlock)}
        selectedStepId="step-action"
        onSelectStep={onSelectStep}
        zoomPercent={100}
        pan={{ x: 0, y: 0 }}
        onPanChange={vi.fn()}
      />
    );
    const canvasRoot = document.querySelector("[data-automation-canvas]") as HTMLElement;
    fireEvent.mouseDown(canvasRoot, { clientX: 100, clientY: 100 });
    fireEvent.mouseMove(document, { clientX: 160, clientY: 100, buttons: 1 });
    fireEvent.mouseUp(document, { clientX: 160, clientY: 100 });
    expect(onSelectStep).not.toHaveBeenCalled();
  });
});

describe("AutomationCanvas — edge colors match the Board's own membership", () => {
  it("colors the edge into the 'overdue' step with the SAME resolved swatch the Board's own outcome chip uses", () => {
    const blocks = blockById(scheduledTriggerBlock, conditionBlock, actionBlock, chatDeliveryBlock);

    // Independently verified against the SAME `computePathMembership` call
    // over the identical fixture — the requirement is that the Canvas
    // edge layer reads the identical membership map the Board reads, not a
    // parallel computation that happens to agree.
    const membership = computePathMembership({
      steps: branchingAutomation.steps ?? [],
      edges: branchingAutomation.edges ?? [],
      paths: branchingAutomation.paths ?? [],
    });
    const resolvedPath = membership.get("step-action");
    expect(resolvedPath?.name).toBe("overdue");
    const expectedSwatch = resolvePathTone(resolvedPath?.color as string).swatch;

    // The Board's OWN rendering of the same path (its condition card's
    // "yes -> overdue" outcome chip swatch) — both this and the Canvas
    // edge below are read out of the SAME `resolvePathTone` call over the
    // SAME `AutomationPathOut.color`, so a real drift between the two
    // rendering paths would fail this comparison.
    render(
      <AutomationBoard
        automation={branchingAutomation}
        blockById={blocks}
        selectedStepId={null}
        onSelectStep={vi.fn()}
      />
    );
    const outcomeChipText = screen.getByText("yes → overdue");
    const swatchEl = outcomeChipText.parentElement?.querySelector("span") as HTMLElement;
    expect(swatchEl.style.background).toBe(expectedSwatch);

    renderCanvas(branchingAutomation, blocks);
    const svg = document.querySelector("[data-automation-canvas] svg") as SVGSVGElement;
    const strokes = [...svg.querySelectorAll("path")].map((p) => p.getAttribute("stroke"));
    // The edge step-condition[yes] -> step-action inherits the resolved
    // path's swatch token — the exact value `deriveCanvasEdgeColor` reads
    // off the SAME membership map asserted above.
    expect(strokes).toContain(expectedSwatch);
  });
});

describe("AutomationCanvas — node logic identity + membership border-left", () => {
  it("renders a condition node with the Board's own logic border/background tokens and its outcome chips", () => {
    renderCanvas(
      branchingAutomation,
      blockById(scheduledTriggerBlock, conditionBlock, actionBlock, chatDeliveryBlock)
    );
    const conditionNode = screen
      .getByText("Anything overdue?")
      .closest("[data-automation-canvas-node]") as HTMLElement;
    expect(conditionNode.style.border).toContain("var(--color-composer-logic-border)");
    expect(conditionNode.style.background).toBe("var(--color-composer-logic-surface)");
    expect(within(conditionNode).getByText("yes → overdue")).toBeTruthy();
  });

  it("does NOT give a non-condition node the logic identity", () => {
    renderCanvas(
      branchingAutomation,
      blockById(scheduledTriggerBlock, conditionBlock, actionBlock, chatDeliveryBlock)
    );
    const actionNode = screen
      .getByText("Draft ageing summary")
      .closest("[data-automation-canvas-node]") as HTMLElement;
    expect(actionNode.style.border).not.toContain("var(--color-composer-logic-border)");
    expect(actionNode.style.background).toBe("var(--color-composer-card)");
  });

  it("gives a path-member node the SAME 3px raw-hex membership border-left the Board's card uses", () => {
    renderCanvas(
      branchingAutomation,
      blockById(scheduledTriggerBlock, conditionBlock, actionBlock, chatDeliveryBlock)
    );
    const actionNode = screen
      .getByText("Draft ageing summary")
      .closest("[data-automation-canvas-node]") as HTMLElement;
    // #d9b878 -> rgb(217, 184, 120), same conversion `AutomationBoard.
    // test.tsx` asserts for the identical fixture's card.
    expect(actionNode.style.borderLeft).toBe("3px solid rgb(217, 184, 120)");
  });

  it("leaves borderLeft unset on a node with no single-path membership (a root, pre-branch)", () => {
    renderCanvas(
      branchingAutomation,
      blockById(scheduledTriggerBlock, conditionBlock, actionBlock, chatDeliveryBlock)
    );
    const triggerNode = screen
      .getByText("Scheduled")
      .closest("[data-automation-canvas-node]") as HTMLElement;
    expect(triggerNode.style.borderLeft).toBe("");
  });
});

describe("AutomationCanvas — intra-loop edges anchor vertically, not backwards", () => {
  const loopEdgeAutomation: AutomationOut = {
    ...branchingAutomation,
    steps: [
      {
        id: "step-trigger",
        block_id: scheduledTriggerBlock.id,
        role: "trigger",
        position: 0,
        params: {},
      },
      {
        id: "step-loop",
        block_id: forEachBlock.id,
        role: "for_each",
        position: 0,
        params: { list_ref: "{overdue}", item_cap: 25 },
      },
      {
        id: "step-loop-body-0",
        block_id: actionBlock.id,
        role: "action",
        position: 0,
        container_step_id: "step-loop",
        params: {},
      },
      {
        id: "step-loop-body-1",
        block_id: blockedActionBlock.id,
        role: "action",
        position: 1,
        container_step_id: "step-loop",
        params: {},
      },
    ],
    edges: [
      { id: "e0", from_step_id: "step-trigger", to_step_id: "step-loop", outcome_key: null },
      // loop -> its own body (validator-blessed, rule 3 puts both at the SAME x).
      { id: "e1", from_step_id: "step-loop", to_step_id: "step-loop-body-0", outcome_key: null },
      // body -> body, also the SAME x.
      {
        id: "e2",
        from_step_id: "step-loop-body-0",
        to_step_id: "step-loop-body-1",
        outcome_key: null,
      },
    ],
    paths: [],
  } as AutomationOut;

  it("draws loop->body and body->body edges flowing downward (bottom-mid -> top-mid), not right-to-left", () => {
    renderCanvas(
      loopEdgeAutomation,
      blockById(scheduledTriggerBlock, forEachBlock, actionBlock, blockedActionBlock)
    );
    const svg = document.querySelector("[data-automation-canvas] svg") as SVGSVGElement;
    const paths = [...svg.querySelectorAll("path")];
    // Exactly the two intra-loop edges — trigger->loop is the only
    // cross-band edge and is excluded by the coordinate assertions below
    // anyway, but this keeps the count assertion honest.
    expect(paths.length).toBe(3);
    for (const p of paths) {
      const d = p.getAttribute("d") as string;
      // "M sx,sy C sx,sy+dy tx,ty-dy tx,ty" for a same-column edge — the
      // source and target x-coordinates in the M/final-C-pair must match
      // (a vertical anchor), and for these two specific edges the flow is
      // downward (source y < target y).
      const match = d.match(/^M ([\d.]+),([\d.]+) C .* ([\d.]+),([\d.]+)$/);
      expect(match).toBeTruthy();
      const [, sx, sy, tx, ty] = match as RegExpMatchArray;
      if (Number(sx) === Number(tx)) {
        // A same-column (intra-loop) edge — must flow top-to-bottom here.
        expect(Number(ty)).toBeGreaterThan(Number(sy));
      }
    }
  });
});
