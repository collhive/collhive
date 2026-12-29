/**
 * Sociable tests for the employee's composer of ONE OWN automation: the catalogue scoped to the automation's persona, the "Your
 * skills" picker group (🔒 only you), personal-skill steps (picked, saved
 * with `personal_skill_id`, echoed on existing steps, broken when the skill
 * was deleted), the standing issue markers, and the write-preview wording
 * ("can make changes", not "blocked").
 *
 * External seam mocked: the CollHiveClient (outbound HTTP). Everything else —
 * the real catalogue/personal-skill hooks, composer, draft hook, board,
 * picker, panel — runs for real.
 */
import type { AutomationBlockOut, AutomationOut } from "@collhive/types";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import OwnAutomationComposer from "./OwnAutomationComposer";

const GENERIC_BLOCK_ID = "00000000-0000-4000-8000-0000000858a1";

const triggerBlock = {
  id: "block-trigger",
  kind: "trigger",
  subtype: "scheduled",
  display_name: "Scheduled",
  parameter_schema: {},
} as unknown as AutomationBlockOut;
const freePromptBlock = {
  id: "block-free",
  kind: "action",
  subtype: "ai_step",
  display_name: "Free prompt",
  description: "Ask the persona anything",
  parameter_schema: {},
} as unknown as AutomationBlockOut;
const sharedSkillBlock = {
  id: "block-shared",
  kind: "action",
  subtype: "ai_step",
  display_name: "Shared triage",
  parameter_schema: {},
} as unknown as AutomationBlockOut;
const deliveryBlock = {
  id: "block-delivery",
  kind: "delivery",
  subtype: "chat",
  display_name: "Chat delivery",
  parameter_schema: {},
} as unknown as AutomationBlockOut;

const personalOption = {
  skill_id: "skill-mine",
  display_name: "Weekly recap",
  description: "How I like my recap",
  block_id: GENERIC_BLOCK_ID,
  parameter_schema: {
    type: "object",
    properties: { prompt: { type: "string", description: "What to ask your skill to do." } },
    required: ["prompt"],
  },
  persona_id: "persona-a",
};

function automation(overrides: Partial<AutomationOut> = {}): AutomationOut {
  return {
    id: "auto-1",
    instance_id: "inst-1",
    blueprint_id: "auto-1",
    display_name: "My recap",
    enabled: true,
    status: "active",
    persona_id: "persona-a",
    persona_name: "Sales Ops",
    persona_reachable: true,
    created_at: "2026-10-01T00:00:00Z",
    updated_at: "2026-10-01T00:00:00Z",
    steps: [
      { id: "s-trigger", block_id: "block-trigger", role: "trigger", position: 0, params: {} },
      { id: "s-free", block_id: "block-free", role: "action", position: 0, params: {} },
    ],
    edges: [{ id: "e1", from_step_id: "s-trigger", to_step_id: "s-free", outcome_key: null }],
    paths: [],
    ...overrides,
  } as AutomationOut;
}

function makeClient(detail: AutomationOut, overrides: Record<string, unknown> = {}) {
  const byKind: Record<string, AutomationBlockOut[]> = {
    action: [freePromptBlock, sharedSkillBlock],
    trigger: [triggerBlock],
    delivery: [deliveryBlock],
    condition: [],
    for_each: [],
  };
  return {
    listAutomationBlocks: vi.fn((kind = "action") => Promise.resolve(byKind[kind] ?? [])),
    listAutomationPersonalSkills: vi.fn().mockResolvedValue([personalOption]),
    getAutomation: vi.fn().mockResolvedValue(detail),
    saveAutomationGraph: vi.fn().mockResolvedValue(detail),
    validateAutomationGraph: vi.fn().mockResolvedValue({ issues: [] }),
    ...overrides,
  } as {
    listAutomationBlocks: ReturnType<typeof vi.fn>;
    listAutomationPersonalSkills: ReturnType<typeof vi.fn>;
    saveAutomationGraph: ReturnType<typeof vi.fn>;
  };
}

