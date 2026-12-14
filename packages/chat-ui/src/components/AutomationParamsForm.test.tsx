import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import AutomationParamsForm from "./AutomationParamsForm";

const triggerStep = {
  id: "step-trigger",
  block_id: "block-trigger",
  role: "trigger",
  position: 0,
  params: { cron: "0 9 * * *" },
  output_key: null,
  container_step_id: null,
  next_run_at: null,
};

const actionStep = {
  id: "step-action",
  block_id: "block-action",
  role: "action",
  position: 1,
  params: { focus: "renewals" },
  output_key: null,
  container_step_id: null,
  next_run_at: null,
};

const deliveryStep = {
  id: "step-delivery",
  block_id: "block-delivery",
  role: "delivery",
  position: 2,
  params: {},
  output_key: null,
  container_step_id: null,
  next_run_at: null,
};

function blockMap() {
  return new Map([
    [
      "block-trigger",
      { id: "block-trigger", kind: "trigger", subtype: "scheduled", display_name: "Scheduled" },
    ],
    [
      "block-action",
      {
        id: "block-action",
        kind: "action",
        subtype: "ai_step",
        display_name: "Prep account brief",
        parameter_schema: { properties: { focus: { type: "string" } } },
      },
    ],
    [
      "block-delivery",
      { id: "block-delivery", kind: "delivery", subtype: "chat", display_name: "Chat Delivery" },
    ],
  ]) as unknown as Map<string, never>;
}

