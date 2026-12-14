/**
 * Sociable tests for the Automations screen's persona handling:
 * the create action asks for the persona FIRST (connected, usable ones
 * only) unless a card already chose it; the list is grouped under persona
 * headings in the picker order; a dormant automation sits under its
 * persona's heading as "Paused: can't reach <persona>" with run/resume
 * refused; a refused toggle says why.
 *
 * External seam mocked: the CollHiveClient (outbound HTTP).
 */
import { ApiError } from "@collhive/api-client";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import AutomationsScreen from "./AutomationsScreen";

const scheduled = { id: "trg", kind: "trigger", subtype: "scheduled", display_name: "Scheduled" };
const chat = { id: "dlv", kind: "delivery", subtype: "chat", display_name: "Chat" };
const aiStep = { id: "act", kind: "action", subtype: "ai_step", display_name: "AI step" };

const PERSONAS = [
  { id: "p-sales", name: "Sales Ops", description: "Pipeline work" },
  { id: "p-support", name: "Support", description: null },
];

function row(id: string, name: string, personaId: string, personaName: string, extra = {}) {
  return {
    id,
    instance_id: `inst-${id}`,
    blueprint_id: id,
    display_name: name,
    enabled: true,
    status: "active",
    persona_id: personaId,
    persona_name: personaName,
    persona_reachable: true,
    created_at: "2026-10-01T00:00:00Z",
    updated_at: "2026-10-01T00:00:00Z",
    steps: [],
    ...extra,
  };
}

function makeClient(overrides: Record<string, unknown> = {}) {
  return {
    listAutomations: vi.fn().mockResolvedValue([]),
    listPersonas: vi.fn().mockResolvedValue(PERSONAS),
    listAutomationBlocks: vi.fn((kind = "action") =>
      Promise.resolve(kind === "trigger" ? [scheduled] : kind === "delivery" ? [chat] : [aiStep])
    ),
    listAutomationPersonalSkills: vi.fn().mockResolvedValue([]),
    getAutomation: vi.fn().mockResolvedValue(row("new", "Fresh", "p-support", "Support")),
    validateAutomationGraph: vi.fn().mockResolvedValue({ issues: [] }),
    createAutomation: vi.fn().mockResolvedValue(row("new", "Fresh", "p-support", "Support")),
    updateAutomation: vi.fn(),
    resumeAutomation: vi.fn(),
    runAutomation: vi.fn(),
    ...overrides,
  };
}

function renderScreen(client: ReturnType<typeof makeClient>, props = {}) {
  return render(<AutomationsScreen client={client as never} onClose={vi.fn()} {...props} />);
}

describe("AutomationsScreen — create asks for the persona first", () => {
  it("offers the connected, usable personas, then the name prompt shows the choice read-only", async () => {
    const user = userEvent.setup();
    const client = makeClient();
    renderScreen(client);
    await waitFor(() => expect(screen.getByText(/No automations yet/)).toBeTruthy());

    await user.click(screen.getByRole("button", { name: "+ New" }));
    const picker = await screen.findByTestId("automation-persona-picker");
    expect(within(picker).getByRole("button", { name: /Sales Ops/ })).toBeTruthy();
    expect(within(picker).getByRole("button", { name: /Support/ })).toBeTruthy();
    expect(screen.queryByLabelText("Name")).toBeNull();

    await user.click(within(picker).getByRole("button", { name: /Support/ }));
    expect(screen.getByTestId("automation-create-persona").textContent).toBe("Runs as Support");
    // No change-persona affordance once chosen.
    expect(screen.queryByTestId("automation-persona-picker")).toBeNull();

    await user.type(screen.getByLabelText("Name"), "Fresh");
    await user.click(screen.getByRole("button", { name: "Create" }));
    await waitFor(() => expect(client.createAutomation).toHaveBeenCalledTimes(1));
    expect(client.createAutomation.mock.calls[0][0]).toMatchObject({
      display_name: "Fresh",
      persona_id: "p-support",
    });
    // The starter's action block is read from THAT persona's catalogue.
    expect(client.listAutomationBlocks).toHaveBeenCalledWith("action", {
      persona_id: "p-support",
    });
  });

  it("with no connected persona says so instead of offering a create", async () => {
    const user = userEvent.setup();
    renderScreen(makeClient({ listPersonas: vi.fn().mockResolvedValue([]) }));
    await waitFor(() => expect(screen.getByText(/No automations yet/)).toBeTruthy());
    await user.click(screen.getByRole("button", { name: "+ New" }));
    expect((await screen.findByRole("alert")).textContent).toContain(
      "aren't connected to any persona"
    );
  });

  it("opened from a persona's card (initialPersonaId) skips the picker and creates on that persona", async () => {
    const user = userEvent.setup();
    const client = makeClient();
    renderScreen(client, { initialShowNew: true, initialPersonaId: "p-sales" });

    expect((await screen.findByTestId("automation-create-persona")).textContent).toBe(
      "Runs as Sales Ops"
    );
    expect(screen.queryByTestId("automation-persona-picker")).toBeNull();
    await user.click(screen.getByRole("button", { name: "Create" }));
    await waitFor(() => expect(client.createAutomation).toHaveBeenCalledTimes(1));
    expect(client.createAutomation.mock.calls[0][0]).toMatchObject({ persona_id: "p-sales" });
  });
});

