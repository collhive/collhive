import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import AutomationNewScreen from "./AutomationNewScreen";

const BLUEPRINT = {
  id: "bp-1",
  display_name: "Daily Digest",
  created_at: "2026-09-04T00:00:00Z",
  updated_at: "2026-09-04T00:00:00Z",
  published: true,
  enabled_for_me: false,
  instance_id: null,
  enableable: true,
  enableable_reason: null,
  steps: [
    {
      id: "step-trigger",
      block_id: "block-trigger",
      role: "trigger",
      position: 0,
      params: { cron: "0 9 * * *" },
      output_key: null,
      container_step_id: null,
      next_run_at: null,
    },
  ],
  edges: [],
  paths: [],
  persona_ids: [],
};

const TRIGGER_BLOCK = {
  id: "block-trigger",
  kind: "trigger",
  subtype: "scheduled",
  display_name: "Scheduled",
  config: {},
  parameter_schema: {},
  caps: {},
  enabled: true,
  created_at: "2026-09-04T00:00:00Z",
  updated_at: "2026-09-04T00:00:00Z",
};

function makeClient(overrides: Record<string, unknown> = {}) {
  return {
    listBlueprints: vi.fn().mockResolvedValue([BLUEPRINT]),
    listAutomationBlocks: vi
      .fn()
      .mockImplementation((kind: string) =>
        Promise.resolve(kind === "trigger" ? [TRIGGER_BLOCK] : [])
      ),
    enableBlueprint: vi.fn().mockResolvedValue({
      id: "bp-1",
      instance_id: "inst-1",
      blueprint_id: "bp-1",
      display_name: "Daily Digest",
      enabled: true,
      status: "active",
      created_at: "2026-09-04T00:00:00Z",
      updated_at: "2026-09-04T00:00:00Z",
      steps: [],
      edges: [],
      paths: [],
    }),
    ...overrides,
  } as unknown as Parameters<typeof AutomationNewScreen>[0]["client"];
}