describe("AutomationParamsForm", () => {
  it("opens the schedule editor on the saved schedule and pre-fills each declared param from the step's current values", () => {
    render(
      <AutomationParamsForm
        steps={[triggerStep, actionStep, deliveryStep] as never}
        blockById={blockMap()}
        submitLabel="Enable"
        submitting={false}
        error={null}
        onSubmit={vi.fn()}
        onCancel={vi.fn()}
      />
    );

    expect(screen.getByLabelText("Repeat")).toHaveValue("daily");
    expect(screen.getByLabelText("Time")).toHaveValue("09:00");
    expect(screen.getByLabelText("Timezone")).toHaveValue("UTC");
    expect(screen.getByLabelText("focus")).toHaveValue("renewals");
    // The delivery step has no declared parameter_schema properties — no
    // field for it at all, and it's not the trigger either.
    expect(screen.queryByTestId("automation-params-step-step-delivery")).toBeNull();
  });

  it("submits the edited schedule and step params, keyed by step id", () => {
    const onSubmit = vi.fn();
    render(
      <AutomationParamsForm
        steps={[triggerStep, actionStep, deliveryStep] as never}
        blockById={blockMap()}
        submitLabel="Enable"
        submitting={false}
        error={null}
        onSubmit={onSubmit}
        onCancel={vi.fn()}
      />
    );

    fireEvent.change(screen.getByLabelText("Time"), { target: { value: "10:30" } });
    fireEvent.change(screen.getByLabelText("focus"), {
      target: { value: "large accounts only" },
    });
    fireEvent.click(screen.getByText("Enable"));

    expect(onSubmit).toHaveBeenCalledWith({
      params: { "step-action": { focus: "large accounts only" } },
      scheduleStepId: "step-trigger",
      schedule: { cron: "30 10 * * *", timezone: "UTC" },
    });
  });

  it("omits a still-empty optional KEY from a step's submitted params, but keeps the step's own entry", () => {
    const onSubmit = vi.fn();
    // A step whose only declared property was never filled — the form
    // pre-fills it "" (no existing value to show), and that "" must NOT
    // be submitted as a literal empty-string override. The step's own
    // entry in `params` must still be present (as `{}`) — DROPPING the
    // whole step (the original, overshot shape) turns a cleared
    // REQUIRED field into a silent no-op instead of the backend's own 400,
    // and makes an all-optional step impossible to ever clear.
    const untouchedActionStep = {
      ...actionStep,
      id: "step-action-empty",
      params: {},
    };
    render(
      <AutomationParamsForm
        steps={[untouchedActionStep] as never}
        blockById={blockMap()}
        submitLabel="Save"
        submitting={false}
        error={null}
        onSubmit={onSubmit}
        onCancel={vi.fn()}
      />
    );

    fireEvent.click(screen.getByText("Save"));

    expect(onSubmit).toHaveBeenCalledWith({
      params: { "step-action-empty": {} },
      scheduleStepId: null,
      schedule: null,
    });
  });

  it("clearing a step's LAST filled field still sends that step's entry (empty), not an omitted step", () => {
    const onSubmit = vi.fn();
    render(
      <AutomationParamsForm
        steps={[actionStep] as never}
        blockById={blockMap()}
        submitLabel="Save"
        submitting={false}
        error={null}
        onSubmit={onSubmit}
        onCancel={vi.fn()}
      />
    );

    fireEvent.change(screen.getByLabelText("focus"), { target: { value: "" } });
    fireEvent.click(screen.getByText("Save"));

    expect(onSubmit).toHaveBeenCalledWith({
      params: { "step-action": {} },
      scheduleStepId: null,
      schedule: null,
    });
  });

  it("omits schedule when the blueprint has no scheduled trigger step", () => {
    const onSubmit = vi.fn();
    render(
      <AutomationParamsForm
        steps={[actionStep] as never}
        blockById={blockMap()}
        submitLabel="Save"
        submitting={false}
        error={null}
        onSubmit={onSubmit}
        onCancel={vi.fn()}
      />
    );

    expect(screen.queryByLabelText("Cron (UTC)")).toBeNull();
    fireEvent.click(screen.getByText("Save"));
    expect(onSubmit).toHaveBeenCalledWith({
      params: { "step-action": { focus: "renewals" } },
      scheduleStepId: null,
      schedule: null,
    });
  });

  it("calls onCancel and shows the error message", () => {
    const onCancel = vi.fn();
    render(
      <AutomationParamsForm
        steps={[actionStep] as never}
        blockById={blockMap()}
        submitLabel="Save"
        submitting={false}
        error="Something went wrong"
        onSubmit={vi.fn()}
        onCancel={onCancel}
      />
    );

    expect(screen.getByRole("alert").textContent).toBe("Something went wrong");
    fireEvent.click(screen.getByText("Cancel"));
    expect(onCancel).toHaveBeenCalledOnce();
  });

  it("disables the submit button while submitting", () => {
    render(
      <AutomationParamsForm
        steps={[actionStep] as never}
        blockById={blockMap()}
        submitLabel="Save"
        submitting={true}
        error={null}
        onSubmit={vi.fn()}
        onCancel={vi.fn()}
      />
    );

    expect(screen.getByText("Saving…")).toBeDisabled();
  });

  it("disables submit while the schedule preview is invalid and re-enables it once valid", async () => {
    const previewSchedule = vi
      .fn()
      .mockResolvedValueOnce({ valid: true, summary: "Every day at 09:00 (UTC)", next_runs: [] })
      .mockResolvedValueOnce({ valid: false, error: "Not a valid cron" })
      .mockResolvedValueOnce({ valid: true, summary: "Every day at 10:00 (UTC)", next_runs: [] });
    render(
      <AutomationParamsForm
        steps={[triggerStep, actionStep, deliveryStep] as never}
        blockById={blockMap()}
        submitLabel="Enable"
        submitting={false}
        error={null}
        onSubmit={vi.fn()}
        onCancel={vi.fn()}
        previewSchedule={previewSchedule}
      />
    );
    const submit = screen.getByRole("button", { name: "Enable" });
    expect(submit).toBeDisabled();
    await waitFor(() => expect(submit).toBeEnabled());
    fireEvent.change(screen.getByLabelText("Repeat"), { target: { value: "custom" } });
    fireEvent.change(screen.getByLabelText("Cron expression"), { target: { value: "bad" } });
    await waitFor(() => expect(screen.getByRole("alert")).toHaveTextContent("Not a valid cron"));
    expect(submit).toBeDisabled();
    fireEvent.change(screen.getByLabelText("Cron expression"), { target: { value: "0 10 * * *" } });
    await waitFor(() => expect(submit).toBeEnabled());
  });

  it("keeps an interval that wins over a cron on an untouched save", () => {
    const onSubmit = vi.fn();
    render(
      <AutomationParamsForm
        steps={
          [
            {
              ...triggerStep,
              params: { cron: "0 9 * * *", timezone: "UTC", interval_seconds: 3600 },
            },
            actionStep,
          ] as never
        }
        blockById={blockMap()}
        submitLabel="Save"
        submitting={false}
        error={null}
        onSubmit={onSubmit}
        onCancel={vi.fn()}
      />
    );
    expect(screen.queryByLabelText("Repeat")).toBeNull();
    expect(screen.getByText(/repeats every 1 hour/)).toBeInTheDocument();
    fireEvent.click(screen.getByText("Save"));
    expect(onSubmit.mock.calls[0][0].schedule).toBeNull();
  });

  it("submits the zone the preview checked when the timezone field is cleared", async () => {
    const onSubmit = vi.fn();
    const previewSchedule = vi.fn().mockResolvedValue({ valid: true, summary: "x", next_runs: [] });
    render(
      <AutomationParamsForm
        steps={[triggerStep, actionStep] as never}
        blockById={blockMap()}
        submitLabel="Save"
        submitting={false}
        error={null}
        onSubmit={onSubmit}
        onCancel={vi.fn()}
        previewSchedule={previewSchedule}
      />
    );
    fireEvent.change(screen.getByLabelText("Timezone"), { target: { value: "" } });
    await waitFor(() =>
      expect(previewSchedule).toHaveBeenLastCalledWith({ cron: "0 9 * * *", timezone: "UTC" })
    );
    await waitFor(() => expect(screen.getByText("Save")).toBeEnabled());
    fireEvent.click(screen.getByText("Save"));
    expect(onSubmit.mock.calls[0][0].schedule).toEqual({ cron: "0 9 * * *", timezone: "UTC" });
  });

  it("shows an interval-only schedule read-only and submits no schedule for it", () => {
    const onSubmit = vi.fn();
    render(
      <AutomationParamsForm
        steps={[{ ...triggerStep, params: { interval_seconds: 900 } }, actionStep] as never}
        blockById={blockMap()}
        submitLabel="Save"
        submitting={false}
        error={null}
        onSubmit={onSubmit}
        onCancel={vi.fn()}
      />
    );
    expect(screen.queryByLabelText("Repeat")).toBeNull();
    expect(screen.getByText(/repeats every 15 minutes/)).toBeInTheDocument();
    fireEvent.click(screen.getByText("Save"));
    expect(onSubmit.mock.calls[0][0].schedule).toBeNull();
  });
});

