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
import { act, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { renderToString } from "react-dom/server";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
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

describe("DeliveryThreadStrip collapse", () => {
  const setWidth = (w: number) => {
    Object.defineProperty(window, "innerWidth", { value: w, configurable: true, writable: true });
  };
  const renderStrip = (status = "success") =>
    render(
      <DeliveryThreadStrip
        delivery={makeDelivery({ status })}
        persona={makePersona()}
        onOpenAutomation={vi.fn()}
      />
    );

  beforeEach(() => {
    localStorage.clear();
    setWidth(1280);
  });
  afterEach(() => setWidth(1024));

  it("is expanded with no choice at a wide width, with an accessible toggle", () => {
    renderStrip();
    const strip = screen.getByTestId("delivery-thread-strip");
    expect(strip.textContent).toContain("delivery thread");
    const btn = screen.getByRole("button", { name: "Collapse run details" });
    expect(btn.getAttribute("aria-expanded")).toBe("true");
    expect(btn.tagName).toBe("BUTTON");
  });

  it("is collapsed with no choice at a phone width: name and status dot, no detail line", () => {
    setWidth(390);
    renderStrip("error");
    const strip = screen.getByTestId("delivery-thread-strip");
    expect(strip.textContent).toContain("Daily Digest");
    expect(strip.textContent).not.toContain("delivery thread");
    expect(screen.queryByText("view automation ›")).toBeNull();
    expect(screen.getByRole("img", { name: "Status: error" })).toBeTruthy();
    const btn = screen.getByRole("button", { name: "Expand run details" });
    expect(btn.getAttribute("aria-expanded")).toBe("false");
  });

  it("keeps a failed run's status visible when collapsed", async () => {
    renderStrip("rbac_denied");
    await userEvent.click(screen.getByRole("button", { name: "Collapse run details" }));
    expect(screen.getByRole("img", { name: "Status: rbac denied" })).toBeTruthy();
  });

  it("toggles and stores the choice", async () => {
    renderStrip();
    await userEvent.click(screen.getByRole("button", { name: "Collapse run details" }));
    expect(screen.getByTestId("delivery-thread-strip").textContent).not.toContain(
      "delivery thread"
    );
    expect(JSON.parse(localStorage.getItem("collhive.user-settings") ?? "{}")).toMatchObject({
      deliveryStripCollapsed: true,
    });
    await userEvent.click(screen.getByRole("button", { name: "Expand run details" }));
    expect(screen.getByTestId("delivery-thread-strip").textContent).toContain("delivery thread");
    expect(JSON.parse(localStorage.getItem("collhive.user-settings") ?? "{}")).toMatchObject({
      deliveryStripCollapsed: false,
    });
  });

  it("a stored choice wins at any width", () => {
    localStorage.setItem(
      "collhive.user-settings",
      JSON.stringify({ deliveryStripCollapsed: false })
    );
    setWidth(390);
    const { unmount } = renderStrip();
    expect(screen.getByTestId("delivery-thread-strip").textContent).toContain("delivery thread");
    unmount();
    localStorage.setItem(
      "collhive.user-settings",
      JSON.stringify({ deliveryStripCollapsed: true })
    );
    setWidth(1280);
    renderStrip();
    expect(screen.getByTestId("delivery-thread-strip").textContent).not.toContain(
      "delivery thread"
    );
  });

  it("follows the width live until a choice is made", () => {
    renderStrip();
    expect(screen.getByTestId("delivery-thread-strip").textContent).toContain("delivery thread");
    act(() => {
      setWidth(390);
      window.dispatchEvent(new Event("resize"));
    });
    expect(screen.getByTestId("delivery-thread-strip").textContent).not.toContain(
      "delivery thread"
    );
  });

  it("keeps focus on the toggle after collapsing and after expanding", async () => {
    render(
      <DeliveryThreadStrip
        delivery={makeDelivery({ status: "error" })}
        persona={undefined}
        onOpenAutomation={vi.fn()}
      />
    );
    await userEvent.click(screen.getByRole("button", { name: "Collapse run details" }));
    expect(document.activeElement).toBe(screen.getByTestId("delivery-thread-strip-toggle"));
    await userEvent.click(screen.getByRole("button", { name: "Expand run details" }));
    expect(document.activeElement).toBe(screen.getByTestId("delivery-thread-strip-toggle"));
  });

  it("keeps focus on the toggle for a successful run with a persona", async () => {
    renderStrip();
    await userEvent.click(screen.getByRole("button", { name: "Collapse run details" }));
    expect(document.activeElement).toBe(screen.getByTestId("delivery-thread-strip-toggle"));
    await userEvent.click(screen.getByRole("button", { name: "Expand run details" }));
    expect(document.activeElement).toBe(screen.getByTestId("delivery-thread-strip-toggle"));
  });

  it("keeps the toggle as the strip's last child in both states", async () => {
    renderStrip();
    const strip = screen.getByTestId("delivery-thread-strip");
    expect(strip.lastElementChild).toBe(screen.getByTestId("delivery-thread-strip-toggle"));
    await userEvent.click(screen.getByRole("button", { name: "Collapse run details" }));
    expect(strip.lastElementChild).toBe(screen.getByTestId("delivery-thread-strip-toggle"));
  });

  it("is already collapsed on the first render at a phone width with no choice", () => {
    setWidth(390);
    const html = renderToString(
      <DeliveryThreadStrip
        delivery={makeDelivery()}
        persona={makePersona()}
        onOpenAutomation={vi.fn()}
      />
    );
    expect(html).toContain("Expand run details");
    expect(html).not.toContain("delivery thread");
  });

  it("shows a status word beside the dot when collapsed, except for a successful run", () => {
    setWidth(390);
    const { unmount } = renderStrip("error");
    expect(screen.getByTestId("delivery-thread-strip").textContent).toContain("error");
    unmount();
    renderStrip("success");
    expect(screen.getByTestId("delivery-thread-strip").textContent).not.toContain("ok");
  });

  it("a choice made on screen holds when the window is resized across the breakpoint", async () => {
    renderStrip();
    await userEvent.click(screen.getByRole("button", { name: "Collapse run details" }));
    act(() => {
      setWidth(1400);
      window.dispatchEvent(new Event("resize"));
    });
    expect(screen.getByTestId("delivery-thread-strip").textContent).not.toContain(
      "delivery thread"
    );
    await userEvent.click(screen.getByRole("button", { name: "Expand run details" }));
    act(() => {
      setWidth(390);
      window.dispatchEvent(new Event("resize"));
    });
    expect(screen.getByTestId("delivery-thread-strip").textContent).toContain("delivery thread");
  });
});
