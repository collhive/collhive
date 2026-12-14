/**
 * Continue / ↻ Retry on a failed run's row in the automation's
 * Recent runs: a click calls the retry / continue route for that
 * run, waits for the new run, and refetches the history; a refusal shows
 * under the history; the buttons disable while one is going.
 */
import { render, screen, waitFor } from "@testing-library/react";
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

const FAILED = {
  id: "run-failed",
  trigger: "webhook",
  started_at: "2026-10-20T09:00:00Z",
  finished_at: "2026-10-20T09:01:00Z",
  status: "error",
  error: "The automation hit an unexpected error.",
  token_usage: null,
  conversation_id: null,
  can_retry: true,
  can_continue: true,
  wrote: false,
  wrote_tools: [],
};

const NEW_RUN = {
  id: "run-new",
  trigger: "webhook",
  started_at: "2099-01-01T00:00:00Z",
  finished_at: "2099-01-01T00:01:00Z",
  status: "success",
  error: null,
  token_usage: null,
  conversation_id: null,
  can_retry: false,
  can_continue: false,
  wrote: false,
  wrote_tools: [],
  retry_of_run_id: "run-failed",
};

describe("AutomationInstanceScreen — Retry / Continue of a failed run", () => {
  it("Retry calls the retry route for that run, then refetches the history", async () => {
    const listAutomationRuns = vi
      .fn()
      .mockResolvedValueOnce([FAILED])
      // the poll after the 202, then the refetch
      .mockResolvedValue([NEW_RUN, FAILED]);
    const retryAutomationRun = vi
      .fn()
      .mockResolvedValue({ automation_id: "auto-1", status: "started" });
    const onRunSettled = vi.fn();
    renderScreen(makeClient({ listAutomationRuns, retryAutomationRun }), { onRunSettled });

    await waitFor(() => expect(screen.getByTestId("run-history-row-run-failed")).toBeTruthy());
    await userEvent.click(screen.getByRole("button", { name: "Retry" }));

    await waitFor(() => expect(retryAutomationRun).toHaveBeenCalledWith("auto-1", "run-failed"));
    await waitFor(() => expect(screen.getByTestId("run-history-row-run-new")).toBeTruthy());
    expect(onRunSettled).toHaveBeenCalledTimes(1);
  });

  it("Continue calls the continue route and never the retry route", async () => {
    const continueAutomationRun = vi
      .fn()
      .mockResolvedValue({ automation_id: "auto-1", status: "started" });
    const retryAutomationRun = vi.fn();
    renderScreen(
      makeClient({
        listAutomationRuns: vi.fn().mockResolvedValue([NEW_RUN, FAILED]),
        continueAutomationRun,
        retryAutomationRun,
      })
    );

    await waitFor(() => expect(screen.getByTestId("run-history-row-run-failed")).toBeTruthy());
    await userEvent.click(screen.getByRole("button", { name: "Continue" }));
    await waitFor(() => expect(continueAutomationRun).toHaveBeenCalledWith("auto-1", "run-failed"));
    expect(retryAutomationRun).not.toHaveBeenCalled();
  });

  it("a run that wrote asks first, and Cancel starts nothing", async () => {
    const retryAutomationRun = vi.fn();
    renderScreen(
      makeClient({
        listAutomationRuns: vi
          .fn()
          .mockResolvedValue([{ ...FAILED, wrote: true, wrote_tools: ["chat delivery"] }]),
        retryAutomationRun,
      })
    );
    await waitFor(() => expect(screen.getByTestId("run-history-row-run-failed")).toBeTruthy());
    await userEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(screen.getByTestId("retry-confirm").textContent).toContain("This run already ran");
    await userEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(retryAutomationRun).not.toHaveBeenCalled();
  });

  it("shows a refusal under the history", async () => {
    const { ApiError } = await import("@collhive/api-client");
    renderScreen(
      makeClient({
        listAutomationRuns: vi.fn().mockResolvedValue([FAILED]),
        continueAutomationRun: vi.fn().mockRejectedValue(
          new ApiError(409, {
            code: "rerun_graph_edited",
            message: "The automation was edited since this run, so it can only be retried.",
          } as unknown as string)
        ),
      })
    );
    await waitFor(() => expect(screen.getByTestId("run-history-row-run-failed")).toBeTruthy());
    await userEvent.click(screen.getByRole("button", { name: "Continue" }));
    await waitFor(() =>
      expect(screen.getByTestId("run-redo-error").textContent).toContain("edited since this run")
    );
  });

  it("a run past 7 days (no can_retry) shows no controls", async () => {
    renderScreen(
      makeClient({
        listAutomationRuns: vi
          .fn()
          .mockResolvedValue([{ ...FAILED, can_retry: false, can_continue: false }]),
      })
    );
    await waitFor(() => expect(screen.getByTestId("run-history-row-run-failed")).toBeTruthy());
    expect(screen.queryByTestId("run-redo-controls")).toBeNull();
  });
});