function renderComposer(client: ReturnType<typeof makeClient>, detail = automation()) {
  return render(
    <OwnAutomationComposer
      client={client as never}
      automation={detail}
      onBack={vi.fn()}
      onServerAutomationChanged={vi.fn()}
    />
  );
}

// The board mounts only after the catalogue, personal-skill and detail fetches
// resolve, and the first test in a worker also pays the cold import/transform
// of the whole composer tree. Under CPU contention (e.g. a full suite beside other work) that
// exceeded findBy's default 1 s.
const BOARD_READY_TIMEOUT_MS = 10_000;

async function openPicker(user: ReturnType<typeof userEvent.setup>) {
  const addStep = await screen.findByRole(
    "button",
    { name: "+ Step" },
    { timeout: BOARD_READY_TIMEOUT_MS }
  );
  await user.click(addStep);
}

describe("OwnAutomationComposer — persona-scoped builder", () => {
  it("asks for the catalogue scoped to the automation and shows its persona read-only", async () => {
    const client = makeClient(automation());
    renderComposer(client);

    await waitFor(() => expect(screen.getByTestId("automation-persona-chip")).toBeTruthy());
    expect(screen.getByTestId("automation-persona-chip").textContent).toBe("Runs as Sales Ops");
    // Every kind is requested with the automation's id.
    for (const kind of ["action", "trigger", "delivery", "condition", "for_each"]) {
      expect(client.listAutomationBlocks).toHaveBeenCalledWith(kind, { automation_id: "auto-1" });
    }
    expect(client.listAutomationPersonalSkills).toHaveBeenCalledWith("auto-1");
  });

  it("lists the owner's personal skills in a 'Your skills' group with the only-you marker", async () => {
    const user = userEvent.setup({ delay: null });
    renderComposer(makeClient(automation()));
    await openPicker(user);

    const group = await screen.findByTestId("picker-your-skills");
    expect(within(group).getByText("YOUR SKILLS · DO")).toBeTruthy();
    expect(within(group).getByText("Weekly recap")).toBeTruthy();
    expect(within(group).getByTestId("personal-skill-marker").textContent).toBe("only you");
    // The shared (admin) skill block stays in the ordinary actions group.
    expect(screen.getByText("Shared triage")).toBeTruthy();
  });

  it("shows no 'Your skills' group when the owner has none on this persona", async () => {
    const user = userEvent.setup({ delay: null });
    renderComposer(
      makeClient(automation(), { listAutomationPersonalSkills: vi.fn().mockResolvedValue([]) })
    );
    await openPicker(user);
    await screen.findByText("Shared triage");
    expect(screen.queryByTestId("picker-your-skills")).toBeNull();
  });

  it("picking a personal skill adds a step; Save sends the generic block + personal_skill_id and the prompt", async () => {
    const user = userEvent.setup({ delay: null });
    const client = makeClient(automation());
    renderComposer(client);
    await openPicker(user);
    await user.click(await screen.findByRole("button", { name: /Weekly recap/ }));

    // The new card is titled with the skill's name and carries the marker.
    const card = (await screen.findAllByText("Weekly recap"))
      .map((el) => el.closest('[data-automation-board-card="true"]'))
      .find(Boolean) as HTMLElement;
    expect(within(card).getByTestId("personal-skill-marker")).toBeTruthy();

    // Its params editor is the other AI steps' one: the required prompt.
    await user.click(card);
    await waitFor(() => expect(document.getElementById("param-prompt")).not.toBeNull());
    await user.type(document.getElementById("param-prompt") as HTMLElement, "Summarise the week");

    await user.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(client.saveAutomationGraph).toHaveBeenCalledTimes(1));
    const body = client.saveAutomationGraph.mock.calls[0][1] as {
      steps: { block_id: string; personal_skill_id?: string; params: Record<string, unknown> }[];
    };
    const personal = body.steps.find((s) => s.block_id === GENERIC_BLOCK_ID);
    expect(personal?.personal_skill_id).toBe("skill-mine");
    expect(personal?.params).toEqual({ prompt: "Summarise the week" });
    // An ordinary step never carries one.
    expect(
      body.steps.filter((s) => s.block_id !== GENERIC_BLOCK_ID).every((s) => !s.personal_skill_id)
    ).toBe(true);
  });

  it("echoes personal_skill_id on an EXISTING personal step when saving", async () => {
    const user = userEvent.setup({ delay: null });
    const detail = automation({
      steps: [
        { id: "s-trigger", block_id: "block-trigger", role: "trigger", position: 0, params: {} },
        {
          id: "s-mine",
          block_id: GENERIC_BLOCK_ID,
          role: "action",
          position: 0,
          params: { prompt: "p" },
          personal_skill_id: "skill-mine",
        },
      ],
      edges: [{ id: "e1", from_step_id: "s-trigger", to_step_id: "s-mine", outcome_key: null }],
    });
    const client = makeClient(detail);
    renderComposer(client, detail);
    // Titled with the skill's name even though the step only carries its id.
    await waitFor(() => expect(screen.getByText("Weekly recap")).toBeTruthy());

    // Dirty the draft (add an unrelated step), then save.
    await openPicker(user);
    await user.click(await screen.findByRole("button", { name: /Shared triage/ }));
    await user.click(screen.getByRole("button", { name: "Save" }));

    await waitFor(() => expect(client.saveAutomationGraph).toHaveBeenCalledTimes(1));
    const body = client.saveAutomationGraph.mock.calls[0][1] as {
      steps: { id: string; personal_skill_id?: string }[];
    };
    expect(body.steps.find((s) => s.id === "s-mine")?.personal_skill_id).toBe("skill-mine");
  });

  it("marks a step whose personal skill was deleted: marker on the card, the exact message in its panel, removable", async () => {
    const user = userEvent.setup({ delay: null });
    const detail = automation({
      steps: [
        { id: "s-trigger", block_id: "block-trigger", role: "trigger", position: 0, params: {} },
        {
          id: "s-gone",
          block_id: GENERIC_BLOCK_ID,
          role: "action",
          position: 0,
          params: { prompt: "p" },
          personal_skill_id: null,
          personal_skill_deleted: true,
        },
      ],
      edges: [{ id: "e1", from_step_id: "s-trigger", to_step_id: "s-gone", outcome_key: null }],
    });
    const client = makeClient(detail, {
      listAutomationPersonalSkills: vi.fn().mockResolvedValue([]),
    });
    renderComposer(client, detail);

    const card = (await screen.findByText("Deleted skill")).closest(
      '[data-automation-board-card="true"]'
    ) as HTMLElement;
    const marker = within(card).getByRole("img", {
      name: "This skill was deleted. Replace or remove this step.",
    });
    expect(marker).toBeTruthy();

    await user.click(card);
    const standing = await screen.findByTestId("automation-step-standing-issues");
    expect(standing.textContent).toBe("This skill was deleted. Replace or remove this step.");

    // Removing the step clears the marker with it.
    await user.click(screen.getByRole("button", { name: /Delete step/ }));
    await user.click(screen.getByRole("button", { name: "Delete" }));
    await waitFor(() => expect(screen.queryByText("Deleted skill")).toBeNull());
  });

  it("marks a step whose skill the persona stopped offering (from the validate endpoint), without a save attempt", async () => {
    const detail = automation({
      steps: [
        { id: "s-trigger", block_id: "block-trigger", role: "trigger", position: 0, params: {} },
        { id: "s-shared", block_id: "block-shared", role: "action", position: 0, params: {} },
      ],
      edges: [{ id: "e1", from_step_id: "s-trigger", to_step_id: "s-shared", outcome_key: null }],
    });
    const message = "Sales Ops does not offer this skill.";
    const client = makeClient(detail, {
      validateAutomationGraph: vi.fn().mockResolvedValue({
        issues: [{ code: "skill_not_offered_by_persona", message, step_id: "s-shared" }],
      }),
    });
    renderComposer(client, detail);

    const card = (await screen.findByText("Shared triage")).closest(
      '[data-automation-board-card="true"]'
    ) as HTMLElement;
    await waitFor(() => expect(within(card).getByRole("img", { name: message })).toBeTruthy());
    expect(client.saveAutomationGraph).not.toHaveBeenCalled();
  });
});

