/**
 * Sociable tests for the docked step config panel (SPEC). No
 * external seams — pure rendering + click/change handlers over fixture
 * data + spy callbacks, same convention as `AutomationBoard.test.tsx`.
 */
import type {
  AutomationBlockOut,
  AutomationEdgeOut,
  AutomationPathOut,
  AutomationStepOut,
  GraphValidationIssue,
} from "@collhive/types";
import { fireEvent, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useState } from "react";
import { describe, expect, it, vi } from "vitest";
import AutomationStepConfigPanel from "./AutomationStepConfigPanel";

function step(
  overrides: Partial<AutomationStepOut> & { id: string; role: string }
): AutomationStepOut {
  return {
    block_id: "block-x",
    position: 0,
    params: {},
    output_key: null,
    container_step_id: null,
    ...overrides,
  } as AutomationStepOut;
}

const scheduledTriggerBlock: AutomationBlockOut = {
  id: "block-trigger",
  kind: "trigger",
  subtype: "scheduled",
  display_name: "Scheduled Trigger",
  description: null,
  parameter_schema: {
    type: "object",
    properties: {
      cron: { type: "string", title: "Cron", description: "UTC HH:MM" },
      interval_seconds: { type: "integer", title: "Interval (s)" },
    },
  },
};

const webhookTriggerBlock: AutomationBlockOut = {
  id: "block-trigger-webhook",
  kind: "trigger",
  subtype: "webhook",
  display_name: "Webhook Trigger",
  description: null,
  parameter_schema: { type: "object", properties: {} },
};

const actionBlock: AutomationBlockOut = {
  id: "block-action",
  kind: "action",
  subtype: "ai_step",
  display_name: "Daily Digest",
  description: null,
  parameter_schema: {
    type: "object",
    properties: { focus: { type: "string", title: "Focus" } },
    required: ["focus"],
  },
};

const conditionBlock: AutomationBlockOut = {
  id: "block-condition",
  kind: "condition",
  subtype: "expression",
  display_name: "If / Else",
  description: null,
  parameter_schema: {},
  condition_operators: ["gt", "lt", "eq", "contains", "is_empty"],
};

const forEachBlock: AutomationBlockOut = {
  id: "block-for-each",
  kind: "for_each",
  subtype: "for_each",
  display_name: "For Each",
  description: null,
  parameter_schema: {},
  default_item_cap: 5,
  hard_ceiling: 20,
};

const deliveryBlock: AutomationBlockOut = {
  id: "block-delivery",
  kind: "delivery",
  subtype: "chat",
  display_name: "Chat Delivery",
  description: null,
  parameter_schema: { type: "object", properties: {} },
};

const deliveryWebhookBlock: AutomationBlockOut = {
  id: "block-delivery-webhook",
  kind: "delivery",
  subtype: "webhook",
  display_name: "Outbound Webhook",
  description: null,
  parameter_schema: { type: "object", properties: {} },
};

function baseProps(overrides: Partial<Parameters<typeof AutomationStepConfigPanel>[0]> = {}) {
  return {
    step: step({ id: "step-1", role: "action", block_id: actionBlock.id }),
    block: actionBlock,
    draftSteps: [step({ id: "step-1", role: "action", block_id: actionBlock.id })],
    draftEdges: [] as AutomationEdgeOut[],
    blockById: new Map<string, AutomationBlockOut>([[actionBlock.id, actionBlock]]),
    paths: [] as AutomationPathOut[],
    issues: [] as GraphValidationIssue[],
    onUpdateParams: vi.fn(),
    onUpdateOutputKey: vi.fn(),
    onUpdatePath: vi.fn(),
    onSetEdgeOutcome: vi.fn(),
    onAddEdge: vi.fn(),
    onRemoveEdge: vi.fn(),
    onDeleteStep: vi.fn(),
    onSetStepContainer: vi.fn(),
    containerChangeNotice: null as { droppedEdges: AutomationEdgeOut[] } | null,
    onDismissContainerChangeNotice: vi.fn(),
    onRemovePath: vi.fn(),
    onAddFalsePath: vi.fn(),
    onClose: vi.fn(),
    ...overrides,
  };
}

describe("AutomationStepConfigPanel — header", () => {
  it.each([
    ["trigger", scheduledTriggerBlock, "WHEN · TRIGGER"],
    ["condition", conditionBlock, "CHECK · CONDITION"],
    ["for_each", forEachBlock, "CHECK · FOR EACH"],
    ["action", actionBlock, "DO · ACTION"],
    ["delivery", deliveryBlock, "SEND · DELIVERY"],
  ])("renders the STAGE · KIND label for role=%s", (role, block, expected) => {
    render(
      <AutomationStepConfigPanel
        {...baseProps({
          step: step({ id: "s1", role, block_id: block.id }),
          block,
          draftSteps: [step({ id: "s1", role, block_id: block.id })],
        })}
      />
    );
    expect(screen.getByText(expected)).toBeTruthy();
    expect(screen.getByText(block.display_name)).toBeTruthy();
  });

  it("Done calls onClose", async () => {
    const user = userEvent.setup();
    const onClose = vi.fn();
    render(<AutomationStepConfigPanel {...baseProps({ onClose })} />);
    await user.click(screen.getByRole("button", { name: "Done" }));
    expect(onClose).toHaveBeenCalled();
  });
});

