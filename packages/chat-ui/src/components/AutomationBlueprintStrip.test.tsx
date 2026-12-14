import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import AutomationBlueprintStrip from "./AutomationBlueprintStrip";

function makeBlueprint(overrides: Record<string, unknown> = {}) {
  return {
    id: "bp-1",
    display_name: "Daily Digest",
    created_at: "2026-09-04T00:00:00Z",
    updated_at: "2026-09-04T00:00:00Z",
    published: true,
    enabled_for_me: false,
    instance_id: null,
    enableable: true,
    enableable_reason: null,
    steps: [],
    edges: [],
    paths: [],
    persona_ids: [],
    ...overrides,
  };
}

describe("AutomationBlueprintStrip", () => {
  it("renders a pill per blueprint and calls onSelect when an enableable pill is clicked", () => {
    const onSelect = vi.fn();
    const bp = makeBlueprint();
    render(<AutomationBlueprintStrip blueprints={[bp]} onSelect={onSelect} onBuildOwn={vi.fn()} />);

    const pill = screen.getByTestId("blueprint-pill-bp-1");
    expect(pill).not.toBeDisabled();
    fireEvent.click(pill);
    expect(onSelect).toHaveBeenCalledWith(bp);
  });

  it("marks a non-enableable pill aria-disabled, exposes its reason via aria-describedby (readable by keyboard/AT, not a title tooltip), and never calls onSelect on click", () => {
    const onSelect = vi.fn();
    const bp = makeBlueprint({
      enableable: false,
      enableable_reason: "no longer offered by your admin",
    });
    render(<AutomationBlueprintStrip blueprints={[bp]} onSelect={onSelect} onBuildOwn={vi.fn()} />);

    const pill = screen.getByTestId("blueprint-pill-bp-1");
    // NOT a native `disabled` button — that would remove it (and its
    // description) from the tab order entirely.
    expect(pill).not.toBeDisabled();
    expect(pill).toHaveAttribute("aria-disabled", "true");
    const describedById = pill.getAttribute("aria-describedby");
    expect(describedById).toBeTruthy();
    const reasonEl = document.getElementById(describedById as string);
    expect(reasonEl?.textContent).toBe("no longer offered by your admin");
    expect(pill).not.toHaveAttribute("title");

    fireEvent.click(pill);
    expect(onSelect).not.toHaveBeenCalled();
  });

  it("an enabled template with an unapproved write tool says so on its pill", () => {
    const onSelect = vi.fn();
    render(
      <AutomationBlueprintStrip
        blueprints={[
          makeBlueprint({ enabled_for_me: true, needs_tool_approval: true }),
          makeBlueprint({ id: "bp-2", enabled_for_me: true, needs_tool_approval: false }),
          makeBlueprint({ id: "bp-3", needs_tool_approval: true }),
        ]}
        onSelect={onSelect}
        onBuildOwn={vi.fn()}
      />
    );
    expect(screen.getByTestId("blueprint-pill-needs-approval-bp-1").textContent).toContain(
      "Needs tool approval"
    );
    expect(screen.queryByTestId("blueprint-pill-needs-approval-bp-2")).toBeNull();
    // Not enabled: nothing of the caller's own to approve.
    expect(screen.queryByTestId("blueprint-pill-needs-approval-bp-3")).toBeNull();
  });

  it("calls onBuildOwn when 'build your own' is clicked", () => {
    const onBuildOwn = vi.fn();
    render(<AutomationBlueprintStrip blueprints={[]} onSelect={vi.fn()} onBuildOwn={onBuildOwn} />);

    fireEvent.click(screen.getByTestId("automation-build-own"));
    expect(onBuildOwn).toHaveBeenCalledOnce();
  });

  it("an ENABLED-FOR-ME pill that is NOT enableable stays clickable and calls onSelect (the only route back to a still-running-but-unpublished/ungranted instance)", () => {
    const onSelect = vi.fn();
    const bp = makeBlueprint({
      enabled_for_me: true,
      instance_id: "inst-1",
      enableable: false,
      enableable_reason: "no longer offered by your admin",
    });
    render(<AutomationBlueprintStrip blueprints={[bp]} onSelect={onSelect} onBuildOwn={vi.fn()} />);

    const pill = screen.getByTestId("blueprint-pill-bp-1");
    expect(pill).not.toHaveAttribute("aria-disabled", "true");
    fireEvent.click(pill);
    expect(onSelect).toHaveBeenCalledWith(bp);
  });

  it("an ENABLED-FOR-ME pill still surfaces its reason via aria-describedby even though it is clickable", () => {
    const bp = makeBlueprint({
      enabled_for_me: true,
      instance_id: "inst-1",
      enableable: false,
      enableable_reason: "no longer offered by your admin",
    });
    render(<AutomationBlueprintStrip blueprints={[bp]} onSelect={vi.fn()} onBuildOwn={vi.fn()} />);

    const pill = screen.getByTestId("blueprint-pill-bp-1");
    const describedById = pill.getAttribute("aria-describedby");
    expect(describedById).toBeTruthy();
    expect(document.getElementById(describedById as string)?.textContent).toBe(
      "no longer offered by your admin"
    );
  });

  it("marks an already-enabled blueprint's pill", () => {
    const bp = makeBlueprint({ enabled_for_me: true, instance_id: "inst-1" });
    render(<AutomationBlueprintStrip blueprints={[bp]} onSelect={vi.fn()} onBuildOwn={vi.fn()} />);

    expect(screen.getByTestId("blueprint-pill-bp-1").textContent).toContain("(enabled)");
  });
});