describe("OwnAutomationComposer — write preview wording", () => {
  const writeTool = { server: "gmail", tool: "send", via: "skill", persona_name: null };

  it("a personal-skill step with a write awaiting approval says so — never 'blocked'", async () => {
    const detail = automation({
      steps: [
        { id: "s-trigger", block_id: "block-trigger", role: "trigger", position: 0, params: {} },
        {
          id: "s-mine",
          block_id: GENERIC_BLOCK_ID,
          role: "action",
          position: 0,
          params: { prompt: "p" },
          personal_skill_id: "skill-mine",
          blocked_write_tools: [{ ...writeTool, approval: "needs_approval" }],
        },
      ],
      edges: [{ id: "e1", from_step_id: "s-trigger", to_step_id: "s-mine", outcome_key: null }],
    } as Partial<AutomationOut>);
    renderComposer(makeClient(detail), detail);

    const marker = await screen.findByTestId("automation-writes-marker");
    expect(marker.textContent).toBe("Writes, needs approval: gmail.send");
    expect(screen.queryByTestId("automation-blocked-marker")).toBeNull();
    expect(screen.queryByText(/blocked/i)).toBeNull();
  });

  it("a personal-skill step reads 'blocked' again when writes are switched off (no approval state)", async () => {
    const detail = automation({
      steps: [
        { id: "s-trigger", block_id: "block-trigger", role: "trigger", position: 0, params: {} },
        {
          id: "s-mine",
          block_id: GENERIC_BLOCK_ID,
          role: "action",
          position: 0,
          params: { prompt: "p" },
          personal_skill_id: "skill-mine",
          blocked_write_tools: [writeTool],
        },
      ],
      edges: [{ id: "e1", from_step_id: "s-trigger", to_step_id: "s-mine", outcome_key: null }],
    } as Partial<AutomationOut>);
    renderComposer(makeClient(detail), detail);

    const marker = await screen.findByTestId("automation-blocked-marker");
    expect(marker.textContent).toContain("blocked");
    expect(screen.queryByTestId("automation-writes-marker")).toBeNull();
  });

  it("an ordinary step keeps the blocked wording", async () => {
    const detail = automation({
      steps: [
        { id: "s-trigger", block_id: "block-trigger", role: "trigger", position: 0, params: {} },
        {
          id: "s-shared",
          block_id: "block-shared",
          role: "action",
          position: 0,
          params: {},
          blocked_write_tools: [writeTool],
        },
      ],
      edges: [{ id: "e1", from_step_id: "s-trigger", to_step_id: "s-shared", outcome_key: null }],
    } as Partial<AutomationOut>);
    renderComposer(makeClient(detail), detail);

    const marker = await screen.findByTestId("automation-blocked-marker");
    expect(marker.textContent).toContain("blocked");
    expect(screen.queryByTestId("automation-writes-marker")).toBeNull();
  });
});