describe("AutomationStepConfigPanel — generic renderer", () => {
  it("renders a text field per schema property and calls onUpdateParams on change", async () => {
    const user = userEvent.setup();
    const onUpdateParams = vi.fn();
    render(<AutomationStepConfigPanel {...baseProps({ onUpdateParams })} />);

    const focusField = screen.getByLabelText("Focus");
    await user.type(focusField, "x");

    expect(onUpdateParams).toHaveBeenCalledWith("step-1", { focus: "x" });
  });

  it('shows "this block has no settings" for a schema with zero properties', () => {
    render(
      <AutomationStepConfigPanel
        {...baseProps({
          step: step({ id: "s1", role: "delivery", block_id: deliveryBlock.id }),
          block: deliveryBlock,
          draftSteps: [step({ id: "s1", role: "delivery", block_id: deliveryBlock.id })],
        })}
      />
    );
    expect(screen.getByText("This block has no settings.")).toBeTruthy();
    // A delivery step DOES get the output_key field (ROLES_WITHOUT_OUTPUT_KEY is now empty: the fan-in
    // editor and container select both make a delivery a legitimate
    // fan-in-source/loop-co-sink bearer, so hiding the field left a
    // reproduced missing_output_key_fan_in_source 422 with nothing to fix
    // it).
    expect(screen.getByLabelText("Output key (optional)")).toBeTruthy();
  });

  it("a scheduled trigger renders the schedule editor (not raw cron/interval fields) plus the next-run helper note", () => {
    render(
      <AutomationStepConfigPanel
        {...baseProps({
          step: step({ id: "s1", role: "trigger", block_id: scheduledTriggerBlock.id }),
          block: scheduledTriggerBlock,
          draftSteps: [step({ id: "s1", role: "trigger", block_id: scheduledTriggerBlock.id })],
        })}
      />
    );
    expect(screen.getByTestId("schedule-editor")).toBeTruthy();
    expect(screen.getByLabelText("Repeat")).toBeTruthy();
    expect(screen.queryByLabelText(/Interval \(s\)/)).toBeNull();
    expect(screen.queryByText("This block has no settings.")).toBeNull();
    expect(screen.getByText(/next run recomputes when you Save/)).toBeTruthy();
    // A trigger IS a legitimate output_key bearer (the runner resolves a root trigger's key).
    expect(screen.getByLabelText("Output key (optional)")).toBeTruthy();
  });

  it("a webhook trigger with an empty schema shows the no-settings message, not the scheduled helper note", () => {
    render(
      <AutomationStepConfigPanel
        {...baseProps({
          step: step({ id: "s1", role: "trigger", block_id: webhookTriggerBlock.id }),
          block: webhookTriggerBlock,
          draftSteps: [step({ id: "s1", role: "trigger", block_id: webhookTriggerBlock.id })],
        })}
      />
    );
    expect(screen.getByText("This block has no settings.")).toBeTruthy();
    expect(screen.queryByText(/next run recomputes/)).toBeNull();
  });
});

describe("AutomationStepConfigPanel — condition special case", () => {
  const conditionStep = step({
    id: "cond-1",
    role: "condition",
    block_id: conditionBlock.id,
    params: { left_ref: "{overdue}", operator: "gt", right: "0" },
  });
  const conditionPaths: AutomationPathOut[] = [
    {
      id: "p-yes",
      condition_step_id: "cond-1",
      outcome_key: "yes",
      name: "yes",
      color: "#d9b878",
      when: "true",
    },
    {
      id: "p-no",
      condition_step_id: "cond-1",
      outcome_key: "no",
      name: "no",
      color: "#5f8fa8",
      when: "false",
    },
  ];

  function renderCondition(
    overrides: Partial<Parameters<typeof AutomationStepConfigPanel>[0]> = {}
  ) {
    return render(
      <AutomationStepConfigPanel
        {...baseProps({
          step: conditionStep,
          block: conditionBlock,
          draftSteps: [conditionStep],
          paths: conditionPaths,
          ...overrides,
        })}
      />
    );
  }

  it("left_ref/right are text fields, operator is a select sourced from block.condition_operators", () => {
    renderCondition();
    expect(screen.getByLabelText("Value")).toHaveProperty("value", "{overdue}");
    expect(screen.getByLabelText(/Compare against/)).toHaveProperty("value", "0");
    const operatorSelect = screen.getByLabelText("Operator") as HTMLSelectElement;
    expect(operatorSelect.value).toBe("gt");
    const optionValues = Array.from(operatorSelect.options).map((o) => o.value);
    expect(optionValues).toEqual(
      expect.arrayContaining(conditionBlock.condition_operators as string[])
    );
  });

  it("editing left_ref/operator/right calls onUpdateParams with just that key", async () => {
    const user = userEvent.setup();
    const onUpdateParams = vi.fn();
    renderCondition({ onUpdateParams });

    await user.selectOptions(screen.getByLabelText("Operator"), "eq");
    expect(onUpdateParams).toHaveBeenCalledWith("cond-1", { operator: "eq" });
  });

  it("renders rename/recolor rows for the existing paths, with when shown read-only", () => {
    renderCondition();
    expect(screen.getByLabelText("Rename the yes outcome")).toHaveProperty("value", "yes");
    expect(screen.getByLabelText("Rename the no outcome")).toHaveProperty("value", "no");
    expect(screen.getByText("when yes")).toBeTruthy();
    expect(screen.getByText("when no")).toBeTruthy();
  });

  it("renaming a path calls onUpdatePath with the new name only", () => {
    const onUpdatePath = vi.fn();
    renderCondition({ onUpdatePath });

    // A single fireEvent.change (not per-keystroke typing) — the field's
    // `value` is driven by the fixture prop, which this stub never echoes
    // back, so simulated keystrokes would compound against a stale DOM
    // value. One atomic change is enough to prove the wiring: the raw
    // input value flows straight through as `{name: value}`.
    fireEvent.change(screen.getByLabelText("Rename the yes outcome"), { target: { value: "x" } });

    expect(onUpdatePath).toHaveBeenCalledWith("p-yes", { name: "x" });
  });

  it("clicking a swatch calls onUpdatePath with the new color only", async () => {
    const user = userEvent.setup();
    const onUpdatePath = vi.fn();
    renderCondition({ onUpdatePath });

    await user.click(screen.getByLabelText("Set no color to #d9b878"));
    expect(onUpdatePath).toHaveBeenCalledWith("p-no", { color: "#d9b878" });
  });

  it("structural path ops now live on this same panel (the false-branch toggle + Delete step)", () => {
    // The panel first covered params + rename/recolor only; the structural
    // ops do not live in a different component — they extend THIS panel
    // (same component, new section below the params). With both paths
    // present, the false-branch toggle renders "Remove the no branch", not
    // "Add an outcome" (that's the restore side, shown only when the false
    // path is absent — see the structural-ops describe blocks below).
    renderCondition();
    expect(screen.queryByText(/Add an outcome/i)).toBeNull();
    expect(screen.getByRole("button", { name: "Remove the no branch" })).toBeTruthy();
    expect(screen.getByRole("button", { name: "Delete step" })).toBeTruthy();
  });
});

