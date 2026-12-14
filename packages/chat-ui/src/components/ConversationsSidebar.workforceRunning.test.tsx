/**
 * Sociable, component-level tests for the Workforce sidebar's Running
 * sub-list. The Deliveries section that used to share this
 * file was. Pure
 * presentational component (props in, JSX out) — drives the real component
 * tree (ConversationsSidebar -> WorkforceSection -> WorkforcePersonaCard ->
 * WorkforceRunningRow) directly, no external seams.
 *
 * ConversationsSidebar.workforce.test.tsx covers the Personas+Skills
 * half and the empty-state case for this half; this file covers the
 * positive path this change adds.
 */

import type { EmployeeSkill } from "@collhive/chat-core";
import type { EmployeePersona, EmployeePersonaAutomation } from "@collhive/types";
import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { makeGroupsProp } from "../testing/conversationGroups";
import WithWorkforceOpen from "../testing/WithWorkforceOpen";
import ConversationsSidebar from "./ConversationsSidebar";

const noop = () => {};
const noopAsync = async () => {};

function makePersona(overrides: Partial<EmployeePersona>): EmployeePersona {
  return {
    id: "persona-1",
    name: "Sales Ops",
    description: null,
    icon_url: null,
    skill_count: 0,
    automations: [],
    ...overrides,
  };
}

function makeAutomation(overrides: Partial<EmployeePersonaAutomation>): EmployeePersonaAutomation {
  return {
    id: "instance-1",
    display_name: "Daily Digest",
    next_run_at: null,
    enabled: true,
    status: "active",
    ...overrides,
  };
}

function renderSidebar(props: {
  personas?: EmployeePersona[];
  skills?: EmployeeSkill[];
  defaultExpandedPersonaId?: string | null;
  onOpenAutomation?: (persona: EmployeePersona, automation: EmployeePersonaAutomation) => void;
  conversationGroups?: ReturnType<typeof makeGroupsProp>;
  selectedId?: string | null;
  onSelect?: (id: string) => void;
  onOpenHistoryConversation?: (conversationId: string) => void;
  onOpenHistoryRunInstance?: (automationId: string) => void;
}) {
  return render(
    <WithWorkforceOpen>
      {(open) => (
        <ConversationsSidebar
          workforceOpen={open}
          conversationGroups={props.conversationGroups ?? makeGroupsProp()}
          selectedId={props.selectedId ?? null}
          onSelect={props.onSelect ?? noop}
          onNew={noop}
          onDelete={noop}
          onDeleteGroup={noopAsync}
          onTogglePin={noop}
          onRename={() => Promise.resolve()}
          collapsed={false}
          onToggleCollapse={noop}
          personas={props.personas ?? []}
          skills={props.skills ?? []}
          skillsLoading={false}
          showTools={false}
          defaultExpandedPersonaId={props.defaultExpandedPersonaId ?? null}
          onLoadSkill={noop}
          onTeachSkill={noop}
          onNewAutomation={noop}
          onOpenAutomation={props.onOpenAutomation ?? noop}
          client={null}
          historyRefreshToken={0}
          onOpenHistoryConversation={props.onOpenHistoryConversation ?? noop}
          onOpenHistoryRunInstance={props.onOpenHistoryRunInstance ?? noop}
        />
      )}
    </WithWorkforceOpen>
  );
}

describe("ConversationsSidebar — Workforce Running sub-list", () => {
  it("renders a Running row per attached-and-owned automation on the expanded persona, incl. a paused one", () => {
    // Fixed "now" so the run is the next calendar day in every viewer zone.
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(new Date("2026-08-24T12:00:00Z"));
    const running = makeAutomation({
      id: "inst-running",
      display_name: "Daily Digest",
      enabled: true,
      status: "active",
      next_run_at: "2026-08-25T12:00:00Z",
    });
    const paused = makeAutomation({
      id: "inst-paused",
      display_name: "Pipeline Sync",
      enabled: false,
      status: "disabled",
      next_run_at: null,
    });
    const persona = makePersona({
      id: "p1",
      automations: [running, paused],
    });

    renderSidebar({ personas: [persona], defaultExpandedPersonaId: "p1" });

    expect(screen.getByTestId("workforce-automations-toggle")).toBeInTheDocument();
    expect(screen.getByText("Daily Digest")).toBeInTheDocument();
    expect(screen.getByText("Pipeline Sync")).toBeInTheDocument();
    expect(screen.getByText(/^(Tue|Wed) \d{1,2}:\d{2}( [AP]M)?$/)).toBeInTheDocument();
    expect(screen.getByText("paused")).toBeInTheDocument();
    vi.useRealTimers();
  });

  it("does not render the Running row for a collapsed persona (only the open persona shows its sub-list)", () => {
    const salesOps = makePersona({
      id: "p1",
      name: "Sales Ops",
      automations: [makeAutomation({ display_name: "Daily Digest" })],
    });
    const finance = makePersona({
      id: "p2",
      name: "Finance",
      automations: [makeAutomation({ id: "inst-2", display_name: "Month-End Close" })],
    });

    renderSidebar({ personas: [salesOps, finance], defaultExpandedPersonaId: "p1" });

    expect(screen.getByText("Daily Digest")).toBeInTheDocument();
    expect(screen.queryByText("Month-End Close")).not.toBeInTheDocument();
  });

  it("calls onOpenAutomation with the persona and automation when a Running row is clicked", () => {
    const automation = makeAutomation({ display_name: "Daily Digest" });
    const persona = makePersona({ id: "p1", automations: [automation] });
    const onOpenAutomation = vi.fn();

    renderSidebar({ personas: [persona], defaultExpandedPersonaId: "p1", onOpenAutomation });

    fireEvent.click(screen.getByText("Daily Digest"));
    expect(onOpenAutomation).toHaveBeenCalledWith(persona, automation);
  });

  it('subtitle shows "N automations" (and pluralizes/zeroes correctly) — mutation-provable: the count comes from persona.automations, not skill_count', () => {
    const zero = makePersona({ id: "p0", name: "Studio", automations: [] });
    const one = makePersona({
      id: "p1",
      name: "Finance",
      automations: [makeAutomation({ id: "a1" })],
    });
    const two = makePersona({
      id: "p2",
      name: "Sales Ops",
      automations: [makeAutomation({ id: "a2" }), makeAutomation({ id: "a3", display_name: "X" })],
    });

    renderSidebar({ personas: [zero, one, two], defaultExpandedPersonaId: null });

    expect(screen.getByText("0 skills · no automations")).toBeInTheDocument();
    expect(screen.getByText("0 skills · 1 automation")).toBeInTheDocument();
    expect(screen.getByText("0 skills · 2 automations")).toBeInTheDocument();
  });
});
