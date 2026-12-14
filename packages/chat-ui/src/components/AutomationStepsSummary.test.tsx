import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import AutomationStepsSummary from "./AutomationStepsSummary";

const steps = [
  {
    id: "s-trigger",
    block_id: "b-trigger",
    role: "trigger",
    position: 0,
    params: { cron: "0 9 * * *" },
    output_key: null,
    container_step_id: null,
    next_run_at: null,
  },
  {
    id: "s-action",
    block_id: "b-action",
    role: "action",
    position: 1,
    params: { focus: "renewals" },
    output_key: null,
    container_step_id: null,
    next_run_at: null,
  },
  {
    id: "s-delivery",
    block_id: "b-delivery",
    role: "delivery",
    position: 2,
    params: {},
    output_key: null,
    container_step_id: null,
    next_run_at: null,
  },
];

function blockMap() {
  return new Map([
    [
      "b-trigger",
      { id: "b-trigger", kind: "trigger", subtype: "scheduled", display_name: "Scheduled" },
    ],
    [
      "b-action",
      {
        id: "b-action",
        kind: "action",
        subtype: "ai_step",
        display_name: "Prep account brief",
      },
    ],
    [
      "b-delivery",
      {
        id: "b-delivery",
        kind: "delivery",
        subtype: "chat",
        display_name: "Post to the Daily Digest thread",
      },
    ],
  ]) as unknown as Map<string, never>;
}

describe("AutomationStepsSummary", () => {
  it("shows the backend's schedule summary when the trigger carries one", () => {
    const withSummary = [
      { ...(steps as never[])[0], schedule_summary: "Weekdays at 09:00 (UTC)" },
      ...(steps as never[]).slice(1),
    ];
    render(<AutomationStepsSummary steps={withSummary as never} blockById={blockMap()} />);
    expect(screen.getByText("Scheduled · Weekdays at 09:00 (UTC)")).toBeTruthy();
  });

  it("a spread never reads as a fixed time, with or without the backend's summary", () => {
    const base = (steps as never[])[0] as { params: object };
    const windowed = {
      ...base,
      params: { cron: "0 9 * * *", jitter_seconds: 7200 },
      schedule_summary: "Every day between 09:00 and 11:00 (UTC)",
    };
    const { unmount } = render(
      <AutomationStepsSummary
        steps={[windowed, ...(steps as never[]).slice(1)] as never}
        blockById={blockMap()}
      />
    );
    expect(screen.getByText("Scheduled · Every day between 09:00 and 11:00 (UTC)")).toBeTruthy();
    unmount();
    // an edited draft has no summary yet: the raw-cron text still says it is a window
    render(
      <AutomationStepsSummary
        steps={[{ ...windowed, schedule_summary: null }, ...(steps as never[]).slice(1)] as never}
        blockById={blockMap()}
      />
    );
    expect(
      screen.getByText("Scheduled · cron 0 9 * * * · UTC, at a random time up to 2 h after")
    ).toBeTruthy();
  });

  it("renders one row per step, in position order, with the trigger's schedule and the AI step's focus", () => {
    render(<AutomationStepsSummary steps={steps as never} blockById={blockMap()} />);

    expect(screen.getByText("Scheduled · cron 0 9 * * * · UTC")).toBeTruthy();
    expect(screen.getByText("Prep account brief · focus: renewals")).toBeTruthy();
    expect(screen.getByText("Post to the Daily Digest thread")).toBeTruthy();
  });

  it("orders rows by position even when passed out of order", () => {
    const shuffled = [steps[2], steps[0], steps[1]];
    render(<AutomationStepsSummary steps={shuffled as never} blockById={blockMap()} />);
    const rows = screen.getByTestId("automation-steps-summary").children;
    expect(rows[0].textContent).toContain("TRIGGER");
    expect(rows[1].textContent).toContain("ACTION");
    expect(rows[2].textContent).toContain("DELIVERY");
  });
});