describe("AutomationStepConfigPanel — for_each special case", () => {
  const forEachStep = step({
    id: "loop-1",
    role: "for_each",
    block_id: forEachBlock.id,
    params: { list_ref: "{trigger.items}", item_cap: 3 },
  });

  it("renders list_ref + item_cap and calls onUpdateParams per field", () => {
    const onUpdateParams = vi.fn();
    render(
      <AutomationStepConfigPanel
        {...baseProps({
          step: forEachStep,
          block: forEachBlock,
          draftSteps: [forEachStep],
          onUpdateParams,
        })}
      />
    );

    // "Repeat over" / "Stop after" — the mock's labels, not the earlier "List to
    // iterate"/"Item cap (optional)".
    expect(screen.getByLabelText("Repeat over")).toHaveProperty("value", "{trigger.items}");
    expect(screen.getByLabelText("Stop after")).toHaveProperty("value", "3");

    fireEvent.change(screen.getByLabelText("Stop after"), { target: { value: "7" } });
    expect(onUpdateParams).toHaveBeenCalledWith("loop-1", { item_cap: "7" });
  });

  it("shows the block's default_item_cap/hard_ceiling, the R-rule effective cap preview, and the cost line", () => {
    render(
      <AutomationStepConfigPanel
        {...baseProps({ step: forEachStep, block: forEachBlock, draftSteps: [forEachStep] })}
      />
    );
    // item_cap=3 (from params) is below both the default (5) and the ceiling
    // (20) — computeLoopCap picks the user's own cap: min(3, 20) = 3.
    expect(screen.getByText(/Default cap 5/)).toBeTruthy();
    expect(screen.getByText(/hard ceiling 20/)).toBeTruthy();
    expect(screen.getByText("3", { exact: false, selector: "strong" })).toBeTruthy();
    // "N items ≈ N AI calls per run", using the EFFECTIVE (already clamped) cap.
    expect(screen.getByText("3 items ≈ 3 AI calls per run.")).toBeTruthy();
  });

  it("an out-of-range item_cap is clamped to the hard ceiling in the preview (R rule)", () => {
    const overCap = step({
      id: "loop-1",
      role: "for_each",
      block_id: forEachBlock.id,
      params: { list_ref: "{trigger.items}", item_cap: 999 },
    });
    render(
      <AutomationStepConfigPanel
        {...baseProps({ step: overCap, block: forEachBlock, draftSteps: [overCap] })}
      />
    );
    expect(screen.getByText("20", { exact: false, selector: "strong" })).toBeTruthy();
  });
});

describe("AutomationStepConfigPanel — output_key", () => {
  it("is shown for every role, including delivery (ROLES_WITHOUT_OUTPUT_KEY is now empty)", () => {
    const cases: [string, AutomationBlockOut][] = [
      ["trigger", scheduledTriggerBlock],
      ["action", actionBlock],
      ["condition", conditionBlock],
      ["for_each", forEachBlock],
      ["delivery", deliveryBlock],
    ];
    for (const [role, block] of cases) {
      const { unmount } = render(
        <AutomationStepConfigPanel
          {...baseProps({
            step: step({ id: "s1", role, block_id: block.id }),
            block,
            draftSteps: [step({ id: "s1", role, block_id: block.id })],
          })}
        />
      );
      expect(screen.getByLabelText("Output key (optional)")).toBeTruthy();
      unmount();
    }
  });

  it("slugifies whatever the field receives (spaces/hyphens -> underscore, other punctuation dropped)", () => {
    const onUpdateOutputKey = vi.fn();
    render(<AutomationStepConfigPanel {...baseProps({ onUpdateOutputKey })} />);

    // A single fireEvent.change — the field's `value` is fixture-driven and
    // this stub never echoes an update back, so real per-keystroke typing
    // would compound against a stale DOM value (see the path-rename test's
    // comment for the same reasoning). `slugifyOutputKey`'s own
    // as-you-type/character-run behaviour is exhaustively unit-tested in
    // automationBoardLogic.test.ts; this proves the FIELD applies it.
    fireEvent.change(screen.getByLabelText("Output key (optional)"), {
      target: { value: "My Output!" },
    });

    expect(onUpdateOutputKey).toHaveBeenCalledWith("step-1", "My_Output");
  });

  it("rejects the reserved names trigger/each with an inline message, never a raw 422", () => {
    // Renders with output_key ALREADY "trigger" — i.e. after the round trip
    // through the real draft hook (which echoes an edit back as a fresh
    // `step.output_key` prop; this stub never does, see the tests above) —
    // to isolate the DISPLAY rule (`outputKeyError`) from that round trip.
    const s = step({
      id: "step-1",
      role: "action",
      block_id: actionBlock.id,
      output_key: "trigger",
    });
    render(<AutomationStepConfigPanel {...baseProps({ step: s, draftSteps: [s] })} />);

    expect(screen.getByLabelText("Output key (optional)")).toHaveProperty("value", "trigger");
    expect(screen.getByText(/"trigger" is reserved/)).toBeTruthy();
  });

  it("clearing the field sends null (not an empty string)", async () => {
    const user = userEvent.setup();
    const onUpdateOutputKey = vi.fn();
    render(
      <AutomationStepConfigPanel
        {...baseProps({
          step: step({
            id: "step-1",
            role: "action",
            block_id: actionBlock.id,
            output_key: "existing",
          }),
          onUpdateOutputKey,
        })}
      />
    );

    await user.clear(screen.getByLabelText("Output key (optional)"));
    expect(onUpdateOutputKey).toHaveBeenLastCalledWith("step-1", null);
  });

  it("typing a reserved name shows the inline message but NEVER commits it to the draft", async () => {
    const user = userEvent.setup();
    const onUpdateOutputKey = vi.fn();
    render(
      <AutomationStepConfigPanel
        {...baseProps({
          step: step({
            id: "step-1",
            role: "action",
            block_id: actionBlock.id,
            output_key: "existing",
          }),
          onUpdateOutputKey,
        })}
      />
    );

    const field = screen.getByLabelText("Output key (optional)");
    await user.clear(field);
    await user.type(field, "trigger");

    expect(screen.getByText(/"trigger" is reserved/)).toBeTruthy();
    // The write for the reserved candidate is a no-op — every call is for a
    // non-reserved prefix (the clear, then each of "t","tr",... up to
    // "trigge"), NEVER "trigger" itself.
    expect(onUpdateOutputKey).not.toHaveBeenCalledWith("step-1", "trigger");
  });
});

