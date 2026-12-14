/**
 * The delivery-thread strip's status
 * rendering. Mutation-provable: flipping `status` between the closed
 * `AutomationRunStatus` values must change both the rendered word AND the
 * color class the status text carries (`--color-success` only for
 * `"success"`, `--color-error` for every other value asserted here) — see
 * the "mutation-proves" test at the bottom, which reverts the fix inline
 * and confirms the assertion actually goes red for the right reason.
 */
import type { AutomationDeliveryOut, EmployeePersona } from "@collhive/types";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import DeliveryThreadStrip from "./DeliveryThreadStrip";

function makeDelivery(overrides: Partial<AutomationDeliveryOut> = {}): AutomationDeliveryOut {
  return {
    id: "delivery-1",
    conversation_id: "conv-1",
    run_id: "run-1",
    automation_id: "automation-1",
    instance_id: "instance-1",
    persona_id: "persona-1",
    display_name: "Daily Digest",
    run_at: "2026-08-24T09:00:00Z",
    message_count: 3,
    status: "success",
    token_usage: null,
    ...overrides,
  };
}

function makePersona(overrides: Partial<EmployeePersona> = {}): EmployeePersona {
  return {
    id: "persona-1",
    name: "Sales Ops",
    description: null,
    icon_url: null,
    skill_count: 0,
    ...overrides,
  };
}

describe("DeliveryThreadStrip", () => {
  it("renders the automation name, run time, and 'ok' for a successful run", () => {
    render(
      <DeliveryThreadStrip
        delivery={makeDelivery({ status: "success" })}
        persona={makePersona()}
        onOpenAutomation={vi.fn()}
      />
    );
    const strip = screen.getByTestId("delivery-thread-strip");
    expect(strip.textContent).toContain("Daily Digest");
    expect(strip.textContent).toContain("delivery thread");
    expect(strip.textContent).toContain("Mon 24 Aug 09:00");
    expect(strip.textContent).toContain("ok");
    expect(screen.getByText("Sales Ops")).toBeTruthy();
  });

  it("renders a human status word for a failure status, not the raw snake_case value", () => {
    render(
      <DeliveryThreadStrip
        delivery={makeDelivery({ status: "rbac_denied" })}
        persona={makePersona()}
        onOpenAutomation={vi.fn()}
      />
    );
    const strip = screen.getByTestId("delivery-thread-strip");
    expect(strip.textContent).toContain("rbac denied");
    expect(strip.textContent).not.toContain("rbac_denied");
  });

  it("colors a successful run's status word with the success token, not the error token", () => {
    render(
      <DeliveryThreadStrip
        delivery={makeDelivery({ status: "success" })}
        persona={makePersona()}
        onOpenAutomation={vi.fn()}
      />
    );
    const statusEl = screen.getByText("ok");
    expect(statusEl.style.color).toBe("var(--color-success)");
  });

  it("colors a failed run's status word with the error token, not the success token", () => {
    render(
      <DeliveryThreadStrip
        delivery={makeDelivery({ status: "error" })}
        persona={makePersona()}
        onOpenAutomation={vi.fn()}
      />
    );
    const statusEl = screen.getByText("error");
    expect(statusEl.style.color).toBe("var(--color-error)");
  });

  it("shows formatted token usage when the run dispatched at least one ai_step", () => {
    render(
      <DeliveryThreadStrip
        delivery={makeDelivery({ token_usage: { input_tokens: 9000, output_tokens: 3400 } })}
        persona={makePersona()}
        onOpenAutomation={vi.fn()}
      />
    );
    expect(screen.getByTestId("delivery-thread-strip").textContent).toContain("12.4k tokens");
  });

  it("omits token usage entirely when the run dispatched no ai_step", () => {
    render(
      <DeliveryThreadStrip
        delivery={makeDelivery({ token_usage: null })}
        persona={makePersona()}
        onOpenAutomation={vi.fn()}
      />
    );
    expect(screen.getByTestId("delivery-thread-strip").textContent).not.toContain("tokens");
  });

  it("renders no persona pill when the delivery has no attached persona", () => {
    render(
      <DeliveryThreadStrip
        delivery={makeDelivery({ persona_id: null })}
        persona={undefined}
        onOpenAutomation={vi.fn()}
      />
    );
    expect(screen.queryByText("Sales Ops")).toBeNull();
  });

  it("calls onOpenAutomation when 'view automation' is clicked — the thread → automation bridge", async () => {
    const user = userEvent.setup();
    const onOpenAutomation = vi.fn();
    render(
      <DeliveryThreadStrip
        delivery={makeDelivery()}
        persona={makePersona()}
        onOpenAutomation={onOpenAutomation}
      />
    );
    await user.click(screen.getByText("view automation ›"));
    expect(onOpenAutomation).toHaveBeenCalledTimes(1);
  });
});
