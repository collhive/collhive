/**
 * Sociable tests for the durable composer shell (toolbar +
 * paths bar + content row). No external
 * seams here — pure rendering + one click handler, so nothing is mocked.
 */
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import AutomationComposerShell from "./AutomationComposerShell";

describe("AutomationComposerShell — toolbar", () => {
  it("renders the automation title and an ACTIVE status pill", () => {
    render(
      <AutomationComposerShell
        title="Invoice watch"
        status="active"
        paths={[]}
        countLabel="0 steps"
      >
        <div />
      </AutomationComposerShell>
    );
    expect(screen.getByText("Invoice watch")).toBeTruthy();
    expect(screen.getByText("ACTIVE")).toBeTruthy();
  });

  it("renders an EDITING status pill for the editing status", () => {
    render(
      <AutomationComposerShell
        title="Draft automation"
        status="editing"
        paths={[]}
        countLabel="0 steps"
      >
        <div />
      </AutomationComposerShell>
    );
    expect(screen.getByText("EDITING")).toBeTruthy();
  });

  // The admin blueprint composer's own status vocabulary (decision:
  // "Blueprint status pill = published") — additive,
  // does not touch the employee's "active"/"editing" pair above.
  it("renders a PUBLISHED status pill for the published status", () => {
    render(
      <AutomationComposerShell
        title="Daily Digest"
        status="published"
        paths={[]}
        countLabel="0 steps"
      >
        <div />
      </AutomationComposerShell>
    );
    expect(screen.getByText("PUBLISHED")).toBeTruthy();
  });

  it("renders a DRAFT status pill for the draft status", () => {
    render(
      <AutomationComposerShell title="Daily Digest" status="draft" paths={[]} countLabel="0 steps">
        <div />
      </AutomationComposerShell>
    );
    expect(screen.getByText("DRAFT")).toBeTruthy();
  });

  it("renders titleExtra chrome (e.g. the admin composer's attached-persona chip) after the status pill", () => {
    render(
      <AutomationComposerShell
        title="Daily Digest"
        status="published"
        titleExtra={<span>✦ Sales Ops</span>}
        paths={[]}
        countLabel="0 steps"
      >
        <div />
      </AutomationComposerShell>
    );
    expect(screen.getByText("✦ Sales Ops")).toBeTruthy();
  });

  it("renders nothing extra when titleExtra is omitted", () => {
    render(
      <AutomationComposerShell
        title="Invoice watch"
        status="active"
        paths={[]}
        countLabel="0 steps"
      >
        <div />
      </AutomationComposerShell>
    );
    expect(screen.queryByText("✦ Sales Ops")).toBeNull();
  });

  it("renders the Board/Canvas view toggle defaulting to Board selected", () => {
    render(
      <AutomationComposerShell
        title="Invoice watch"
        status="active"
        paths={[]}
        countLabel="0 steps"
      >
        <div />
      </AutomationComposerShell>
    );
    const board = screen.getByRole("button", { name: "Board" });
    const canvas = screen.getByRole("button", { name: "Canvas" });
    expect(board.getAttribute("aria-pressed")).toBe("true");
    expect(canvas.getAttribute("aria-pressed")).toBe("false");
    expect(canvas).not.toBeDisabled();
  });

  it("calls onViewChange when Canvas/Board is clicked (live toggle)", async () => {
    const user = userEvent.setup();
    const onViewChange = vi.fn();
    render(
      <AutomationComposerShell
        title="Invoice watch"
        status="active"
        paths={[]}
        countLabel="0 steps"
        view="board"
        onViewChange={onViewChange}
      >
        <div />
      </AutomationComposerShell>
    );
    await user.click(screen.getByRole("button", { name: "Canvas" }));
    expect(onViewChange).toHaveBeenCalledWith("canvas");

    onViewChange.mockClear();
    await user.click(screen.getByRole("button", { name: "Board" }));
    expect(onViewChange).toHaveBeenCalledWith("board");
  });

  it("shows Canvas selected + the zoom cluster only when view='canvas' and a zoomPercent is supplied", async () => {
    const user = userEvent.setup();
    const onZoomIn = vi.fn();
    const onZoomOut = vi.fn();
    render(
      <AutomationComposerShell
        title="Invoice watch"
        status="active"
        paths={[]}
        countLabel="0 steps"
        view="canvas"
        onViewChange={vi.fn()}
        zoomPercent={88}
        onZoomIn={onZoomIn}
        onZoomOut={onZoomOut}
      >
        <div />
      </AutomationComposerShell>
    );
    expect(screen.getByRole("button", { name: "Canvas" }).getAttribute("aria-pressed")).toBe(
      "true"
    );
    expect(screen.getByText("88%")).toBeTruthy();
    await user.click(screen.getByRole("button", { name: "Zoom in" }));
    expect(onZoomIn).toHaveBeenCalledTimes(1);
    await user.click(screen.getByRole("button", { name: "Zoom out" }));
    expect(onZoomOut).toHaveBeenCalledTimes(1);
  });

  it("hides the zoom cluster in Board view", () => {
    render(
      <AutomationComposerShell
        title="Invoice watch"
        status="active"
        paths={[]}
        countLabel="0 steps"
        view="board"
        zoomPercent={100}
      >
        <div />
      </AutomationComposerShell>
    );
    expect(screen.queryByText("100%")).toBeNull();
  });

  it("Save stays disabled without dirty/onSave wired; Validate stays disabled without onValidate wired", () => {
    render(
      <AutomationComposerShell
        title="Invoice watch"
        status="active"
        paths={[]}
        countLabel="0 steps"
      >
        <div />
      </AutomationComposerShell>
    );
    // Neither `dirty` nor `onValidate` is passed here — both buttons are
    // gated on their own wiring (Save needs `dirty`; Validate needs
    // `onValidate` at all, per its own doc — no dirty gate).
    expect(screen.getByRole("button", { name: "Validate" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
  });

  it("Validate is live — enabled once onValidate is wired, calls it on click, and disables while validating or saving", async () => {
    const user = userEvent.setup();
    const onValidate = vi.fn();
    const { rerender } = render(
      <AutomationComposerShell
        title="Invoice watch"
        status="active"
        paths={[]}
        countLabel="0 steps"
        onValidate={onValidate}
      >
        <div />
      </AutomationComposerShell>
    );
    const validateButton = screen.getByRole("button", { name: "Validate" });
    expect(validateButton).not.toBeDisabled();
    await user.click(validateButton);
    expect(onValidate).toHaveBeenCalledTimes(1);

    rerender(
      <AutomationComposerShell
        title="Invoice watch"
        status="active"
        paths={[]}
        countLabel="0 steps"
        onValidate={onValidate}
        validating={true}
      >
        <div />
      </AutomationComposerShell>
    );
    expect(screen.getByRole("button", { name: "Validating…" })).toBeDisabled();

    rerender(
      <AutomationComposerShell
        title="Invoice watch"
        status="active"
        paths={[]}
        countLabel="0 steps"
        onValidate={onValidate}
        saving={true}
      >
        <div />
      </AutomationComposerShell>
    );
    expect(screen.getByRole("button", { name: "Validate" })).toBeDisabled();
  });

  it("calls onBack when the back affordance is clicked, and hides it when omitted", async () => {
    const user = userEvent.setup();
    const onBack = vi.fn();
    const { rerender } = render(
      <AutomationComposerShell
        title="Invoice watch"
        status="active"
        paths={[]}
        countLabel="0 steps"
        onBack={onBack}
      >
        <div />
      </AutomationComposerShell>
    );
    await user.click(screen.getByText("Automations"));
    expect(onBack).toHaveBeenCalledTimes(1);

    rerender(
      <AutomationComposerShell
        title="Invoice watch"
        status="active"
        paths={[]}
        countLabel="0 steps"
      >
        <div />
      </AutomationComposerShell>
    );
    expect(screen.queryByText("Automations")).toBeNull();
  });
});

describe("AutomationComposerShell — paths bar", () => {
  it("always renders the PATHS label and the count, even with zero paths", () => {
    render(
      <AutomationComposerShell
        title="Invoice watch"
        status="active"
        paths={[]}
        countLabel="2 steps · 1 trigger · 1 delivery"
      >
        <div />
      </AutomationComposerShell>
    );
    expect(screen.getByText("PATHS")).toBeTruthy();
    expect(screen.getByText("2 steps · 1 trigger · 1 delivery")).toBeTruthy();
  });

  it("renders one pill per path", () => {
    render(
      <AutomationComposerShell
        title="Invoice watch"
        status="active"
        paths={[
          { id: "p1", label: "overdue", color: "#d9b878" },
          { id: "p2", label: "all clear", color: "#5f8fa8" },
        ]}
        countLabel="0 steps"
      >
        <div />
      </AutomationComposerShell>
    );
    expect(screen.getByText("overdue")).toBeTruthy();
    expect(screen.getByText("all clear")).toBeTruthy();
  });
});

describe("AutomationComposerShell — content row", () => {
  it("renders children in the content row", () => {
    render(
      <AutomationComposerShell
        title="Invoice watch"
        status="active"
        paths={[]}
        countLabel="0 steps"
      >
        <div>placeholder content</div>
      </AutomationComposerShell>
    );
    expect(screen.getByText("placeholder content")).toBeTruthy();
  });
});