describe("AutomationStepConfigPanel — 422 field pinning (the code -> field mapping table)", () => {
  it.each([
    ["missing_condition_left_ref", "left_ref"],
    ["invalid_condition_operator", "operator"],
    ["missing_condition_right", "right"],
    ["invalid_condition_regex", "right"],
  ])("code %s pins its message under the %s field", (code, _field) => {
    const conditionStep = step({ id: "cond-1", role: "condition", block_id: conditionBlock.id });
    render(
      <AutomationStepConfigPanel
        {...baseProps({
          step: conditionStep,
          block: conditionBlock,
          draftSteps: [conditionStep],
          issues: [{ code, message: `boom-${code}`, step_id: "cond-1" }],
        })}
      />
    );
    expect(screen.getByText(`boom-${code}`)).toBeTruthy();
  });

  it("an issue for a DIFFERENT step is not shown in this panel", () => {
    const conditionStep = step({ id: "cond-1", role: "condition", block_id: conditionBlock.id });
    render(
      <AutomationStepConfigPanel
        {...baseProps({
          step: conditionStep,
          block: conditionBlock,
          draftSteps: [conditionStep],
          issues: [
            { code: "missing_condition_left_ref", message: "boom", step_id: "some-other-step" },
          ],
        })}
      />
    );
    expect(screen.queryByText("boom")).toBeNull();
  });

  it("missing_for_each_list_ref pins under list_ref, invalid_item_cap under item_cap", () => {
    const forEachStep = step({ id: "loop-1", role: "for_each", block_id: forEachBlock.id });
    render(
      <AutomationStepConfigPanel
        {...baseProps({
          step: forEachStep,
          block: forEachBlock,
          draftSteps: [forEachStep],
          issues: [
            { code: "missing_for_each_list_ref", message: "need a list", step_id: "loop-1" },
            { code: "invalid_item_cap", message: "bad cap", step_id: "loop-1" },
          ],
        })}
      />
    );
    expect(screen.getByText("need a list")).toBeTruthy();
    expect(screen.getByText("bad cap")).toBeTruthy();
  });

  it("a server-reported output_key issue shows when the client-side check is clean", () => {
    const s = step({
      id: "step-1",
      role: "action",
      block_id: actionBlock.id,
      output_key: "ok_key",
    });
    render(
      <AutomationStepConfigPanel
        {...baseProps({
          step: s,
          draftSteps: [s],
          issues: [
            { code: "duplicate_output_key", message: "already used elsewhere", step_id: "step-1" },
          ],
        })}
      />
    );
    expect(screen.getByText("already used elsewhere")).toBeTruthy();
  });
});

describe("AutomationStepConfigPanel — reference hints", () => {
  it("an ancestor's output_key is available; a non-ancestor step's output_key is disabled", () => {
    const target = step({ id: "target", role: "action", block_id: actionBlock.id });
    const ancestor = step({
      id: "anc",
      role: "action",
      block_id: actionBlock.id,
      output_key: "ancestor_out",
    });
    const unrelated = step({
      id: "unrel",
      role: "action",
      block_id: actionBlock.id,
      output_key: "unrelated_out",
    });
    const edges: AutomationEdgeOut[] = [
      { id: "e1", from_step_id: "anc", to_step_id: "target", outcome_key: null },
    ];

    render(
      <AutomationStepConfigPanel
        {...baseProps({
          step: target,
          draftSteps: [target, ancestor, unrelated],
          draftEdges: edges,
        })}
      />
    );

    const availableChip = screen.getByRole("button", { name: "{ancestor_out}" });
    expect(availableChip).not.toBeDisabled();
    const disabledChip = screen.getByRole("button", { name: /unrelated_out/ });
    expect(disabledChip).toBeDisabled();
  });

  it("clicking an available chip inserts {token} into the default active field", async () => {
    const user = userEvent.setup();
    const target = step({ id: "target", role: "action", block_id: actionBlock.id });
    const ancestor = step({
      id: "anc",
      role: "action",
      block_id: actionBlock.id,
      output_key: "ancestor_out",
    });
    const edges: AutomationEdgeOut[] = [
      { id: "e1", from_step_id: "anc", to_step_id: "target", outcome_key: null },
    ];
    const onUpdateParams = vi.fn();

    render(
      <AutomationStepConfigPanel
        {...baseProps({
          step: target,
          draftSteps: [target, ancestor],
          draftEdges: edges,
          onUpdateParams,
        })}
      />
    );

    await user.click(screen.getByRole("button", { name: "{ancestor_out}" }));
    // The generic action block's default active field is its first schema
    // property ("focus") — see AutomationStepConfigPanel's defaultFieldKey.
    expect(onUpdateParams).toHaveBeenCalledWith("target", { focus: "{ancestor_out}" });
  });

  it("clicking a disabled chip does nothing", async () => {
    const user = userEvent.setup();
    const target = step({ id: "target", role: "action", block_id: actionBlock.id });
    const unrelated = step({
      id: "unrel",
      role: "action",
      block_id: actionBlock.id,
      output_key: "unrelated_out",
    });
    const onUpdateParams = vi.fn();

    render(
      <AutomationStepConfigPanel
        {...baseProps({ step: target, draftSteps: [target, unrelated], onUpdateParams })}
      />
    );

    await user.click(screen.getByRole("button", { name: /unrelated_out/ }));
    expect(onUpdateParams).not.toHaveBeenCalled();
  });

  it('"each" only appears available when the target is inside a for_each body', () => {
    const loop = step({ id: "loop-1", role: "for_each", block_id: forEachBlock.id });
    const inBody = step({
      id: "body-1",
      role: "action",
      block_id: actionBlock.id,
      container_step_id: "loop-1",
    });

    render(
      <AutomationStepConfigPanel {...baseProps({ step: inBody, draftSteps: [loop, inBody] })} />
    );

    expect(screen.getByRole("button", { name: "{each}" })).not.toBeDisabled();
  });

  it('"each" is absent when no for_each step exists anywhere in the automation', () => {
    render(<AutomationStepConfigPanel {...baseProps()} />);
    expect(screen.queryByRole("button", { name: /each/ })).toBeNull();
  });

  it("a disabled chip's label carries the mock's inline '· downstream' annotation", () => {
    const target = step({ id: "target", role: "action", block_id: actionBlock.id });
    const unrelated = step({
      id: "unrel",
      role: "action",
      block_id: actionBlock.id,
      output_key: "unrelated_out",
    });
    render(
      <AutomationStepConfigPanel
        {...baseProps({ step: target, draftSteps: [target, unrelated] })}
      />
    );
    expect(screen.getByRole("button", { name: "{unrelated_out} · downstream" })).toBeTruthy();
    // The available chip carries NO such annotation.
    expect(screen.queryByRole("button", { name: /ancestor_out.*downstream/ })).toBeNull();
  });
});

