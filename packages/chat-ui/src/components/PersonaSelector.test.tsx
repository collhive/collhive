/**
 * Tests for PersonaSelector — "Start a conversation — choose who to talk
 * to" (connections only, no "Automatic" card, an empty state for zero
 * personas). Pure presentational component (props in, JSX out); drives the
 * real component tree, no mocks.
 */
import type { EmployeePersona } from "@collhive/types";
import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import PersonaSelector, { NO_PERSONAS_MESSAGE } from "./PersonaSelector";

function makePersona(overrides: Partial<EmployeePersona>): EmployeePersona {
  return {
    id: "p1",
    name: "Sales Ops",
    description: null,
    icon_url: null,
    skill_count: 6,
    ...overrides,
  };
}

describe("PersonaSelector", () => {
  it("lists only the caller's personas — there is no 'Automatic' card", () => {
    render(
      <PersonaSelector
        personas={[
          makePersona({ id: "p1", name: "Sales Ops" }),
          makePersona({ id: "p2", name: "Finance" }),
        ]}
        selectedIds={[]}
        onToggle={vi.fn()}
        appDisplayName="CollHive"
      />
    );

    const cards = screen.getAllByRole("button");
    expect(cards).toHaveLength(2);
    expect(cards.map((c) => c.textContent)).toEqual([
      expect.stringContaining("Sales Ops"),
      expect.stringContaining("Finance"),
    ]);
    expect(screen.queryByText("Automatic")).not.toBeInTheDocument();
    expect(screen.queryByText(/picks per message/)).not.toBeInTheDocument();
    expect(screen.queryByText(/optional/)).not.toBeInTheDocument();
  });

  it("renders the explainer for choosing one or several personas", () => {
    render(
      <PersonaSelector
        personas={[makePersona({})]}
        selectedIds={[]}
        onToggle={vi.fn()}
        appDisplayName="CollHive"
      />
    );

    expect(screen.getByText("Choose who to talk to.")).toBeInTheDocument();
    expect(
      screen.getByText(
        "Pick one or several — CollHive routes each message to the right skill among the personas you pick."
      )
    ).toBeInTheDocument();
  });

  it("clicking a persona card calls onToggle with its id", () => {
    const onToggle = vi.fn();
    render(
      <PersonaSelector
        personas={[makePersona({ id: "p1", name: "Sales Ops" })]}
        selectedIds={[]}
        onToggle={onToggle}
        appDisplayName="CollHive"
      />
    );

    fireEvent.click(screen.getByRole("button", { name: /Sales Ops/ }));
    expect(onToggle).toHaveBeenCalledWith("p1");
  });

  it("still allows several personas to be selected at once", () => {
    render(
      <PersonaSelector
        personas={[
          makePersona({ id: "p1", name: "Sales Ops" }),
          makePersona({ id: "p2", name: "Finance" }),
        ]}
        selectedIds={["p1", "p2"]}
        onToggle={vi.fn()}
        appDisplayName="CollHive"
      />
    );

    expect(screen.getByRole("button", { name: /Sales Ops/ })).toHaveAttribute(
      "aria-pressed",
      "true"
    );
    expect(screen.getByRole("button", { name: /Finance/ })).toHaveAttribute("aria-pressed", "true");
  });

  it("marks a selected persona card with aria-pressed=true", () => {
    render(
      <PersonaSelector
        personas={[makePersona({ id: "p1", name: "Sales Ops" })]}
        selectedIds={["p1"]}
        onToggle={vi.fn()}
        appDisplayName="CollHive"
      />
    );

    expect(screen.getByRole("button", { name: /Sales Ops/ })).toHaveAttribute(
      "aria-pressed",
      "true"
    );
  });

  it("shows the skill count for each persona, and every card is enabled", () => {
    render(
      <PersonaSelector
        personas={[
          makePersona({ skill_count: 6 }),
          makePersona({ id: "p2", name: "Finance", skill_count: 1 }),
        ]}
        selectedIds={[]}
        onToggle={vi.fn()}
        appDisplayName="CollHive"
      />
    );

    expect(screen.getByText("6 skills")).toBeInTheDocument();
    expect(screen.getByText("1 skill")).toBeInTheDocument();
    for (const card of screen.getAllByRole("button")) expect(card).toBeEnabled();
  });

  it("renders the tenant welcome message when provided", () => {
    render(
      <PersonaSelector
        personas={[]}
        selectedIds={[]}
        onToggle={vi.fn()}
        appDisplayName="CollHive"
        welcomeMessage="Welcome to Acme Assistant!"
      />
    );

    expect(screen.getByText("Welcome to Acme Assistant!")).toBeInTheDocument();
  });

  it("shows the not-connected empty state, and no cards, when the caller has zero personas", () => {
    render(
      <PersonaSelector
        personas={[]}
        selectedIds={[]}
        onToggle={vi.fn()}
        appDisplayName="CollHive"
      />
    );

    expect(screen.getByText(NO_PERSONAS_MESSAGE)).toBeInTheDocument();
    expect(NO_PERSONAS_MESSAGE).toBe(
      "You're not connected to any persona yet. Ask your administrator to connect you."
    );
    expect(screen.queryAllByRole("button")).toHaveLength(0);
    expect(screen.queryByText("Automatic")).not.toBeInTheDocument();
  });
});