describe("AutomationsScreen — grouped under persona headings", () => {
  const automations = [
    row("a1", "Support digest", "p-support", "Support"),
    row("a2", "Pipeline recap", "p-sales", "Sales Ops"),
    row("a3", "Old HR chaser", "p-hr", "HR", {
      persona_reachable: false,
      enabled: false,
      status: "disabled",
    }),
  ];

  it("groups by persona in the picker order, with an unreachable persona's last", async () => {
    renderScreen(makeClient({ listAutomations: vi.fn().mockResolvedValue(automations) }));
    await waitFor(() => expect(screen.getByText("Pipeline recap")).toBeTruthy());

    const headings = screen.getAllByTestId("automation-persona-heading").map((h) => h.textContent);
    // PERSONAS order is Sales Ops, Support; HR is no longer reachable.
    expect(headings).toEqual(["Sales Ops", "Support", "HR"]);
    const sales = screen.getByRole("region", { name: "Sales Ops" });
    expect(within(sales).getByText("Pipeline recap")).toBeTruthy();
    expect(within(sales).queryByText("Support digest")).toBeNull();
  });

  it("shows a dormant automation under its persona as 'Paused: can't reach <persona>' with run and resume disabled", async () => {
    renderScreen(makeClient({ listAutomations: vi.fn().mockResolvedValue(automations) }));
    await waitFor(() => expect(screen.getByText("Old HR chaser")).toBeTruthy());

    const hr = screen.getByRole("region", { name: "HR" });
    expect(within(hr).getByTestId("automation-dormant-label").textContent).toBe(
      "Paused: can't reach HR"
    );
    expect(
      (within(hr).getByRole("button", { name: "Run automation now" }) as HTMLButtonElement).disabled
    ).toBe(true);
    expect(
      (within(hr).getByRole("switch", { name: "Enable automation" }) as HTMLButtonElement).disabled
    ).toBe(true);
    // A reachable automation carries no such label.
    const sales = screen.getByRole("region", { name: "Sales Ops" });
    expect(within(sales).queryByTestId("automation-dormant-label")).toBeNull();
  });

  it("flags an automation with a broken (deleted-skill) step and says why a refused enable was refused", async () => {
    const user = userEvent.setup();
    const broken = row("a4", "Recap", "p-sales", "Sales Ops", {
      enabled: false,
      status: "disabled",
      broken_steps: true,
    });
    const refusal = "A step uses a skill that was deleted. Replace or remove it first.";
    const client = makeClient({
      listAutomations: vi.fn().mockResolvedValue([broken]),
      updateAutomation: vi.fn().mockRejectedValue(new ApiError(409, refusal)),
    });
    renderScreen(client);
    await waitFor(() => expect(screen.getByText("Recap")).toBeTruthy());

    expect(screen.getByTestId("automation-broken-steps").textContent).toBe(
      "This skill was deleted. Replace or remove this step."
    );
    await user.click(screen.getByRole("switch", { name: "Enable automation" }));
    expect((await screen.findByRole("alert")).textContent).toBe(refusal);
  });

  it("shows a 409 run refusal's message, but not the plain 'already running' one; disables Run on a broken automation", async () => {
    const user = userEvent.setup();
    const ok = row("a5", "Fine", "p-sales", "Sales Ops");
    const broken = row("a6", "Broken", "p-sales", "Sales Ops", { broken_steps: true });
    const refusal = "A step uses a skill that was deleted. Replace or remove it first.";
    const runAutomation = vi
      .fn()
      .mockRejectedValueOnce(new ApiError(409, "This automation is already running."))
      .mockRejectedValueOnce(new ApiError(409, refusal));
    renderScreen(
      makeClient({ listAutomations: vi.fn().mockResolvedValue([ok, broken]), runAutomation })
    );
    await waitFor(() => expect(screen.getByText("Fine")).toBeTruthy());

    const runButtons = screen.getAllByRole("button", { name: "Run automation now" });
    expect((runButtons[1] as HTMLButtonElement).disabled).toBe(true);

    await user.click(runButtons[0]);
    await waitFor(() => expect(runAutomation).toHaveBeenCalledTimes(1));
    expect(screen.queryByRole("alert")).toBeNull();

    await user.click(screen.getAllByRole("button", { name: "Run automation now" })[0]);
    expect((await screen.findByRole("alert")).textContent).toContain(refusal);
  });
});