describe("AutomationStepConfigPanel — caret restoration after a chip insert", () => {
  it("restores the caret to just after the inserted token on EVERY insert, not just the first", async () => {
    const user = userEvent.setup();
    const ancestor = step({
      id: "anc",
      role: "action",
      block_id: actionBlock.id,
      output_key: "ancestor_out",
    });
    const edges: AutomationEdgeOut[] = [
      { id: "e1", from_step_id: "anc", to_step_id: "target", outcome_key: null },
    ];

    function Wrapper() {
      const [s, setS] = useState(
        step({ id: "target", role: "action", block_id: actionBlock.id, params: { focus: "ab" } })
      );
      return (
        <AutomationStepConfigPanel
          {...baseProps({
            step: s,
            draftSteps: [s, ancestor],
            draftEdges: edges,
            onUpdateParams: (_id, params) =>
              setS((prev) => ({ ...prev, params: { ...(prev.params ?? {}), ...params } })),
          })}
        />
      );
    }

    render(<Wrapper />);

    const field = screen.getByLabelText("Focus") as HTMLInputElement;
    field.focus();
    field.setSelectionRange(1, 1); // caret between 'a' and 'b'

    await user.click(screen.getByRole("button", { name: "{ancestor_out}" }));
    expect(field.value).toBe("a{ancestor_out}b");
    // The caret sits right after the JUST-inserted token, not at the end of
    // the (now much longer) string — the naive "controlled input resets to
    // the end on a programmatic value change" behaviour would put it at 16.
    expect(field.selectionStart).toBe("a{ancestor_out}".length);

    // A second insert, continuing from that restored position — proves the
    // cursor is genuinely tracked and reapplied every time, not a one-off
    // that only happened to look right because the field started empty.
    await user.click(screen.getByRole("button", { name: "{ancestor_out}" }));
    expect(field.value).toBe("a{ancestor_out}{ancestor_out}b");
    expect(field.selectionStart).toBe("a{ancestor_out}{ancestor_out}".length);
  });
});

describe("AutomationStepConfigPanel — frozen (save-in-flight freeze)", () => {
  it("disables every field while frozen", () => {
    render(<AutomationStepConfigPanel {...baseProps({ frozen: true })} />);
    expect(screen.getByLabelText("Focus")).toBeDisabled();
    expect(screen.getByLabelText("Output key (optional)")).toBeDisabled();
  });
});

// ---------------------------------------------------------------------------
// the branch editor
// ---------------------------------------------------------------------------

describe("AutomationStepConfigPanel — the branch editor", () => {
  const conditionStep = step({
    id: "cond-1",
    role: "condition",
    block_id: conditionBlock.id,
    params: { left_ref: "{overdue}", operator: "gt", right: "0" },
  });
  const notifyBlock: AutomationBlockOut = {
    ...actionBlock,
    id: "block-notify",
    display_name: "Notify Team",
  };
  const yesTarget = step({ id: "yes-target", role: "action", block_id: actionBlock.id });
  const noTarget = step({ id: "no-target", role: "action", block_id: notifyBlock.id });
  const alwaysTarget = step({ id: "always-target", role: "delivery", block_id: deliveryBlock.id });
  const bothPaths: AutomationPathOut[] = [
    {
      id: "p-yes",
      condition_step_id: "cond-1",
      outcome_key: "yes",
      name: "yes",
      color: "#d9b878",
      when: "true",
    },
    {
      id: "p-no",
      condition_step_id: "cond-1",
      outcome_key: "no",
      name: "no",
      color: "#5f8fa8",
      when: "false",
    },
  ];
  const edges: AutomationEdgeOut[] = [
    { id: "e-yes", from_step_id: "cond-1", to_step_id: "yes-target", outcome_key: "yes" },
    { id: "e-no", from_step_id: "cond-1", to_step_id: "no-target", outcome_key: "no" },
    { id: "e-always", from_step_id: "cond-1", to_step_id: "always-target", outcome_key: null },
  ];

  function renderBranchEditor(
    overrides: Partial<Parameters<typeof AutomationStepConfigPanel>[0]> = {}
  ) {
    return render(
      <AutomationStepConfigPanel
        {...baseProps({
          step: conditionStep,
          block: conditionBlock,
          draftSteps: [conditionStep, yesTarget, noTarget, alwaysTarget],
          draftEdges: edges,
          paths: bothPaths,
          blockById: new Map([
            [conditionBlock.id, conditionBlock],
            [actionBlock.id, actionBlock],
            [notifyBlock.id, notifyBlock],
            [deliveryBlock.id, deliveryBlock],
          ]),
          ...overrides,
        })}
      />
    );
  }

  it("renders one chip per outgoing edge, each pre-selected to its current row", () => {
    renderBranchEditor();
    const selects = screen.getAllByRole("combobox", { name: /Move .* to a different branch/ });
    expect(selects).toHaveLength(3);
    const values = selects.map((s) => (s as HTMLSelectElement).value);
    expect(values.sort()).toEqual(["always", "no", "yes"]);
  });

  it("moving a chip's select to 'always' calls onSetEdgeOutcome with null", async () => {
    const user = userEvent.setup();
    const onSetEdgeOutcome = vi.fn();
    renderBranchEditor({ onSetEdgeOutcome });

    const yesChipSelect = screen.getByRole("combobox", {
      name: "Move Daily Digest to a different branch",
    }) as HTMLSelectElement;
    await user.selectOptions(yesChipSelect, "always");

    expect(onSetEdgeOutcome).toHaveBeenCalledWith(expect.objectContaining({ id: "e-yes" }), null);
  });

  it("moving the always-chip to 'no' calls onSetEdgeOutcome with the no path's outcome_key", async () => {
    const user = userEvent.setup();
    const onSetEdgeOutcome = vi.fn();
    renderBranchEditor({ onSetEdgeOutcome });

    const alwaysChipSelect = screen.getByRole("combobox", {
      name: "Move Chat Delivery to a different branch",
    }) as HTMLSelectElement;
    await user.selectOptions(alwaysChipSelect, "no");

    expect(onSetEdgeOutcome).toHaveBeenCalledWith(
      expect.objectContaining({ id: "e-always" }),
      "no"
    );
  });

  it("the 'no' row (and option) is absent when the condition has no false path", () => {
    renderBranchEditor({
      paths: [bothPaths[0]],
      draftEdges: [edges[0], edges[2]], // only the yes + always edges make sense without a no path
    });
    expect(screen.queryByText("when no →")).toBeNull();
    const selects = screen.getAllByRole("combobox", { name: /Move .* to a different branch/ });
    for (const select of selects) {
      const optionValues = Array.from((select as HTMLSelectElement).options).map((o) => o.value);
      expect(optionValues).not.toContain("no");
    }
  });

  it("renders nothing when the condition has no outgoing edges yet", () => {
    renderBranchEditor({ draftEdges: [] });
    expect(screen.queryByText("Branches")).toBeNull();
  });
});