describe("OwnAutomationComposer — tool approvals", () => {
  const mineDetail = () =>
    automation({
      steps: [
        { id: "s-trigger", block_id: "block-trigger", role: "trigger", position: 0, params: {} },
        {
          id: "s-mine",
          block_id: GENERIC_BLOCK_ID,
          role: "action",
          position: 0,
          params: { prompt: "x" },
          personal_skill_id: "skill-mine",
        },
      ],
      edges: [{ id: "e1", from_step_id: "s-trigger", to_step_id: "s-mine", outcome_key: null }],
    } as Partial<AutomationOut>);

  const asksOut = (approved: boolean, webhook = false) => ({
    step_id: "s-mine",
    webhook_triggered: webhook,
    needs_approval: !approved,
    tools: [
      {
        mcp_server_id: "srv-1",
        server: "Inventory",
        mcp_tool: "transfer",
        label: "Transfer money",
        approved,
        reason: "workspace",
      },
    ],
  });

  async function saveAfterEdit(user: ReturnType<typeof userEvent.setup>) {
    await openPicker(user);
    await user.click(await screen.findByRole("button", { name: /Shared triage/ }));
    await user.click(screen.getByRole("button", { name: "Save" }));
  }

  it("asks once after a save when a step has unapproved asking tools, then approves the checked set", async () => {
    const user = userEvent.setup({ delay: null });
    const detail = mineDetail();
    const get = vi
      .fn()
      .mockResolvedValueOnce(asksOut(true))
      .mockResolvedValue(asksOut(false, true));
    const set = vi.fn().mockResolvedValue(asksOut(true, true));
    const client = makeClient(detail, {
      getAutomationStepToolApprovals: get,
      setAutomationStepToolApprovals: set,
    });
    renderComposer(client, detail);
    await waitFor(() => expect(get).toHaveBeenCalled());
    // Fully approved at load: no prompt, no hint.
    expect(screen.queryByText("Approve tools for this step")).toBeNull();
    expect(screen.queryByTestId("tool-approval-hint")).toBeNull();

    await saveAfterEdit(user);
    expect(await screen.findByText("Approve tools for this step")).toBeTruthy();
    expect(screen.getByTestId("tool-approval-webhook-warning")).toBeTruthy();
    await user.click(screen.getByLabelText("Transfer money on Inventory"));
    await user.click(screen.getByRole("button", { name: "Approve selected" }));
    await waitFor(() =>
      expect(set).toHaveBeenCalledWith("auto-1", "s-mine", {
        tools: [{ mcp_server_id: "srv-1", mcp_tool: "transfer" }],
      })
    );
    await waitFor(() => expect(screen.queryByText("Approve tools for this step")).toBeNull());
    expect(screen.queryByTestId("tool-approval-hint")).toBeNull();
  });

  it("Not now sends nothing and leaves the persistent hint, which reopens the dialog", async () => {
    const user = userEvent.setup({ delay: null });
    const detail = mineDetail();
    const set = vi.fn();
    const client = makeClient(detail, {
      getAutomationStepToolApprovals: vi.fn().mockResolvedValue(asksOut(false)),
      setAutomationStepToolApprovals: set,
    });
    renderComposer(client, detail);
    // The hint is there from load, without a prompt.
    await user.click(await screen.findByRole("button", { name: "Needs tool approval" }));
    expect(await screen.findByText("Approve tools for this step")).toBeTruthy();
    await user.click(screen.getByRole("button", { name: "Not now" }));
    expect(set).not.toHaveBeenCalled();
    expect(screen.queryByText("Approve tools for this step")).toBeNull();
    expect(screen.getByRole("button", { name: "Needs tool approval" })).toBeTruthy();
  });

  it("never prompts for a step with no tool that asks", async () => {
    const user = userEvent.setup({ delay: null });
    const detail = mineDetail();
    const get = vi.fn().mockResolvedValue({
      step_id: "s-mine",
      webhook_triggered: false,
      needs_approval: false,
      tools: [],
    });
    const client = makeClient(detail, { getAutomationStepToolApprovals: get });
    renderComposer(client, detail);
    await saveAfterEdit(user);
    await waitFor(() => expect(client.saveAutomationGraph).toHaveBeenCalled());
    await waitFor(() => expect(get.mock.calls.length).toBeGreaterThan(1));
    expect(screen.queryByText("Approve tools for this step")).toBeNull();
    expect(screen.queryByTestId("tool-approval-hint")).toBeNull();
  });

  it("a failed approval shows an inline error and the save itself is untouched", async () => {
    const user = userEvent.setup({ delay: null });
    const detail = mineDetail();
    const client = makeClient(detail, {
      getAutomationStepToolApprovals: vi.fn().mockResolvedValue(asksOut(false)),
      setAutomationStepToolApprovals: vi.fn().mockRejectedValue(new Error("boom")),
    });
    renderComposer(client, detail);
    await user.click(await screen.findByRole("button", { name: "Needs tool approval" }));
    await user.click(screen.getByRole("button", { name: "Approve selected" }));
    expect((await screen.findByRole("alert")).textContent).toBe(
      "Could not save the approval. Try again."
    );
    expect(client.saveAutomationGraph).not.toHaveBeenCalled();
  });

  it("labels a step in the hint by its real position in the automation", async () => {
    const detail = automation({
      steps: [
        { id: "s-trigger", block_id: "block-trigger", role: "trigger", position: 0, params: {} },
        { id: "s-shared", block_id: "block-shared", role: "action", position: 0, params: {} },
        {
          id: "s-mine",
          block_id: GENERIC_BLOCK_ID,
          role: "action",
          position: 1,
          params: { prompt: "x" },
          personal_skill_id: "skill-mine",
        },
      ],
      edges: [
        { id: "e1", from_step_id: "s-trigger", to_step_id: "s-shared", outcome_key: null },
        { id: "e2", from_step_id: "s-shared", to_step_id: "s-mine", outcome_key: null },
      ],
    } as Partial<AutomationOut>);
    const client = makeClient(detail, {
      getAutomationStepToolApprovals: vi.fn().mockResolvedValue(asksOut(false)),
    });
    renderComposer(client, detail);
    const hint = await screen.findByTestId("tool-approval-hint");
    // Third step of the automation, not "Step 1" of the filtered list.
    expect(hint.textContent).toContain("Step 3");
  });

  it("shows the hint on load from needs_approval, before any save", async () => {
    const detail = mineDetail();
    const client = makeClient(detail, {
      getAutomationStepToolApprovals: vi.fn().mockResolvedValue(asksOut(false)),
    });
    renderComposer(client, detail);
    expect(await screen.findByTestId("tool-approval-hint")).toBeTruthy();
    expect(screen.queryByText("Approve tools for this step")).toBeNull();
  });

  it("asks for ANY action step's write tools, a free-prompt or shared-skill step included", async () => {
    const detail = automation({
      steps: [
        { id: "s-trigger", block_id: "block-trigger", role: "trigger", position: 0, params: {} },
        { id: "s-shared", block_id: "block-shared", role: "action", position: 1, params: {} },
      ],
      edges: [{ id: "e1", from_step_id: "s-trigger", to_step_id: "s-shared", outcome_key: null }],
    } as Partial<AutomationOut>);
    const get = vi.fn().mockResolvedValue({ ...asksOut(false), step_id: "s-shared" });
    renderComposer(makeClient(detail, { getAutomationStepToolApprovals: get }), detail);
    expect(await screen.findByTestId("tool-approval-hint")).toBeTruthy();
    expect(get).toHaveBeenCalledWith("auto-1", "s-shared");
    // The trigger step is never asked about.
    expect(get).not.toHaveBeenCalledWith("auto-1", "s-trigger");
  });

  it("the step panel has a 'Tool approvals' entry for a step with tools, even when all are approved", async () => {
    const user = userEvent.setup({ delay: null });
    const detail = mineDetail();
    const client = makeClient(detail, {
      getAutomationStepToolApprovals: vi.fn().mockResolvedValue(asksOut(true)),
    });
    renderComposer(client, detail);
    await waitFor(() => expect(client.getAutomationStepToolApprovals).toHaveBeenCalled());
    const cards = await waitFor(() => {
      const found = document.querySelectorAll('[data-automation-board-card="true"]');
      expect(found.length).toBeGreaterThan(1);
      return found;
    });
    // The action step's card is the second one: its panel offers the entry.
    await user.click(cards[1] as HTMLElement);
    const entry = await screen.findByTestId("step-tool-approvals");
    expect(entry.textContent).toBe("Tool approvals");
    await user.click(entry);
    expect(await screen.findByText("Approve tools for this step")).toBeTruthy();
    expect((screen.getByLabelText("Transfer money on Inventory") as HTMLInputElement).checked).toBe(
      true
    );
  });
});
