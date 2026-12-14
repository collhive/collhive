/**
 * Sociable tests for the graph-backed Board. No external seams here at all — pure rendering + click
 * handlers over fixture `AutomationOut` data, so nothing is mocked.
 */
import type { AutomationBlockOut, AutomationOut } from "@collhive/types";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useState } from "react";
import { describe, expect, it, vi } from "vitest";
import AutomationBoard from "./AutomationBoard";

const scheduledTriggerBlock: AutomationBlockOut = {
  id: "block-trigger-scheduled",
  kind: "trigger",
  subtype: "scheduled",
  display_name: "Scheduled",
  description: null,
  parameter_schema: {},
  max_autonomy: null,
};

const webhookTriggerBlock: AutomationBlockOut = {
  id: "block-trigger-webhook",
  kind: "trigger",
  subtype: "webhook",
  display_name: "Netsuite webhook",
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

/** Renders AutomationBoard as a controlled component, owning selection like AutomationsScreen does. */
function renderBoard(automation: AutomationOut, blocks: Map<string, AutomationBlockOut>) {
  function Wrapper() {
    const [selectedStepId, setSelectedStepId] = useState<string | null>(null);
    return (
      <AutomationBoard
        automation={automation}
        blockById={blocks}
        selectedStepId={selectedStepId}
        onSelectStep={setSelectedStepId}
      />
    );
  }
  return render(<Wrapper />);
}

const linearAutomation: AutomationOut = {
  id: "auto-linear",
  display_name: "Daily Digest",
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
      params: { cron: "0 8 * * *" },
    },
    {
      id: "step-action",
      block_id: actionBlock.id,
      role: "action",
      position: 0,
      params: {},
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
    { id: "e1", from_step_id: "step-trigger", to_step_id: "step-action", outcome_key: null },
    { id: "e2", from_step_id: "step-action", to_step_id: "step-delivery", outcome_key: null },
  ],
  paths: [],
} as AutomationOut;

describe("AutomationBoard — linear chain", () => {
  it("renders each step in its correct column with the right subtitle, no borders, and the sparse-state hint", () => {
    renderBoard(linearAutomation, blockById(scheduledTriggerBlock, actionBlock, chatDeliveryBlock));

    expect(screen.getByText("This automation has no branches yet.")).toBeTruthy();

    const trigger = screen.getByText("Scheduled").closest("[data-automation-board-card]");
    expect(trigger).toBeTruthy();
    expect((trigger as HTMLElement).style.borderLeft).toBe("");
    expect(screen.getByText("cron 0 8 * * * · UTC")).toBeTruthy();

    expect(screen.getByText("Draft ageing summary")).toBeTruthy();
    expect(screen.getByText("ai step")).toBeTruthy();

    expect(screen.getByText("Post to AP thread")).toBeTruthy();
    expect(screen.getByText("chat")).toBeTruthy();
  });

  it("shows correct per-column counts (WHEN 1, CHECK 0, DO 1, SEND 1)", () => {
    renderBoard(linearAutomation, blockById(scheduledTriggerBlock, actionBlock, chatDeliveryBlock));
    expect(screen.getByText("WHEN")).toBeTruthy();
    expect(screen.getByText("CHECK")).toBeTruthy();
    expect(screen.getByText("DO")).toBeTruthy();
    expect(screen.getByText("SEND")).toBeTruthy();
    // Two "1"s (WHEN, DO) — check via getAllByText count rather than exact placement.
    expect(screen.getAllByText("1")).toHaveLength(3); // WHEN, DO, SEND
    expect(screen.getByText("0")).toBeTruthy(); // CHECK
  });

  it("falls back to role text when a step's block isn't in the lookup (disabled/unfetched block)", () => {
    renderBoard(linearAutomation, blockById(chatDeliveryBlock)); // trigger + action blocks missing
    expect(screen.getByText("trigger step")).toBeTruthy();
    expect(screen.getByText("action step")).toBeTruthy();
  });
});