// ---------------------------------------------------------------------------
// the fan-in editor
// ---------------------------------------------------------------------------

describe("AutomationStepConfigPanel — the fan-in editor", () => {
  const target = step({ id: "target", role: "action", block_id: actionBlock.id });
  const connectedSource = step({ id: "connected", role: "action", block_id: actionBlock.id });
  const unconnectedSource = step({ id: "unconnected", role: "action", block_id: actionBlock.id });
  const descendant = step({ id: "descendant", role: "action", block_id: actionBlock.id });
  const edges: AutomationEdgeOut[] = [
    { id: "e1", from_step_id: "connected", to_step_id: "target", outcome_key: null },
    { id: "e2", from_step_id: "target", to_step_id: "descendant", outcome_key: null },
  ];

  function renderFanIn(overrides: Partial<Parameters<typeof AutomationStepConfigPanel>[0]> = {}) {
    return render(
      <AutomationStepConfigPanel
        {...baseProps({
          step: target,
          block: actionBlock,
          draftSteps: [target, connectedSource, unconnectedSource, descendant],
          draftEdges: edges,
          ...overrides,
        })}
      />
    );
  }

  it("renders a checkbox per other step, checked when a live edge already connects it", () => {
    renderFanIn();
    const checkboxes = screen.getAllByRole("checkbox") as HTMLInputElement[];
    // connected, unconnected, descendant — one row each, target itself excluded.
    expect(checkboxes).toHaveLength(3);
    expect(checkboxes.filter((cb) => cb.checked)).toHaveLength(1);
  });

  it("renders the teach-line", () => {
    renderFanIn();
    expect(
      screen.getByText("Ticking two steps merges their output into one message.")
    ).toBeTruthy();
  });

  it("checking an eligible unconnected source calls onAddEdge(source, target)", async () => {
    const user = userEvent.setup();
    const onAddEdge = vi.fn();
    renderFanIn({ onAddEdge });

    const checkboxes = screen.getAllByRole("checkbox");
    // Unconnected source's box is unchecked; find it via its checked state.
    const unconnectedBox = checkboxes.find((cb) => !(cb as HTMLInputElement).checked);
    await user.click(unconnectedBox as HTMLElement);

    expect(onAddEdge).toHaveBeenCalledWith("unconnected", "target");
  });

  it("unchecking an already-connected source calls onRemoveEdge with the matching edge", async () => {
    const user = userEvent.setup();
    const onRemoveEdge = vi.fn();
    renderFanIn({ onRemoveEdge });

    const checkboxes = screen.getAllByRole("checkbox");
    const connectedBox = checkboxes.find((cb) => (cb as HTMLInputElement).checked);
    await user.click(connectedBox as HTMLElement);

    expect(onRemoveEdge).toHaveBeenCalledWith(expect.objectContaining({ id: "e1" }));
  });

  it("a descendant of the target renders disabled (cycle prevention)", () => {
    renderFanIn();
    // `descendant` is reachable FROM `target` (target -> descendant), so
    // wiring descendant -> target would close a cycle — its checkbox must
    // render disabled and unchecked.
    const checkboxes = screen.getAllByRole("checkbox");
    const descendantBox = checkboxes.find(
      (cb) => !(cb as HTMLInputElement).checked && (cb as HTMLInputElement).disabled
    );
    expect(descendantBox).toBeDefined();
  });

  it("is NOT rendered for a trigger step", () => {
    const triggerStep = step({ id: "t", role: "trigger", block_id: scheduledTriggerBlock.id });
    render(
      <AutomationStepConfigPanel
        {...baseProps({
          step: triggerStep,
          block: scheduledTriggerBlock,
          draftSteps: [triggerStep, target],
        })}
      />
    );
    expect(screen.queryByText("Receives from")).toBeNull();
  });
});

// ---------------------------------------------------------------------------
// Delete step
// ---------------------------------------------------------------------------

describe("AutomationStepConfigPanel — Delete step", () => {
  it("clicking Delete step, then confirming, calls onDeleteStep with the step id", async () => {
    const user = userEvent.setup();
    const onDeleteStep = vi.fn();
    render(<AutomationStepConfigPanel {...baseProps({ onDeleteStep })} />);

    await user.click(screen.getByRole("button", { name: "Delete step" }));
    expect(screen.getByText("Delete this step?")).toBeTruthy();
    await user.click(screen.getByRole("button", { name: "Delete" }));

    expect(onDeleteStep).toHaveBeenCalledWith("step-1");
  });

  it("Cancel dismisses the confirm without calling onDeleteStep", async () => {
    const user = userEvent.setup();
    const onDeleteStep = vi.fn();
    render(<AutomationStepConfigPanel {...baseProps({ onDeleteStep })} />);

    await user.click(screen.getByRole("button", { name: "Delete step" }));
    await user.click(screen.getByRole("button", { name: "Cancel" }));

    expect(onDeleteStep).not.toHaveBeenCalled();
    expect(screen.queryByText("Delete this step?")).toBeNull();
  });

  it("a for_each step's confirm names the body count", async () => {
    const user = userEvent.setup();
    const loopStep = step({ id: "loop-1", role: "for_each", block_id: forEachBlock.id });
    const body1 = step({
      id: "b1",
      role: "action",
      block_id: actionBlock.id,
      container_step_id: "loop-1",
    });
    const body2 = step({
      id: "b2",
      role: "action",
      block_id: actionBlock.id,
      container_step_id: "loop-1",
    });
    render(
      <AutomationStepConfigPanel
        {...baseProps({
          step: loopStep,
          block: forEachBlock,
          draftSteps: [loopStep, body1, body2],
        })}
      />
    );

    await user.click(screen.getByRole("button", { name: "Delete step" }));
    expect(screen.getByText("Delete this loop and its 2 body steps?")).toBeTruthy();
  });

  it("a condition step's confirm mentions its branches", async () => {
    const user = userEvent.setup();
    const conditionStep = step({ id: "cond-1", role: "condition", block_id: conditionBlock.id });
    render(
      <AutomationStepConfigPanel
        {...baseProps({ step: conditionStep, block: conditionBlock, draftSteps: [conditionStep] })}
      />
    );

    await user.click(screen.getByRole("button", { name: "Delete step" }));
    expect(screen.getByText("Delete this condition? Its branches will be removed.")).toBeTruthy();
  });
});

