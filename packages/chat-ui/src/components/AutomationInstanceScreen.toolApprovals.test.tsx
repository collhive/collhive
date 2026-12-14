/**
 * The automation's page and tool approval: an OWN automation's page offers the
 * approval of a step's write tools ("Needs tool approval", then the dialog); so does the
 * caller's own instance of an admin blueprint: the same dialog, on THEIR instance.
 */
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import AutomationInstanceScreen from "./AutomationInstanceScreen";

const AUTOMATION = {
  id: "auto-1",
  instance_id: "inst-1",
  blueprint_id: "auto-1",
  display_name: "Daily Digest",
  enabled: true,
  status: "active",
  created_at: "2026-09-04T00:00:00Z",
  updated_at: "2026-09-04T00:00:00Z",
  persona_id: "p-1",
  persona_name: "Finance",
  needs_tool_approval: true,
  steps: [
    { id: "s-trigger", block_id: "b-trigger", role: "trigger", position: 0, params: {} },
    { id: "s-ai", block_id: "b-ai", role: "action", position: 1, params: { prompt: "Mail me" } },
  ],
  edges: [],
  paths: [],
};

const asks = (approved: boolean) => ({
  step_id: "s-ai",
  webhook_triggered: false,
  needs_approval: !approved,
  writes_allowed: true,
  tools: [
    {
      mcp_server_id: "srv-1",
      server: "Mail",
      mcp_tool: "send",
      label: "Send email",
      approved,
      reason: "write",
      writes: true,
    },
  ],
});

function makeClient(isBlueprint: boolean, overrides: Record<string, unknown> = {}) {
  return {
    getAutomation: vi.fn().mockResolvedValue(AUTOMATION),
    getInstance: vi.fn().mockResolvedValue(AUTOMATION),
    listAutomationRuns: vi.fn().mockResolvedValue([]),
    listBlueprints: vi
      .fn()
      .mockResolvedValue(isBlueprint ? [{ id: "auto-1", enableable: true }] : []),
    listAutomationBlocks: vi.fn().mockResolvedValue([]),
    getAutomationStepToolApprovals: vi.fn().mockResolvedValue(asks(false)),
    setAutomationStepToolApprovals: vi.fn().mockResolvedValue(asks(true)),
    ...overrides,
  } as unknown as Parameters<typeof AutomationInstanceScreen>[0]["client"];
}

function renderScreen(client: ReturnType<typeof makeClient>) {
  return render(
    <AutomationInstanceScreen
      client={client}
      automationId="auto-1"
      onClose={vi.fn()}
      onOpenThread={vi.fn()}
      onEditPrivate={vi.fn()}
      onDeleted={vi.fn()}
    />
  );
}

describe("AutomationInstanceScreen - tool approval", () => {
  it("shows 'Needs tool approval' for an own automation and approves from the page", async () => {
    const client = makeClient(false);
    renderScreen(client);
    fireEvent.click(await screen.findByRole("button", { name: "Needs tool approval" }));
    expect(await screen.findByText("Approve tools for this step")).toBeTruthy();
    expect(screen.getByTestId("tool-approval-kind").textContent).toContain("makes changes");
    fireEvent.click(screen.getByLabelText("Send email on Mail"));
    fireEvent.click(screen.getByRole("button", { name: "Approve selected" }));
    await waitFor(() =>
      expect(client.setAutomationStepToolApprovals).toHaveBeenCalledWith("auto-1", "s-ai", {
        tools: [{ mcp_server_id: "srv-1", mcp_tool: "send" }],
      })
    );
    await waitFor(() => expect(screen.queryByTestId("tool-approval-hint")).toBeNull());
  });

  it("shows nothing when every write tool is approved", async () => {
    const client = makeClient(false, {
      getAutomationStepToolApprovals: vi.fn().mockResolvedValue(asks(true)),
    });
    renderScreen(client);
    await waitFor(() => expect(client.getAutomationStepToolApprovals).toHaveBeenCalled());
    await screen.findByTestId("automation-steps-summary");
    expect(screen.queryByTestId("tool-approval-hint")).toBeNull();
  });

  it("an instance of an admin blueprint offers the approval too, on the caller's own instance", async () => {
    const client = makeClient(true);
    renderScreen(client);
    // The same hint, the same dialog, the same endpoints (the blueprint's id is the automation id).
    fireEvent.click(await screen.findByRole("button", { name: "Needs tool approval" }));
    expect(await screen.findByText("Approve tools for this step")).toBeTruthy();
    expect(client.getAutomationStepToolApprovals).toHaveBeenCalledWith("auto-1", "s-ai");
    fireEvent.click(screen.getByLabelText("Send email on Mail"));
    fireEvent.click(screen.getByRole("button", { name: "Approve selected" }));
    await waitFor(() =>
      expect(client.setAutomationStepToolApprovals).toHaveBeenCalledWith("auto-1", "s-ai", {
        tools: [{ mcp_server_id: "srv-1", mcp_tool: "send" }],
      })
    );
    await waitFor(() => expect(screen.queryByTestId("tool-approval-hint")).toBeNull());
    // Approved: the entry stays, to review or revoke.
    expect((await screen.findByTestId("tool-approvals-entry")).textContent).toContain("Step 2");
  });

  it("keeps a 'Tool approvals' entry when nothing is pending, and unticking revokes", async () => {
    const client = makeClient(false, {
      getAutomationStepToolApprovals: vi.fn().mockResolvedValue(asks(true)),
      setAutomationStepToolApprovals: vi.fn().mockResolvedValue(asks(false)),
    });
    renderScreen(client);
    // Nothing is pending: no hint, but the entry is there, always.
    const entry = await screen.findByTestId("tool-approvals-entry");
    expect(screen.queryByTestId("tool-approval-hint")).toBeNull();
    expect(entry.textContent).toContain("Step 2");
    fireEvent.click(entry);
    const box = (await screen.findByLabelText("Send email on Mail")) as HTMLInputElement;
    expect(box.checked).toBe(true); // what is approved now (a backfilled approval included)
    fireEvent.click(box);
    fireEvent.click(screen.getByRole("button", { name: "Approve selected" }));
    await waitFor(() =>
      expect(client.setAutomationStepToolApprovals).toHaveBeenCalledWith("auto-1", "s-ai", {
        tools: [],
      })
    );
    // Revoked: the step needs approval again.
    expect(await screen.findByTestId("tool-approval-hint")).toBeTruthy();
  });

  it("has no entry for a step with nothing to approve", async () => {
    const client = makeClient(false, {
      getAutomationStepToolApprovals: vi
        .fn()
        .mockResolvedValue({ ...asks(true), tools: [], needs_approval: false }),
    });
    renderScreen(client);
    await screen.findByTestId("automation-steps-summary");
    await waitFor(() => expect(client.getAutomationStepToolApprovals).toHaveBeenCalled());
    expect(screen.queryByTestId("tool-approvals-entry")).toBeNull();
  });
});