const conditionAutomation: AutomationOut = {
  id: "auto-condition",
  display_name: "Invoice watch",
  enabled: true,
  status: "active",
  last_run_at: null,
  last_error: null,
  created_at: "2026-08-01T00:00:00Z",
  updated_at: "2026-08-01T00:00:00Z",
  webhooks: [
    {
      step_id: "step-trigger",
      rotate_token: "step-trigger",
      step_name: "Webhook Trigger",
      url: "",
      auth_mode: "hmac",
    },
  ],
  steps: [
    {
      id: "step-trigger",
      block_id: webhookTriggerBlock.id,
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
    { id: "step-yes", block_id: actionBlock.id, role: "action", position: 0, params: {} },
    { id: "step-no", block_id: actionBlock.id, role: "action", position: 1, params: {} },
    // Fan-in: fed by BOTH branches — must carry no border.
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
    { id: "e1", from_step_id: "step-condition", to_step_id: "step-yes", outcome_key: "yes" },
    { id: "e2", from_step_id: "step-condition", to_step_id: "step-no", outcome_key: "no" },
    { id: "e3", from_step_id: "step-yes", to_step_id: "step-delivery", outcome_key: null },
    { id: "e4", from_step_id: "step-no", to_step_id: "step-delivery", outcome_key: null },
  ],
  paths: [
    {
      id: "path-yes",
      condition_step_id: "step-condition",
      outcome_key: "yes",
      name: "Overdue",
      color: "#d9b878",
      when: "true",
    },
    {
      id: "path-no",
      condition_step_id: "step-condition",
      outcome_key: "no",
      name: "All clear",
      color: "#5f8fa8",
      when: "false",
    },
  ],
} as AutomationOut;

describe("AutomationBoard — condition graph", () => {
  it("renders the condition's mono expression and one outcome chip per branch", () => {
    renderBoard(
      conditionAutomation,
      blockById(webhookTriggerBlock, conditionBlock, actionBlock, chatDeliveryBlock)
    );
    expect(screen.getByText("{overdue} gt 0")).toBeTruthy();
    expect(screen.getByText("yes → Overdue")).toBeTruthy();
    expect(screen.getByText("no → All clear")).toBeTruthy();
  });

  it("colors each branch's card with its path's border-left, and leaves the fan-in join borderless", () => {
    renderBoard(
      conditionAutomation,
      blockById(webhookTriggerBlock, conditionBlock, actionBlock, chatDeliveryBlock)
    );
    const cards = screen.getAllByText("Draft ageing summary");
    expect(cards).toHaveLength(2); // yes + no branches, same block display_name
    const yesCard = cards[0].closest("[data-automation-board-card]") as HTMLElement;
    const noCard = cards[1].closest("[data-automation-board-card]") as HTMLElement;
    // jsdom normalizes hex colors to rgb() on the CSSStyleDeclaration.
    expect(yesCard.style.borderLeft).toBe("3px solid rgb(217, 184, 120)");
    expect(noCard.style.borderLeft).toBe("3px solid rgb(95, 143, 168)");

    const deliveryCard = screen
      .getByText("Post to AP thread")
      .closest("[data-automation-board-card]") as HTMLElement;
    expect(deliveryCard.style.borderLeft).toBe("");
  });

  it("does not show the sparse-state hint once a condition step exists", () => {
    renderBoard(
      conditionAutomation,
      blockById(webhookTriggerBlock, conditionBlock, actionBlock, chatDeliveryBlock)
    );
    expect(screen.queryByText("This automation has no branches yet.")).toBeNull();
  });

  it("derives the webhook trigger subtitle from the trigger step's own webhook credential", () => {
    renderBoard(
      conditionAutomation,
      blockById(webhookTriggerBlock, conditionBlock, actionBlock, chatDeliveryBlock)
    );
    expect(screen.getByText("hmac · signed")).toBeTruthy();
  });
});

const loopAutomation: AutomationOut = {
  id: "auto-loop",
  display_name: "Loop digest",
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
      id: "step-loop",
      block_id: forEachBlock.id,
      role: "for_each",
      position: 0,
      params: { list_ref: "{overdue}", item_cap: 25 },
    },
    {
      id: "step-body-action",
      block_id: actionBlock.id,
      role: "action",
      position: 0,
      params: {},
      container_step_id: "step-loop",
    },
    {
      id: "step-body-delivery",
      block_id: chatDeliveryBlock.id,
      role: "delivery",
      position: 0,
      params: {},
      container_step_id: "step-loop",
    },
  ],
  // Container-only membership —
  // NO edge from "step-loop" into "step-body-action". A loop -> body edge
  // is exactly the malformed shape `graph_runner.py` filters before a run
  // (a body step has no edge connecting it to anything outside its own
  // container); the fixture used to model that malformed shape, which hid
  // that bug entirely. "e2" (body-action -> body-delivery) IS a real
  // body-internal edge and stays.
  edges: [
    { id: "e0", from_step_id: "step-trigger", to_step_id: "step-loop", outcome_key: null },
    {
      id: "e2",
      from_step_id: "step-body-action",
      to_step_id: "step-body-delivery",
      outcome_key: null,
    },
  ],
  paths: [],
} as AutomationOut;