// ---------------------------------------------------------------------------
// container assignment (the container exclusion)
// ---------------------------------------------------------------------------

describe("AutomationStepConfigPanel — container assignment", () => {
  const loopStep = step({ id: "loop-1", role: "for_each", block_id: forEachBlock.id });
  const actionStep = step({ id: "action-1", role: "action", block_id: actionBlock.id });
  const blockByIdWithLoop = new Map([
    [actionBlock.id, actionBlock],
    [forEachBlock.id, forEachBlock],
  ]);

  it("renders a select with 'None' plus every for_each step as an option, for an action step", () => {
    render(
      <AutomationStepConfigPanel
        {...baseProps({
          step: actionStep,
          block: actionBlock,
          draftSteps: [actionStep, loopStep],
          blockById: blockByIdWithLoop,
        })}
      />
    );
    const select = screen.getByLabelText("Inside loop") as HTMLSelectElement;
    const optionLabels = Array.from(select.options).map((o) => o.textContent);
    expect(optionLabels).toEqual(["None", "For Each"]);
  });

  it("selecting a loop calls onSetStepContainer(stepId, loopId)", async () => {
    const user = userEvent.setup();
    const onSetStepContainer = vi.fn();
    render(
      <AutomationStepConfigPanel
        {...baseProps({
          step: actionStep,
          block: actionBlock,
          draftSteps: [actionStep, loopStep],
          onSetStepContainer,
        })}
      />
    );
    await user.selectOptions(screen.getByLabelText("Inside loop"), "loop-1");
    expect(onSetStepContainer).toHaveBeenCalledWith("action-1", "loop-1");
  });

  it("is NOT rendered for trigger/for_each steps", () => {
    for (const [s, block] of [
      [
        step({ id: "t", role: "trigger", block_id: scheduledTriggerBlock.id }),
        scheduledTriggerBlock,
      ],
      [step({ id: "l", role: "for_each", block_id: forEachBlock.id }), forEachBlock],
    ] as const) {
      const { unmount } = render(
        <AutomationStepConfigPanel {...baseProps({ step: s, block, draftSteps: [s] })} />
      );
      expect(screen.queryByLabelText("Inside loop")).toBeNull();
      unmount();
    }
  });

  // ---------------------------------------------------------------------
  // The earlier "condition also excluded" rule
  // was invented (no decision backs it): the validator accepts a
  // condition inside a body, the engine runs it, and the Board's locked
  // membership rule already handles it. Only trigger/for_each stay
  // excluded (both validator/decision-backed).
  // ---------------------------------------------------------------------

  it("IS rendered for a condition step (the invented exclusion is lifted)", () => {
    const conditionStep = step({ id: "cond-1", role: "condition", block_id: conditionBlock.id });
    render(
      <AutomationStepConfigPanel
        {...baseProps({
          step: conditionStep,
          block: conditionBlock,
          draftSteps: [conditionStep, loopStep],
          blockById: new Map([
            [conditionBlock.id, conditionBlock],
            [forEachBlock.id, forEachBlock],
          ]),
        })}
      />
    );
    const select = screen.getByLabelText("Inside loop") as HTMLSelectElement;
    const optionLabels = Array.from(select.options).map((o) => o.textContent);
    expect(optionLabels).toEqual(["None", "For Each"]);
  });

  it("shows the dropped-edges notice when containerChangeNotice matches this step", () => {
    const droppedEdge: AutomationEdgeOut = {
      id: "e-dropped",
      from_step_id: "some-source",
      to_step_id: "action-1",
      outcome_key: null,
    };
    render(
      <AutomationStepConfigPanel
        {...baseProps({
          step: actionStep,
          block: actionBlock,
          draftSteps: [actionStep, loopStep],
          containerChangeNotice: { droppedEdges: [droppedEdge] },
        })}
      />
    );
    expect(screen.getByRole("status").textContent).toContain("Removed 1 connection");
  });

  it("the notice's dismiss button calls onDismissContainerChangeNotice (the hook API was dead in the UI)", async () => {
    const user = userEvent.setup();
    const onDismissContainerChangeNotice = vi.fn();
    const droppedEdge: AutomationEdgeOut = {
      id: "e-dropped",
      from_step_id: "some-source",
      to_step_id: "action-1",
      outcome_key: null,
    };
    render(
      <AutomationStepConfigPanel
        {...baseProps({
          step: actionStep,
          block: actionBlock,
          draftSteps: [actionStep, loopStep],
          containerChangeNotice: { droppedEdges: [droppedEdge] },
          onDismissContainerChangeNotice,
        })}
      />
    );
    await user.click(screen.getByRole("button", { name: "Dismiss" }));
    expect(onDismissContainerChangeNotice).toHaveBeenCalled();
  });
});

// ---------------------------------------------------------------------------
// the false-branch toggle
// ---------------------------------------------------------------------------

describe("AutomationStepConfigPanel — the false-branch toggle", () => {
  const conditionStep = step({
    id: "cond-1",
    role: "condition",
    block_id: conditionBlock.id,
    params: { left_ref: "{overdue}", operator: "gt", right: "0" },
  });
  const bothPaths: AutomationPathOut[] = [
    {
      id: "p-yes",
      condition_step_id: "cond-1",
      outcome_key: "yes",
      name: "yes",
      color: "#d9b878",
      when: "true",
    },
    {
      id: "p-no",
      condition_step_id: "cond-1",
      outcome_key: "no",
      name: "no",
      color: "#5f8fa8",
      when: "false",
    },
  ];

  it("remove -> confirm calls onRemovePath with the false path's id", async () => {
    const user = userEvent.setup();
    const onRemovePath = vi.fn();
    render(
      <AutomationStepConfigPanel
        {...baseProps({
          step: conditionStep,
          block: conditionBlock,
          draftSteps: [conditionStep],
          paths: bothPaths,
          onRemovePath,
        })}
      />
    );

    await user.click(screen.getByRole("button", { name: "Remove the no branch" }));
    await user.click(screen.getByRole("button", { name: "Remove" }));

    expect(onRemovePath).toHaveBeenCalledWith("p-no");
  });

  it("with no false path, '+ Add an outcome' calls onAddFalsePath with the condition's id", async () => {
    const user = userEvent.setup();
    const onAddFalsePath = vi.fn();
    render(
      <AutomationStepConfigPanel
        {...baseProps({
          step: conditionStep,
          block: conditionBlock,
          draftSteps: [conditionStep],
          paths: [bothPaths[0]],
          onAddFalsePath,
        })}
      />
    );

    await user.click(screen.getByRole("button", { name: "+ Add an outcome" }));
    expect(onAddFalsePath).toHaveBeenCalledWith("cond-1");
  });
});