describe("AutomationParamsForm — reports changed values", () => {
  function renderForm(onDirtyChange: (d: boolean) => void) {
    return render(
      <AutomationParamsForm
        steps={[triggerStep, actionStep, deliveryStep] as never}
        blockById={blockMap()}
        submitLabel="Save"
        submitting={false}
        error={null}
        onSubmit={vi.fn()}
        onCancel={vi.fn()}
        onDirtyChange={onDirtyChange}
      />
    );
  }

  it("an untouched form is clean, a changed param is dirty, and putting it back is clean again", () => {
    const onDirtyChange = vi.fn();
    renderForm(onDirtyChange);
    expect(onDirtyChange).toHaveBeenLastCalledWith(false);
    expect(onDirtyChange).not.toHaveBeenCalledWith(true);

    fireEvent.change(screen.getByLabelText("focus"), { target: { value: "pipeline" } });
    expect(onDirtyChange).toHaveBeenLastCalledWith(true);
    fireEvent.change(screen.getByLabelText("focus"), { target: { value: "renewals" } });
    expect(onDirtyChange).toHaveBeenLastCalledWith(false);
  });

  it("a changed schedule is dirty", () => {
    const onDirtyChange = vi.fn();
    renderForm(onDirtyChange);
    fireEvent.change(screen.getByLabelText("Time"), { target: { value: "10:30" } });
    expect(onDirtyChange).toHaveBeenLastCalledWith(true);
  });
});