describe("AutomationBoard — loop graph", () => {
  it("renders the loop card in CHECK with the 'for each ... · max N' line", () => {
    renderBoard(
      loopAutomation,
      blockById(scheduledTriggerBlock, forEachBlock, actionBlock, chatDeliveryBlock)
    );
    expect(screen.getByText("For Each")).toBeTruthy();
    const pill = screen.getByText("{overdue}");
    const loopLine = pill.parentElement as HTMLElement;
    expect(loopLine.textContent).toContain("for each");
    expect(loopLine.textContent).toContain("max 25");
  });

  it("renders body cards in their own role columns (DO/SEND), each tagged with a loop chip", () => {
    renderBoard(
      loopAutomation,
      blockById(scheduledTriggerBlock, forEachBlock, actionBlock, chatDeliveryBlock)
    );
    // Body cards render with their normal titles, alongside an "in loop" chip.
    expect(screen.getByText("Draft ageing summary")).toBeTruthy();
    expect(screen.getByText("Post to AP thread")).toBeTruthy();
    expect(screen.getAllByText("in loop")).toHaveLength(2);
  });

  it("a body-of-a-borderless-loop stays borderless — this loop is on no path", () => {
    renderBoard(
      loopAutomation,
      blockById(scheduledTriggerBlock, forEachBlock, actionBlock, chatDeliveryBlock)
    );
    const loopCard = screen.getByText("For Each").closest("[data-automation-board-card]");
    const bodyActionCard = screen
      .getByText("Draft ageing summary")
      .closest("[data-automation-board-card]") as HTMLElement;
    expect((loopCard as HTMLElement).style.borderLeft).toBe("");
    expect(bodyActionCard.style.borderLeft).toBe("");
  });
});

const branchedLoopAutomation: AutomationOut = {
  ...loopAutomation,
  id: "auto-branched-loop",
  display_name: "Branched loop digest",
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
    {
      id: "step-loop",
      block_id: forEachBlock.id,
      role: "for_each",
      position: 0,
      params: { list_ref: "{overdue}", item_cap: 25 },
    },
    {
      id: "step-body-action",
      block_id: actionBlock.id,
      role: "action",
      position: 0,
      params: {},
      container_step_id: "step-loop",
    },
  ],
  // Container-only membership again — no loop -> body edge.
  edges: [
    { id: "e0", from_step_id: "step-trigger", to_step_id: "step-condition", outcome_key: null },
    { id: "e1", from_step_id: "step-condition", to_step_id: "step-loop", outcome_key: "overdue" },
  ],
  paths: [
    {
      id: "path-overdue",
      condition_step_id: "step-condition",
      outcome_key: "overdue",
      name: "Overdue",
      color: "#d9b878",
      when: "true",
    },
  ],
} as AutomationOut;

describe("AutomationBoard — for_each body inherits the loop's own path membership", () => {
  it("a body card carries the SAME border-left color as its (branched) loop card", () => {
    renderBoard(
      branchedLoopAutomation,
      blockById(scheduledTriggerBlock, conditionBlock, forEachBlock, actionBlock)
    );
    const loopCard = screen
      .getByText("For Each")
      .closest("[data-automation-board-card]") as HTMLElement;
    const bodyCard = screen
      .getByText("Draft ageing summary")
      .closest("[data-automation-board-card]") as HTMLElement;
    // jsdom normalizes hex colors to rgb() on the CSSStyleDeclaration.
    expect(loopCard.style.borderLeft).toBe("3px solid rgb(217, 184, 120)");
    expect(bodyCard.style.borderLeft).toBe("3px solid rgb(217, 184, 120)");
  });
});