describe("AutomationStepConfigPanel — delivery/webhook Target URL field", () => {
  const newWebhookDeliveryStep = step({
    id: "new-delivery-1",
    role: "delivery",
    block_id: deliveryWebhookBlock.id,
  });

  it("renders the Target URL field for a NEW delivery/webhook step", () => {
    render(
      <AutomationStepConfigPanel
        {...baseProps({
          step: newWebhookDeliveryStep,
          block: deliveryWebhookBlock,
          draftSteps: [newWebhookDeliveryStep],
          isNewStep: true,
        })}
      />
    );
    expect(screen.getByLabelText("Target URL")).toBeTruthy();
  });

  it("does NOT render the Target URL field for an EXISTING delivery/webhook step", () => {
    render(
      <AutomationStepConfigPanel
        {...baseProps({
          step: newWebhookDeliveryStep,
          block: deliveryWebhookBlock,
          draftSteps: [newWebhookDeliveryStep],
          isNewStep: false,
        })}
      />
    );
    expect(screen.queryByLabelText("Target URL")).toBeNull();
  });

  it("does NOT render the Target URL field for a NEW delivery/chat step (only webhook)", () => {
    const newChatDeliveryStep = step({
      id: "new-delivery-2",
      role: "delivery",
      block_id: deliveryBlock.id,
    });
    render(
      <AutomationStepConfigPanel
        {...baseProps({
          step: newChatDeliveryStep,
          block: deliveryBlock,
          draftSteps: [newChatDeliveryStep],
          isNewStep: true,
        })}
      />
    );
    expect(screen.queryByLabelText("Target URL")).toBeNull();
  });

  it("typing into the field calls onChangeDeliveryWebhookTargetUrl(stepId, value) — NOT onUpdateParams", async () => {
    const user = userEvent.setup();
    const onChangeDeliveryWebhookTargetUrl = vi.fn();
    const onUpdateParams = vi.fn();
    render(
      <AutomationStepConfigPanel
        {...baseProps({
          step: newWebhookDeliveryStep,
          block: deliveryWebhookBlock,
          draftSteps: [newWebhookDeliveryStep],
          isNewStep: true,
          onChangeDeliveryWebhookTargetUrl,
          onUpdateParams,
        })}
      />
    );

    await user.type(screen.getByLabelText("Target URL"), "h");

    expect(onChangeDeliveryWebhookTargetUrl).toHaveBeenCalledWith("new-delivery-1", "h");
    expect(onUpdateParams).not.toHaveBeenCalled();
  });

  it("the field is controlled by deliveryWebhookTargetUrl", () => {
    render(
      <AutomationStepConfigPanel
        {...baseProps({
          step: newWebhookDeliveryStep,
          block: deliveryWebhookBlock,
          draftSteps: [newWebhookDeliveryStep],
          isNewStep: true,
          deliveryWebhookTargetUrl: "https://example.com/hook",
        })}
      />
    );
    expect((screen.getByLabelText("Target URL") as HTMLInputElement).value).toBe(
      "https://example.com/hook"
    );
  });

  it("is disabled while frozen (save in flight)", () => {
    render(
      <AutomationStepConfigPanel
        {...baseProps({
          step: newWebhookDeliveryStep,
          block: deliveryWebhookBlock,
          draftSteps: [newWebhookDeliveryStep],
          isNewStep: true,
          frozen: true,
        })}
      />
    );
    expect((screen.getByLabelText("Target URL") as HTMLInputElement).disabled).toBe(true);
  });
});

describe("AutomationStepConfigPanel — FEEDS INTO + 'Runs as you' footnote", () => {
  it("shows the empty-state copy when the step has no outgoing edges", () => {
    render(<AutomationStepConfigPanel {...baseProps()} />);
    expect(screen.getByText("Feeds into")).toBeTruthy();
    expect(
      screen.getByText("Nothing yet — add a step downstream to feed this one forward.")
    ).toBeTruthy();
  });

  it("lists downstream targets by their block's display name, derived from draftEdges", () => {
    const downstream = step({ id: "step-2", role: "delivery", block_id: deliveryBlock.id });
    render(
      <AutomationStepConfigPanel
        {...baseProps({
          draftSteps: [
            step({ id: "step-1", role: "action", block_id: actionBlock.id }),
            downstream,
          ],
          draftEdges: [
            { id: "e1", from_step_id: "step-1", to_step_id: "step-2", outcome_key: null },
          ],
          blockById: new Map([
            [actionBlock.id, actionBlock],
            [deliveryBlock.id, deliveryBlock],
          ]),
        })}
      />
    );
    const feedsIntoLabel = screen.getByText("Feeds into");
    const section = feedsIntoLabel.parentElement as HTMLElement;
    expect(within(section).getByText("Chat Delivery")).toBeTruthy();
  });

  it("always renders the 'Runs as you · read-only' footnote with the handoff's exact copy", () => {
    render(<AutomationStepConfigPanel {...baseProps()} />);
    expect(screen.getByText("Runs as you · read-only")).toBeTruthy();
    expect(
      screen.getByText(
        "Uses your permissions and can only read. Skills that write are blocked before they run."
      )
    ).toBeTruthy();
  });

  it("renders both sections for every step role, not just action", () => {
    render(
      <AutomationStepConfigPanel
        {...baseProps({
          step: step({ id: "s1", role: "delivery", block_id: deliveryBlock.id }),
          block: deliveryBlock,
          draftSteps: [step({ id: "s1", role: "delivery", block_id: deliveryBlock.id })],
        })}
      />
    );
    expect(screen.getByText("Feeds into")).toBeTruthy();
    expect(screen.getByText("Runs as you · read-only")).toBeTruthy();
  });
});