describe("AutomationNewScreen", () => {
  it("loads and shows the blueprint strip", async () => {
    const client = makeClient();
    render(
      <AutomationNewScreen
        client={client}
        onClose={vi.fn()}
        onBuildOwn={vi.fn()}
        onEnabled={vi.fn()}
        onOpenExisting={vi.fn()}
      />
    );

    await waitFor(() => expect(screen.getByTestId("automation-blueprint-strip")).toBeTruthy());
    expect(screen.getByText("Daily Digest")).toBeTruthy();
  });

  it("clicking an ALREADY-ENABLED blueprint's pill navigates to its instance, never opens the enable form", async () => {
    const user = userEvent.setup();
    const enabledBlueprint = {
      ...BLUEPRINT,
      id: "bp-2",
      enabled_for_me: true,
      instance_id: "inst-2",
    };
    const client = makeClient({ listBlueprints: vi.fn().mockResolvedValue([enabledBlueprint]) });
    const onOpenExisting = vi.fn();
    const enableBlueprintSpy = client.enableBlueprint;
    render(
      <AutomationNewScreen
        client={client}
        onClose={vi.fn()}
        onBuildOwn={vi.fn()}
        onEnabled={vi.fn()}
        onOpenExisting={onOpenExisting}
      />
    );

    await waitFor(() => expect(screen.getByTestId("blueprint-pill-bp-2")).toBeTruthy());
    await user.click(screen.getByTestId("blueprint-pill-bp-2"));

    expect(onOpenExisting).toHaveBeenCalledWith("bp-2");
    expect(screen.queryByTestId("automation-params-form")).toBeNull();
    expect(enableBlueprintSpy).not.toHaveBeenCalled();
  });

  it("clicking an already-enabled blueprint's pill navigates to its instance EVEN when it is no longer enableable (unpublished-after-enabling, a lost grant, etc.)", async () => {
    const user = userEvent.setup();
    const staleBlueprint = {
      ...BLUEPRINT,
      id: "bp-3",
      enabled_for_me: true,
      instance_id: "inst-3",
      published: false,
      enableable: false,
      enableable_reason: "no longer offered by your admin",
    };
    const client = makeClient({ listBlueprints: vi.fn().mockResolvedValue([staleBlueprint]) });
    const onOpenExisting = vi.fn();
    render(
      <AutomationNewScreen
        client={client}
        onClose={vi.fn()}
        onBuildOwn={vi.fn()}
        onEnabled={vi.fn()}
        onOpenExisting={onOpenExisting}
      />
    );

    await waitFor(() => expect(screen.getByTestId("blueprint-pill-bp-3")).toBeTruthy());
    await user.click(screen.getByTestId("blueprint-pill-bp-3"));

    expect(onOpenExisting).toHaveBeenCalledWith("bp-3");
    expect(screen.queryByTestId("automation-params-form")).toBeNull();
  });

  it("selecting a blueprint shows its enable form, and submitting calls enableBlueprint then onEnabled", async () => {
    const user = userEvent.setup();
    const client = makeClient();
    const onEnabled = vi.fn();
    render(
      <AutomationNewScreen
        client={client}
        onClose={vi.fn()}
        onBuildOwn={vi.fn()}
        onEnabled={onEnabled}
        onOpenExisting={vi.fn()}
      />
    );

    await waitFor(() => expect(screen.getByTestId("blueprint-pill-bp-1")).toBeTruthy());
    await user.click(screen.getByTestId("blueprint-pill-bp-1"));

    await waitFor(() => expect(screen.getByTestId("automation-params-form")).toBeTruthy());
    await user.click(screen.getByText("Enable"));

    await waitFor(() => expect(client.enableBlueprint).toHaveBeenCalledOnce());
    expect(client.enableBlueprint).toHaveBeenCalledWith("bp-1", {
      params: { "step-trigger": { cron: "0 9 * * *", timezone: "UTC" } },
    });
    await waitFor(() => expect(onEnabled).toHaveBeenCalledOnce());
  });

  it("enabling a blueprint whose trigger has BOTH cron and interval_seconds keeps the interval (it wins over cron)", async () => {
    const user = userEvent.setup();
    const both = {
      ...BLUEPRINT,
      steps: BLUEPRINT.steps.map((st) =>
        st.role === "trigger"
          ? { ...st, params: { cron: "0 9 * * *", timezone: "UTC", interval_seconds: 3600 } }
          : st
      ),
    };
    const client = makeClient({ listBlueprints: vi.fn().mockResolvedValue([both]) });
    render(
      <AutomationNewScreen
        client={client}
        onClose={vi.fn()}
        onBuildOwn={vi.fn()}
        onEnabled={vi.fn()}
        onOpenExisting={vi.fn()}
      />
    );
    await waitFor(() => expect(screen.getByTestId("blueprint-pill-bp-1")).toBeTruthy());
    await user.click(screen.getByTestId("blueprint-pill-bp-1"));
    expect(await screen.findByText(/repeats every 1 hour/)).toBeTruthy();
    expect(screen.queryByLabelText("Repeat")).toBeNull();
    await user.click(screen.getByText("Enable"));
    await waitFor(() => expect(client.enableBlueprint).toHaveBeenCalledOnce());
    expect(client.enableBlueprint).toHaveBeenCalledWith("bp-1", { params: {} });
  });

  it("calls onBuildOwn when the strip's 'build your own' is clicked", async () => {
    const user = userEvent.setup();
    const client = makeClient();
    const onBuildOwn = vi.fn();
    render(
      <AutomationNewScreen
        client={client}
        onClose={vi.fn()}
        onBuildOwn={onBuildOwn}
        onEnabled={vi.fn()}
        onOpenExisting={vi.fn()}
      />
    );

    await waitFor(() => expect(screen.getByTestId("automation-build-own")).toBeTruthy());
    await user.click(screen.getByTestId("automation-build-own"));
    expect(onBuildOwn).toHaveBeenCalledOnce();
  });

  it("shows an error and does not call onEnabled when enabling fails", async () => {
    const user = userEvent.setup();
    const client = makeClient({
      enableBlueprint: vi.fn().mockRejectedValue(new Error("boom")),
    });
    const onEnabled = vi.fn();
    render(
      <AutomationNewScreen
        client={client}
        onClose={vi.fn()}
        onBuildOwn={vi.fn()}
        onEnabled={onEnabled}
        onOpenExisting={vi.fn()}
      />
    );

    await waitFor(() => expect(screen.getByTestId("blueprint-pill-bp-1")).toBeTruthy());
    await user.click(screen.getByTestId("blueprint-pill-bp-1"));
    await waitFor(() => expect(screen.getByTestId("automation-params-form")).toBeTruthy());
    await user.click(screen.getByText("Enable"));

    await waitFor(() => expect(screen.getByRole("alert")).toBeTruthy());
    expect(onEnabled).not.toHaveBeenCalled();
  });

  it("calls onClose", async () => {
    const user = userEvent.setup();
    const client = makeClient();
    const onClose = vi.fn();
    render(
      <AutomationNewScreen
        client={client}
        onClose={onClose}
        onBuildOwn={vi.fn()}
        onEnabled={vi.fn()}
        onOpenExisting={vi.fn()}
      />
    );
    await waitFor(() => expect(screen.getByText("Back to chat")).toBeTruthy());
    await user.click(screen.getByText("Back to chat"));
    expect(onClose).toHaveBeenCalledOnce();
  });

  describe("Escape", () => {
    it("closes the whole screen when nothing is open", async () => {
      const client = makeClient();
      const onClose = vi.fn();
      render(
        <AutomationNewScreen
          client={client}
          onClose={onClose}
          onBuildOwn={vi.fn()}
          onEnabled={vi.fn()}
          onOpenExisting={vi.fn()}
        />
      );
      await waitFor(() => expect(screen.getByTestId("automation-blueprint-strip")).toBeTruthy());

      fireEvent.keyDown(document, { key: "Escape" });
      expect(onClose).toHaveBeenCalledOnce();
    });

    it("deselects an open enable form FIRST, without closing the screen", async () => {
      const user = userEvent.setup();
      const client = makeClient();
      const onClose = vi.fn();
      render(
        <AutomationNewScreen
          client={client}
          onClose={onClose}
          onBuildOwn={vi.fn()}
          onEnabled={vi.fn()}
          onOpenExisting={vi.fn()}
        />
      );
      await waitFor(() => expect(screen.getByTestId("blueprint-pill-bp-1")).toBeTruthy());
      await user.click(screen.getByTestId("blueprint-pill-bp-1"));
      await waitFor(() => expect(screen.getByTestId("automation-params-form")).toBeTruthy());

      fireEvent.keyDown(document, { key: "Escape" });
      expect(onClose).not.toHaveBeenCalled();
      expect(screen.queryByTestId("automation-params-form")).toBeNull();
    });
  });

  describe("a template that writes", () => {
    const WRITING = {
      ...BLUEPRINT,
      steps: [
        ...BLUEPRINT.steps,
        {
          id: "step-ai",
          block_id: "block-ai",
          role: "action",
          position: 1,
          params: {},
          output_key: null,
          container_step_id: null,
          next_run_at: null,
          blocked_write_tools: [
            {
              server: "Mail",
              tool: "send",
              via: "persona",
              persona_name: "Finance",
              mcp_server_id: "srv-1",
              approval: "needs_approval",
            },
          ],
        },
      ],
    };
    const enabled = (needs: boolean) => ({
      id: "bp-1",
      instance_id: "inst-1",
      blueprint_id: "bp-1",
      display_name: "Daily Digest",
      enabled: true,
      status: "active",
      created_at: "2026-09-04T00:00:00Z",
      updated_at: "2026-09-04T00:00:00Z",
      needs_tool_approval: needs,
      steps: [
        { id: "step-trigger", block_id: "block-trigger", role: "trigger", position: 0, params: {} },
        { id: "step-ai", block_id: "block-ai", role: "action", position: 1, params: {} },
      ],
      edges: [],
      paths: [],
    });
    const asks = (approved: boolean, webhook = false) => ({
      step_id: "step-ai",
      webhook_triggered: webhook,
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

    async function openEnableForm(client: ReturnType<typeof makeClient>, onEnabled = vi.fn()) {
      render(
        <AutomationNewScreen
          client={client}
          onClose={vi.fn()}
          onBuildOwn={vi.fn()}
          onEnabled={onEnabled}
          onOpenExisting={vi.fn()}
        />
      );
      fireEvent.click(await screen.findByTestId("blueprint-pill-bp-1"));
      return onEnabled;
    }

    it("lists the write tools before enabling, then approves them at enable time", async () => {
      const client = makeClient({
        listBlueprints: vi.fn().mockResolvedValue([WRITING]),
        enableBlueprint: vi.fn().mockResolvedValue(enabled(true)),
        getAutomationStepToolApprovals: vi.fn().mockResolvedValue(asks(false)),
        setAutomationStepToolApprovals: vi.fn().mockResolvedValue(asks(true)),
      });
      const onEnabled = await openEnableForm(client);
      expect((await screen.findByTestId("automation-enable-writes-note")).textContent).toContain(
        "Step 2: Mail.send"
      );
      fireEvent.click(await screen.findByRole("button", { name: "Enable" }));
      expect(await screen.findByText("Approve tools for this step")).toBeTruthy();
      expect(onEnabled).not.toHaveBeenCalled(); // waits for the dialog
      fireEvent.click(screen.getByLabelText("Send email on Mail"));
      fireEvent.click(screen.getByRole("button", { name: "Approve selected" }));
      await waitFor(() =>
        expect(client.setAutomationStepToolApprovals).toHaveBeenCalledWith("bp-1", "step-ai", {
          tools: [{ mcp_server_id: "srv-1", mcp_tool: "send" }],
        })
      );
      await waitFor(() => expect(onEnabled).toHaveBeenCalledTimes(1));
    });

    it("enabling without approving is allowed: 'Not now' goes on to the automation", async () => {
      const client = makeClient({
        listBlueprints: vi.fn().mockResolvedValue([WRITING]),
        enableBlueprint: vi.fn().mockResolvedValue(enabled(true)),
        getAutomationStepToolApprovals: vi.fn().mockResolvedValue(asks(false)),
        setAutomationStepToolApprovals: vi.fn(),
      });
      const onEnabled = await openEnableForm(client);
      fireEvent.click(await screen.findByRole("button", { name: "Enable" }));
      fireEvent.click(await screen.findByRole("button", { name: "Not now" }));
      await waitFor(() => expect(onEnabled).toHaveBeenCalledTimes(1));
      expect(client.setAutomationStepToolApprovals).not.toHaveBeenCalled();
    });

    it("warns that outside content drives the tools of a webhook-triggered template", async () => {
      const client = makeClient({
        listBlueprints: vi.fn().mockResolvedValue([WRITING]),
        enableBlueprint: vi.fn().mockResolvedValue(enabled(true)),
        getAutomationStepToolApprovals: vi.fn().mockResolvedValue(asks(false, true)),
      });
      await openEnableForm(client);
      fireEvent.click(await screen.findByRole("button", { name: "Enable" }));
      expect(await screen.findByTestId("tool-approval-webhook-warning")).toBeTruthy();
    });

    it("asks nothing of an enabler whose template needs no approval", async () => {
      const client = makeClient({
        enableBlueprint: vi.fn().mockResolvedValue(enabled(false)),
      });
      const onEnabled = await openEnableForm(client);
      expect(screen.queryByTestId("automation-enable-writes-note")).toBeNull();
      fireEvent.click(await screen.findByRole("button", { name: "Enable" }));
      await waitFor(() => expect(onEnabled).toHaveBeenCalledTimes(1));
      expect(screen.queryByText("Approve tools for this step")).toBeNull();
    });
  });
});