const conditionInBodyAutomation: AutomationOut = {
  ...loopAutomation,
  id: "auto-condition-in-body",
  display_name: "Condition-in-body digest",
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
    // A condition INSIDE the loop body — no edge from step-loop (container
    // membership only), so it inherits the loop's own (here: empty/
    // borderless) frontier, then refines it via its own branch edges.
    {
      id: "step-body-condition",
      block_id: conditionBlock.id,
      role: "condition",
      position: 0,
      params: { left_ref: "{amount}", operator: "gt", right: "1000" },
      container_step_id: "step-loop",
    },
    {
      id: "step-body-big",
      block_id: actionBlock.id,
      role: "action",
      position: 0,
      params: {},
      container_step_id: "step-loop",
    },
    {
      id: "step-body-small",
      block_id: blockedActionBlock.id,
      role: "action",
      position: 1,
      params: {},
      container_step_id: "step-loop",
    },
  ],
  edges: [
    { id: "e0", from_step_id: "step-trigger", to_step_id: "step-loop", outcome_key: null },
    {
      id: "e1",
      from_step_id: "step-body-condition",
      to_step_id: "step-body-big",
      outcome_key: "big",
    },
    {
      id: "e2",
      from_step_id: "step-body-condition",
      to_step_id: "step-body-small",
      outcome_key: "small",
    },
  ],
  paths: [
    {
      id: "path-big",
      condition_step_id: "step-body-condition",
      outcome_key: "big",
      name: "Big",
      color: "#d9b878",
      when: "true",
    },
    {
      id: "path-small",
      condition_step_id: "step-body-condition",
      outcome_key: "small",
      name: "Small",
      color: "#5f8fa8",
      when: "false",
    },
  ],
} as AutomationOut;

describe("AutomationBoard — a condition inside a loop body refines the inherited frontier", () => {
  it("the body condition itself inherits the loop's borderless frontier, and each of ITS branches gets its own color", () => {
    renderBoard(
      conditionInBodyAutomation,
      blockById(
        scheduledTriggerBlock,
        forEachBlock,
        conditionBlock,
        actionBlock,
        blockedActionBlock
      )
    );
    const bodyConditionCard = screen
      .getByText("{amount} gt 1000")
      .closest("[data-automation-board-card]") as HTMLElement;
    const bigCard = screen
      .getByText("Draft ageing summary")
      .closest("[data-automation-board-card]") as HTMLElement;
    const smallCard = screen
      .getByText("Check payment status")
      .closest("[data-automation-board-card]") as HTMLElement;
    // The loop itself is on no path here — the body condition inherits
    // that empty frontier and so carries no border of its own.
    expect(bodyConditionCard.style.borderLeft).toBe("");
    expect(bigCard.style.borderLeft).toBe("3px solid rgb(217, 184, 120)");
    expect(smallCard.style.borderLeft).toBe("3px solid rgb(95, 143, 168)");
  });
});

describe("AutomationBoard — blocked-write marker", () => {
  it("renders the inline blocked marker only on a step whose blocked_write_tools is non-empty", () => {
    const automation: AutomationOut = {
      ...linearAutomation,
      steps: [
        linearAutomation.steps?.[0] as never,
        {
          id: "step-action-blocked",
          block_id: blockedActionBlock.id,
          role: "action",
          position: 0,
          params: {},
          blocked_write_tools: [
            { server: "ledger", tool: "update", via: "skill", persona_name: null },
          ],
        },
        linearAutomation.steps?.[2] as never,
      ],
    } as AutomationOut;
    renderBoard(
      automation,
      blockById(scheduledTriggerBlock, blockedActionBlock, chatDeliveryBlock)
    );
    expect(screen.getAllByTestId("automation-blocked-marker")).toHaveLength(1);
    expect(screen.getByText("1 tool blocked — writes (read-only)")).toBeTruthy();
  });

  it("names the tools behind the marker — the persona's and the skill's", () => {
    const automation: AutomationOut = {
      ...linearAutomation,
      steps: [
        linearAutomation.steps?.[0] as never,
        {
          id: "step-action-blocked",
          block_id: blockedActionBlock.id,
          role: "action",
          position: 0,
          params: {},
          blocked_write_tools: [
            { server: "invoices", tool: "update", via: "skill", persona_name: null },
            { server: "gmail", tool: "send", via: "persona", persona_name: "Finance" },
          ],
        },
        linearAutomation.steps?.[2] as never,
      ],
    } as AutomationOut;
    renderBoard(
      automation,
      blockById(scheduledTriggerBlock, blockedActionBlock, chatDeliveryBlock)
    );
    expect(screen.getByText("2 tools blocked — writes (read-only)")).toBeTruthy();
    expect(screen.getByText("Finance attaches gmail.send")).toBeTruthy();
    expect(screen.getByText("the skill declares invoices.update")).toBeTruthy();
  });

  it("counts one tool once when several personas attach it, naming them all", () => {
    const automation: AutomationOut = {
      ...linearAutomation,
      steps: [
        linearAutomation.steps?.[0] as never,
        {
          id: "step-action-blocked",
          block_id: blockedActionBlock.id,
          role: "action",
          position: 0,
          params: {},
          blocked_write_tools: [
            { server: "gmail", tool: "send", via: "persona", persona_name: "Finance" },
            { server: "gmail", tool: "send", via: "persona", persona_name: "Sales" },
            { server: "gmail", tool: "send", via: "persona", persona_name: "Ops" },
          ],
        },
        linearAutomation.steps?.[2] as never,
      ],
    } as AutomationOut;
    renderBoard(
      automation,
      blockById(scheduledTriggerBlock, blockedActionBlock, chatDeliveryBlock)
    );
    expect(screen.getByText("1 tool blocked — writes (read-only)")).toBeTruthy();
    expect(screen.getByText("Finance, Sales, Ops attach gmail.send")).toBeTruthy();
  });

  it("shows no blocked marker when blocked_write_tools is empty/absent", () => {
    renderBoard(linearAutomation, blockById(scheduledTriggerBlock, actionBlock, chatDeliveryBlock));
    expect(screen.queryByTestId("automation-blocked-marker")).toBeNull();
  });
});

