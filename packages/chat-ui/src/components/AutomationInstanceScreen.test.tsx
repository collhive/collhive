import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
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
};

const RUN = {
  id: "run-1",
  trigger: "scheduled",
  started_at: "2026-08-24T09:00:00Z",
  finished_at: "2026-08-24T09:01:00Z",
  status: "success",
  error: null,
  token_usage: null,
  conversation_id: "conv-1",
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

function makeClient(overrides: Record<string, unknown> = {}, isBlueprint = true) {
  return {
    getAutomation: vi.fn().mockResolvedValue(AUTOMATION),
    getInstance: vi.fn().mockResolvedValue(AUTOMATION),
    listAutomationRuns: vi.fn().mockResolvedValue([RUN]),
    listBlueprints: vi
      .fn()
      .mockResolvedValue(isBlueprint ? [{ id: "auto-1", enableable: true }] : []),
    listAutomationBlocks: vi
      .fn()
      .mockImplementation((kind: string) =>
        Promise.resolve(kind === "trigger" ? [TRIGGER_BLOCK] : [])
      ),
    updateInstance: vi
      .fn()
      .mockResolvedValue({ ...AUTOMATION, enabled: false, status: "disabled" }),
    updateAutomation: vi
      .fn()
      .mockResolvedValue({ ...AUTOMATION, enabled: false, status: "disabled" }),
    resumeInstance: vi.fn().mockResolvedValue({ ...AUTOMATION, status: "active" }),
    resumeAutomation: vi.fn().mockResolvedValue({ ...AUTOMATION, status: "active" }),
    runInstance: vi.fn().mockResolvedValue({ automation_id: "auto-1", status: "started" }),
    runAutomation: vi.fn().mockResolvedValue({ automation_id: "auto-1", status: "started" }),
    deleteInstance: vi.fn().mockResolvedValue(undefined),
    deleteAutomation: vi.fn().mockResolvedValue(undefined),
    rotateInstanceWebhookSecret: vi.fn().mockResolvedValue({ ...AUTOMATION, webhooks: [] }),
    rotateWebhookSecret: vi.fn().mockResolvedValue({ ...AUTOMATION, webhooks: [] }),
    ...overrides,
  } as unknown as Parameters<typeof AutomationInstanceScreen>[0]["client"];
}

function renderScreen(client: ReturnType<typeof makeClient>, propsOverrides = {}) {
  return render(
    <AutomationInstanceScreen
      client={client}
      automationId="auto-1"
      onClose={vi.fn()}
      onOpenThread={vi.fn()}
      onEditPrivate={vi.fn()}
      onDeleted={vi.fn()}
      {...propsOverrides}
    />
  );
}

describe("AutomationInstanceScreen", () => {
  it("loads and renders the header, steps, and run history", async () => {
    const client = makeClient();
    renderScreen(client);

    await waitFor(() => expect(screen.getByTestId("automation-status-pill")).toBeTruthy());
    expect(screen.getByText("Daily Digest")).toBeTruthy();
    expect(screen.getByText("active")).toBeTruthy();
    expect(screen.getByTestId("automation-steps-summary")).toBeTruthy();
    expect(screen.getByTestId("run-history-row-run-1")).toBeTruthy();
  });

  describe("automation detail read — mutation-provable (a shared blueprint 404s the general getAutomation for every enabler)", () => {
    it("a BLUEPRINT instance loads via getInstance, never getAutomation", async () => {
      const client = makeClient({}, true);
      renderScreen(client);

      await waitFor(() => expect(client.getInstance).toHaveBeenCalledWith("auto-1"));
      expect(client.getAutomation).not.toHaveBeenCalled();
    });

    it("a PRIVATE automation loads via getAutomation, never getInstance", async () => {
      const client = makeClient({}, false);
      renderScreen(client);

      await waitFor(() => expect(client.getAutomation).toHaveBeenCalledWith("auto-1"));
      expect(client.getInstance).not.toHaveBeenCalled();
    });
  });

  it("shows 'View run log' only when a run log exists, and opens it through onOpenThread", async () => {
    const none = makeClient();
    const { unmount } = renderScreen(none);
    await waitFor(() => expect(screen.getByTestId("automation-status-pill")).toBeTruthy());
    expect(screen.queryByTestId("view-run-log")).toBeNull();
    unmount();

    const onOpenThread = vi.fn();
    const client = makeClient({
      getInstance: vi.fn().mockResolvedValue({ ...AUTOMATION, run_log_conversation_id: "log-9" }),
    });
    renderScreen(client, { onOpenThread });
    const link = await screen.findByRole("button", { name: "View run log" });
    await userEvent.click(link);
    expect(onOpenThread).toHaveBeenCalledWith("log-9");
  });

  it("'View run log' appears once a Run now settles and created the log", async () => {
    let ran = false;
    const client = makeClient({
      runInstance: vi.fn().mockImplementation(async () => {
        ran = true;
        return { automation_id: "auto-1", status: "started" };
      }),
      getInstance: vi.fn().mockImplementation(async () => ({
        ...AUTOMATION,
        run_log_conversation_id: ran ? "log-1" : null,
      })),
      listAutomationRuns: vi
        .fn()
        .mockImplementation(async () => [
          { ...RUN, started_at: new Date(Date.now() + 5000).toISOString() },
        ]),
    });
    renderScreen(client);
    await waitFor(() => expect(screen.getByTestId("automation-run-now-button")).toBeTruthy());
    expect(screen.queryByTestId("view-run-log")).toBeNull();
    await userEvent.click(screen.getByTestId("automation-run-now-button"));
    expect(await screen.findByTestId("view-run-log", {}, { timeout: 5000 })).toBeTruthy();
  });

  it("shows a load error and a way back when the automation can't be found", async () => {
    // The default isBlueprint=true resolves via getInstance, not
    // getAutomation — reject the one this component actually calls.
    const client = makeClient({
      getInstance: vi.fn().mockRejectedValue(new Error("nope")),
    });
    const onClose = vi.fn();
    renderScreen(client, { onClose });

    await waitFor(() => expect(screen.getByText("Back to chat")).toBeTruthy());
    await userEvent.setup().click(screen.getByText("Back to chat"));
    expect(onClose).toHaveBeenCalledOnce();
  });

  describe("pause/resume — mutation-provable (this is a MUST-work path)", () => {
    it("Pause on a BLUEPRINT instance calls updateInstance(enabled:false), never updateAutomation", async () => {
      const user = userEvent.setup();
      const client = makeClient({}, true);
      renderScreen(client);

      await waitFor(() => expect(screen.getByTestId("automation-pause-button")).toBeTruthy());
      await user.click(screen.getByTestId("automation-pause-button"));

      await waitFor(() =>
        expect(client.updateInstance).toHaveBeenCalledWith("auto-1", { enabled: false })
      );
      expect(client.updateAutomation).not.toHaveBeenCalled();
    });

    it("Pause on a PRIVATE automation calls updateAutomation(enabled:false), never updateInstance", async () => {
      const user = userEvent.setup();
      const client = makeClient({}, false);
      renderScreen(client);

      await waitFor(() => expect(screen.getByTestId("automation-pause-button")).toBeTruthy());
      await user.click(screen.getByTestId("automation-pause-button"));

      await waitFor(() =>
        expect(client.updateAutomation).toHaveBeenCalledWith("auto-1", { enabled: false })
      );
      expect(client.updateInstance).not.toHaveBeenCalled();
    });

    it("shows Resume (not Pause) once the automation is disabled, and re-enables it", async () => {
      const user = userEvent.setup();
      const client = makeClient({
        getInstance: vi
          .fn()
          .mockResolvedValue({ ...AUTOMATION, enabled: false, status: "disabled" }),
      });
      renderScreen(client);

      await waitFor(() => expect(screen.getByTestId("automation-pause-button")).toBeTruthy());
      expect(screen.getByTestId("automation-pause-button").textContent).toBe("Resume");
      await user.click(screen.getByTestId("automation-pause-button"));
      await waitFor(() =>
        expect(client.updateInstance).toHaveBeenCalledWith("auto-1", { enabled: true })
      );
    });

    it("an 'error' status shows a dedicated Resume button calling resumeInstance, not the pause toggle", async () => {
      const user = userEvent.setup();
      const client = makeClient({
        getInstance: vi.fn().mockResolvedValue({ ...AUTOMATION, status: "error" }),
      });
      renderScreen(client);

      await waitFor(() => expect(screen.getByTestId("automation-resume-button")).toBeTruthy());
      expect(screen.queryByTestId("automation-pause-button")).toBeNull();
      await user.click(screen.getByTestId("automation-resume-button"));
      await waitFor(() => expect(client.resumeInstance).toHaveBeenCalledWith("auto-1"));
    });
  });

  describe("delete", () => {
    it("requires confirmation, then calls deleteInstance and onDeleted", async () => {
      const user = userEvent.setup();
      const client = makeClient();
      const onDeleted = vi.fn();
      renderScreen(client, { onDeleted });

      await waitFor(() => expect(screen.getByTestId("automation-delete-button")).toBeTruthy());
      await user.click(screen.getByTestId("automation-delete-button"));
      expect(client.deleteInstance).not.toHaveBeenCalled();

      await user.click(screen.getByTestId("automation-delete-confirm"));
      await waitFor(() => expect(client.deleteInstance).toHaveBeenCalledWith("auto-1"));
      await waitFor(() => expect(onDeleted).toHaveBeenCalledOnce());
    });

    it("a private automation's delete calls deleteAutomation, never deleteInstance", async () => {
      const user = userEvent.setup();
      const client = makeClient({}, false);
      renderScreen(client);

      await waitFor(() => expect(screen.getByTestId("automation-delete-button")).toBeTruthy());
      await user.click(screen.getByTestId("automation-delete-button"));
      await user.click(screen.getByTestId("automation-delete-confirm"));

      await waitFor(() => expect(client.deleteAutomation).toHaveBeenCalledWith("auto-1"));
      expect(client.deleteInstance).not.toHaveBeenCalled();
    });
  });

  describe("run history — ownership scoping and thread bridge", () => {
    it("fetches run history scoped to THIS automation's id, never another's", async () => {
      const client = makeClient();
      renderScreen(client);

      await waitFor(() => expect(client.listAutomationRuns).toHaveBeenCalledWith("auto-1"));
    });

    it("clicking 'open thread ›' calls onOpenThread with the run's conversation id", async () => {
      const user = userEvent.setup();
      const client = makeClient();
      const onOpenThread = vi.fn();
      renderScreen(client, { onOpenThread });

      await waitFor(() => expect(screen.getByText("open thread ›")).toBeTruthy());
      await user.click(screen.getByText("open thread ›"));
      expect(onOpenThread).toHaveBeenCalledWith("conv-1");
    });

    it("shows an empty state when the automation has never run", async () => {
      const client = makeClient({ listAutomationRuns: vi.fn().mockResolvedValue([]) });
      renderScreen(client);

      await waitFor(() => expect(screen.getByText("This automation hasn't run yet.")).toBeTruthy());
    });
  });

  describe("Edit", () => {
    it("a blueprint instance's Edit opens the inline params form, not onEditPrivate", async () => {
      const user = userEvent.setup();
      const client = makeClient();
      const onEditPrivate = vi.fn();
      renderScreen(client, { onEditPrivate });

      await waitFor(() => expect(screen.getByTestId("automation-edit-button")).toBeTruthy());
      await user.click(screen.getByTestId("automation-edit-button"));

      expect(screen.getByTestId("automation-params-form")).toBeTruthy();
      expect(onEditPrivate).not.toHaveBeenCalled();
      expect(screen.queryByTestId("automation-steps-summary")).toBeNull();
    });

    it("a private automation's Edit calls onEditPrivate instead of opening a form", async () => {
      const user = userEvent.setup();
      const client = makeClient({}, false);
      const onEditPrivate = vi.fn();
      renderScreen(client, { onEditPrivate });

      await waitFor(() => expect(screen.getByTestId("automation-edit-button")).toBeTruthy());
      await user.click(screen.getByTestId("automation-edit-button"));

      expect(onEditPrivate).toHaveBeenCalledOnce();
      expect(screen.queryByTestId("automation-params-form")).toBeNull();
    });

    it("saving the params form calls updateInstance with the edited values and returns to the summary", async () => {
      const user = userEvent.setup();
      const client = makeClient();
      renderScreen(client);

      await waitFor(() => expect(screen.getByTestId("automation-edit-button")).toBeTruthy());
      await user.click(screen.getByTestId("automation-edit-button"));
      await user.click(screen.getByText("Save"));

      await waitFor(() =>
        expect(client.updateInstance).toHaveBeenCalledWith("auto-1", {
          params: {},
          schedule: { cron: "0 9 * * *", timezone: "UTC" },
        })
      );
      await waitFor(() => expect(screen.getByTestId("automation-steps-summary")).toBeTruthy());
    });
  });

  describe("run now", () => {
    it("polls run history until terminal before refetching, and calls onRunSettled", async () => {
      const user = userEvent.setup();
      const onRunSettled = vi.fn();
      // A FRESH run, computed LAZILY on each call (started "now") — the
      // poll must see this as the new, terminal run relative to the
      // startedAfter timestamp captured right before the click (itself
      // computed later still); the initial load's stale RUN (2026-08-24)
      // must not be mistaken for it. A precomputed literal timestamp would
      // race startedAfter's own later capture and flake red.
      const client = makeClient({
        listAutomationRuns: vi
          .fn()
          .mockImplementation(() =>
            Promise.resolve([{ ...RUN, started_at: new Date().toISOString() }])
          ),
      });
      renderScreen(client, { onRunSettled });

      await waitFor(() => expect(screen.getByTestId("automation-run-now-button")).toBeTruthy());
      await user.click(screen.getByTestId("automation-run-now-button"));

      await waitFor(() => expect(client.runInstance).toHaveBeenCalledWith("auto-1"));
      await waitFor(() => expect(onRunSettled).toHaveBeenCalledOnce());
    });

    it("a private automation's Run now calls runAutomation, never runInstance", async () => {
      const user = userEvent.setup();
      const freshRun = { ...RUN, started_at: new Date().toISOString() };
      const client = makeClient(
        { listAutomationRuns: vi.fn().mockResolvedValue([freshRun]) },
        false
      );
      renderScreen(client);

      await waitFor(() => expect(screen.getByTestId("automation-run-now-button")).toBeTruthy());
      await user.click(screen.getByTestId("automation-run-now-button"));

      await waitFor(() => expect(client.runAutomation).toHaveBeenCalledWith("auto-1"));
      expect(client.runInstance).not.toHaveBeenCalled();
    });
  });

  describe("unmount safety", () => {
    it("aborts the in-flight run-now poll when the screen unmounts", async () => {
      const user = userEvent.setup();
      const onRunSettled = vi.fn();
      const client = makeClient({
        // Never resolves to a terminal run — if the poll weren't aborted
        // on unmount, it would keep calling this every intervalMs until
        // its 30s timeout.
        listAutomationRuns: vi
          .fn()
          .mockResolvedValue([{ ...RUN, status: "running", started_at: new Date().toISOString() }]),
      });
      const abortSpy = vi.spyOn(AbortController.prototype, "abort");
      const { unmount } = renderScreen(client, { onRunSettled });

      await waitFor(() => expect(screen.getByTestId("automation-run-now-button")).toBeTruthy());
      await user.click(screen.getByTestId("automation-run-now-button"));
      await waitFor(() => expect(client.listAutomationRuns).toHaveBeenCalled());

      unmount();

      expect(abortSpy).toHaveBeenCalled();
      abortSpy.mockRestore();
    });
  });

  describe("Escape", () => {
    it("closes the whole screen when nothing is open", async () => {
      const client = makeClient();
      const onClose = vi.fn();
      renderScreen(client, { onClose });
      await waitFor(() => expect(screen.getByTestId("automation-status-pill")).toBeTruthy());

      fireEvent.keyDown(document, { key: "Escape" });
      expect(onClose).toHaveBeenCalledOnce();
    });

    it("cancels the delete confirm FIRST, without closing the screen", async () => {
      const user = userEvent.setup();
      const client = makeClient();
      const onClose = vi.fn();
      renderScreen(client, { onClose });
      await waitFor(() => expect(screen.getByTestId("automation-delete-button")).toBeTruthy());
      await user.click(screen.getByTestId("automation-delete-button"));
      expect(screen.getByTestId("automation-delete-confirm")).toBeTruthy();

      fireEvent.keyDown(document, { key: "Escape" });
      expect(onClose).not.toHaveBeenCalled();
      expect(screen.queryByTestId("automation-delete-confirm")).toBeNull();
    });

    it("cancels the inline edit-params form FIRST, without closing the screen", async () => {
      const user = userEvent.setup();
      const client = makeClient();
      const onClose = vi.fn();
      renderScreen(client, { onClose });
      await waitFor(() => expect(screen.getByTestId("automation-edit-button")).toBeTruthy());
      await user.click(screen.getByTestId("automation-edit-button"));
      expect(screen.getByTestId("automation-params-form")).toBeTruthy();

      fireEvent.keyDown(document, { key: "Escape" });
      expect(onClose).not.toHaveBeenCalled();
      expect(screen.queryByTestId("automation-params-form")).toBeNull();
    });
  });

  describe("Escape with a changed Edit form, and sidebar notifications", () => {
    it("Escape on an Edit form with a changed value leaves through onClose (the host asks) instead of silently cancelling", async () => {
      const user = userEvent.setup();
      const onClose = vi.fn();
      renderScreen(makeClient(), { onClose });
      await waitFor(() => expect(screen.getByTestId("automation-edit-button")).toBeTruthy());
      await user.click(screen.getByTestId("automation-edit-button"));
      fireEvent.change(screen.getByLabelText("Time"), { target: { value: "10:30" } });

      fireEvent.keyDown(document, { key: "Escape" });
      expect(onClose).toHaveBeenCalledOnce();
      expect(screen.getByTestId("automation-params-form")).toBeTruthy();
    });

    it("resuming tells the host", async () => {
      const user = userEvent.setup();
      const onAutomationsChanged = vi.fn();
      const errored = { ...AUTOMATION, status: "error", last_error: "boom" };
      renderScreen(makeClient({ getInstance: vi.fn().mockResolvedValue(errored) }), {
        onAutomationsChanged,
      });
      await waitFor(() => expect(screen.getByTestId("automation-resume-button")).toBeTruthy());
      await user.click(screen.getByTestId("automation-resume-button"));
      await waitFor(() => expect(onAutomationsChanged).toHaveBeenCalledOnce());
    });

    it("a saved Edit tells the host", async () => {
      const user = userEvent.setup();
      const onAutomationsChanged = vi.fn();
      renderScreen(makeClient(), { onAutomationsChanged });
      await waitFor(() => expect(screen.getByTestId("automation-edit-button")).toBeTruthy());
      await user.click(screen.getByTestId("automation-edit-button"));
      fireEvent.change(screen.getByLabelText("Time"), { target: { value: "10:30" } });
      expect(onAutomationsChanged).not.toHaveBeenCalled();
      await user.click(screen.getByRole("button", { name: "Save" }));
      await waitFor(() => expect(onAutomationsChanged).toHaveBeenCalledOnce());
    });

    it("pausing tells the host (the sidebar's Running row follows)", async () => {
      const user = userEvent.setup();
      const onAutomationsChanged = vi.fn();
      renderScreen(makeClient(), { onAutomationsChanged });
      await waitFor(() => expect(screen.getByTestId("automation-status-pill")).toBeTruthy());
      await user.click(screen.getByRole("button", { name: /pause/i }));
      await waitFor(() => expect(onAutomationsChanged).toHaveBeenCalled());
    });
  });

  describe("Webhook credentials section (UI)", () => {
    const WEBHOOK_AUTOMATION = {
      ...AUTOMATION,
      webhooks: [
        {
          step_id: "step-trigger",
          rotate_token: "step-trigger",
          step_name: "Scheduled",
          url: "https://collhive.example/api/automations/webhooks/abc",
          auth_mode: "token",
          signature_header: null,
          secret: null,
        },
      ],
    };

    it("renders a row per automation.webhooks entry", async () => {
      const client = makeClient({
        getInstance: vi.fn().mockResolvedValue(WEBHOOK_AUTOMATION),
      });
      renderScreen(client);

      await waitFor(() => expect(screen.getByTestId("webhook-credentials")).toBeTruthy());
      expect(
        screen.getByText("https://collhive.example/api/automations/webhooks/abc")
      ).toBeTruthy();
    });

    it("shows the empty state when the automation has no webhook trigger", async () => {
      const client = makeClient();
      renderScreen(client);

      await waitFor(() => expect(screen.getByTestId("automation-status-pill")).toBeTruthy());
      expect(screen.getByText(/no webhook trigger/i)).toBeTruthy();
      expect(screen.queryByTestId("webhook-credentials")).toBeNull();
    });

    it("a BLUEPRINT instance rotates via rotateInstanceWebhookSecret(automationId, stepId), never rotateWebhookSecret", async () => {
      const user = userEvent.setup();
      const client = makeClient(
        { getInstance: vi.fn().mockResolvedValue(WEBHOOK_AUTOMATION) },
        true
      );
      renderScreen(client);

      await waitFor(() => expect(screen.getByTestId("webhook-credentials")).toBeTruthy());
      await user.click(screen.getByTestId("webhook-rotate-step-trigger"));
      await user.click(screen.getByTestId("webhook-rotate-confirm-step-trigger"));

      await waitFor(() =>
        expect(client.rotateInstanceWebhookSecret).toHaveBeenCalledWith("auto-1", "step-trigger")
      );
      expect(client.rotateWebhookSecret).not.toHaveBeenCalled();
    });

    it("a PRIVATE automation rotates via rotateWebhookSecret(automationId, stepId), never rotateInstanceWebhookSecret", async () => {
      const user = userEvent.setup();
      const client = makeClient(
        { getAutomation: vi.fn().mockResolvedValue(WEBHOOK_AUTOMATION) },
        false
      );
      renderScreen(client);

      await waitFor(() => expect(screen.getByTestId("webhook-credentials")).toBeTruthy());
      await user.click(screen.getByTestId("webhook-rotate-step-trigger"));
      await user.click(screen.getByTestId("webhook-rotate-confirm-step-trigger"));

      await waitFor(() =>
        expect(client.rotateWebhookSecret).toHaveBeenCalledWith("auto-1", "step-trigger")
      );
      expect(client.rotateInstanceWebhookSecret).not.toHaveBeenCalled();
    });

    it("reveals the rotated secret once, and it never survives into the automation state that other actions (e.g. Run now) re-render from", async () => {
      const user = userEvent.setup();
      const client = makeClient({
        getInstance: vi.fn().mockResolvedValue(WEBHOOK_AUTOMATION),
        rotateInstanceWebhookSecret: vi.fn().mockResolvedValue({
          ...WEBHOOK_AUTOMATION,
          webhooks: [{ ...WEBHOOK_AUTOMATION.webhooks[0], secret: "rotated-once-secret" }],
        }),
      });
      renderScreen(client);

      await waitFor(() => expect(screen.getByTestId("webhook-credentials")).toBeTruthy());
      await user.click(screen.getByTestId("webhook-rotate-step-trigger"));
      await user.click(screen.getByTestId("webhook-rotate-confirm-step-trigger"));

      await waitFor(() => expect(screen.getByText("rotated-once-secret")).toBeTruthy());
      await user.click(screen.getByRole("button", { name: "Done" }));
      expect(screen.queryByText("rotated-once-secret")).toBeNull();
    });
  });
});

describe("AutomationInstanceScreen — an OWN automation's persona", () => {
  const OWN = {
    ...AUTOMATION,
    persona_id: "p-sales",
    persona_name: "Sales Ops",
    persona_reachable: true,
    steps: [
      ...AUTOMATION.steps,
      {
        id: "step-mine",
        block_id: "block-generic",
        role: "action",
        position: 1,
        params: { prompt: "recap" },
        personal_skill_id: "skill-mine",
      },
      {
        id: "step-gone",
        block_id: "block-generic",
        role: "action",
        position: 2,
        params: { prompt: "x" },
        personal_skill_id: null,
        personal_skill_deleted: true,
      },
    ],
  };

  function ownClient(overrides: Record<string, unknown> = {}) {
    return makeClient(
      {
        getAutomation: vi.fn().mockResolvedValue(OWN),
        listAutomationPersonalSkills: vi
          .fn()
          .mockResolvedValue([{ skill_id: "skill-mine", display_name: "Weekly recap" }]),
        ...overrides,
      },
      false
    );
  }

  it("shows the persona read-only, personal steps by skill name with the only-you marker, and the deleted-skill text", async () => {
    renderScreen(ownClient());
    expect((await screen.findByTestId("automation-persona-line")).textContent).toBe(
      "Runs as Sales Ops"
    );
    const steps = screen.getByTestId("automation-steps-summary");
    expect(steps.textContent).toContain("Weekly recap");
    expect(steps.textContent).toContain("only you");
    expect(steps.textContent).toContain("This skill was deleted. Replace or remove this step.");
  });

  it("a dormant automation reads 'Paused: can't reach <persona>' and cannot be run or resumed", async () => {
    const dormant = { ...OWN, persona_reachable: false, enabled: false, status: "disabled" };
    renderScreen(ownClient({ getAutomation: vi.fn().mockResolvedValue(dormant) }));

    expect((await screen.findByTestId("automation-persona-line")).textContent).toBe(
      "Paused: can't reach Sales Ops"
    );
    expect((screen.getByTestId("automation-run-now-button") as HTMLButtonElement).disabled).toBe(
      true
    );
    expect((screen.getByTestId("automation-pause-button") as HTMLButtonElement).disabled).toBe(
      true
    );
  });
});