describe("AutomationBoard — selection", () => {
  it("clicking a card applies the selection ring (accent border + shadow)", async () => {
    const user = userEvent.setup();
    renderBoard(linearAutomation, blockById(scheduledTriggerBlock, actionBlock, chatDeliveryBlock));
    const card = screen
      .getByText("Draft ageing summary")
      .closest("[data-automation-board-card]") as HTMLElement;
    expect(card.style.border).not.toContain("1.5px");

    await user.click(card);
    expect(card.style.border).toBe("1.5px solid var(--color-composer-accent)");
    expect(card.style.boxShadow).toBe("0 0 0 3px var(--color-composer-accent-wash-08)");
  });

  it("clicking a different card moves the selection", async () => {
    const user = userEvent.setup();
    renderBoard(linearAutomation, blockById(scheduledTriggerBlock, actionBlock, chatDeliveryBlock));
    const actionCard = screen
      .getByText("Draft ageing summary")
      .closest("[data-automation-board-card]") as HTMLElement;
    const deliveryCard = screen
      .getByText("Post to AP thread")
      .closest("[data-automation-board-card]") as HTMLElement;

    await user.click(actionCard);
    expect(actionCard.style.border).toContain("1.5px");

    await user.click(deliveryCard);
    expect(deliveryCard.style.border).toContain("1.5px");
    expect(actionCard.style.border).not.toContain("1.5px");
  });

  it("click-away (clicking Board background off any card) deselects", async () => {
    const user = userEvent.setup();
    renderBoard(linearAutomation, blockById(scheduledTriggerBlock, actionBlock, chatDeliveryBlock));
    const card = screen
      .getByText("Draft ageing summary")
      .closest("[data-automation-board-card]") as HTMLElement;
    await user.click(card);
    expect(card.style.border).toContain("1.5px");

    // Click the CHECK column's header — inside the Board, off any card.
    await user.click(screen.getByText("CHECK"));
    expect(card.style.border).not.toContain("1.5px");
  });

  it("Escape-driven deselection: parent-controlled selectedStepId=null clears the ring", () => {
    const onSelectStep = vi.fn();
    const { rerender } = render(
      <AutomationBoard
        automation={linearAutomation}
        blockById={blockById(scheduledTriggerBlock, actionBlock, chatDeliveryBlock)}
        selectedStepId="step-action"
        onSelectStep={onSelectStep}
      />
    );
    const card = screen
      .getByText("Draft ageing summary")
      .closest("[data-automation-board-card]") as HTMLElement;
    expect(card.style.border).toContain("1.5px");

    rerender(
      <AutomationBoard
        automation={linearAutomation}
        blockById={blockById(scheduledTriggerBlock, actionBlock, chatDeliveryBlock)}
        selectedStepId={null}
        onSelectStep={onSelectStep}
      />
    );
    expect(card.style.border).not.toContain("1.5px");
  });
});
