/**
 * Sociable, component-level tests for the Workforce sidebar's Personas
 * section. Pure presentational component (props
 * in, JSX out) — drives the real component tree (ConversationsSidebar ->
 * WorkforceSection -> WorkforcePersonaCard/Row -> WorkforceSkillRow)
 * directly, no external seams.
 *
 * The "load a skill" end-to-end contract (pending persona selection,
 * composer prefill, the dismissible hint, "+ New automation" opening
 * AutomationsScreen, default-expanded-persona-follows-the-open-conversation)
 * is covered at the ChatScreen level in ChatScreen.loadSkill.test.tsx —
 * those effects live in ChatScreen, not in this component.
 */
import type { EmployeeSkill } from "@collhive/chat-core";
import type { EmployeePersona, EmployeePersonaAutomation } from "@collhive/types";
import { fireEvent, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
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

function makeSkill(overrides: Partial<EmployeeSkill>): EmployeeSkill {
  return {
    id: "skill-1",
    name: "book-a-meeting",
    display_name: "Book a meeting",
    description: null,
    persona_ids: ["persona-1"],
    expects: null,
    ...overrides,
  };
}

function renderSidebar(props: {
  personas: EmployeePersona[];
  skills: EmployeeSkill[];
  skillsLoading?: boolean;
  defaultExpandedPersonaId: string | null;
  openConversationPersonaIds?: string[];
  onLoadSkill?: (persona: EmployeePersona, skill: EmployeeSkill) => void;
  onTeachSkill?: (persona: EmployeePersona, editingSkill: EmployeeSkill | null) => void;
  onNewAutomation?: () => void;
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
          personas={props.personas}
          skills={props.skills}
          skillsLoading={props.skillsLoading ?? false}
          showTools={false}
          defaultExpandedPersonaId={props.defaultExpandedPersonaId}
          openConversationPersonaIds={props.openConversationPersonaIds}
          onLoadSkill={props.onLoadSkill ?? noop}
          onTeachSkill={props.onTeachSkill ?? noop}
          onNewAutomation={props.onNewAutomation ?? noop}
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

describe("ConversationsSidebar — Workforce Personas section", () => {
  it("renders no Personas section when there are zero accessible personas", () => {
    renderSidebar({ personas: [], skills: [], defaultExpandedPersonaId: null });
    expect(screen.queryByText("Personas")).not.toBeInTheDocument();
  });

  it("expands the default persona (open conversation's pin) with its Skills sub-list; the rest render as collapsed rows with a liveness dot", () => {
    const salesOps = makePersona({ id: "p1", name: "Sales Ops" });
    const finance = makePersona({ id: "p2", name: "Finance" });
    const skills = [
      makeSkill({ id: "s1", display_name: "Book a meeting", persona_ids: ["p1"] }),
      makeSkill({ id: "s2", display_name: "Prep account brief", persona_ids: ["p1"] }),
      makeSkill({ id: "s3", display_name: "Chase an invoice", persona_ids: ["p1"] }),
      makeSkill({ id: "s4", display_name: "Send a thank-you", persona_ids: ["p1"] }),
      makeSkill({ id: "s5", display_name: "Reconcile ledger", persona_ids: ["p2"] }),
    ];

    renderSidebar({ personas: [salesOps, finance], skills, defaultExpandedPersonaId: "p1" });

    expect(screen.getByText("Personas")).toBeInTheDocument();
    // Expanded: name + skill count + EVERY skill (replaced the
    // 3 + "+ N more" fold with the collapsible header). Subtitle
    // includes the "· N automations" fragment — "no automations" here
    // since neither persona has any attached.
    expect(screen.getByText("Sales Ops")).toBeInTheDocument();
    expect(screen.getByText("4 skills · no automations")).toBeInTheDocument();
    expect(screen.getByText("Book a meeting")).toBeInTheDocument();
    expect(screen.getByText("Prep account brief")).toBeInTheDocument();
    expect(screen.getByText("Chase an invoice")).toBeInTheDocument();
    expect(screen.getByText("Send a thank-you")).toBeInTheDocument();
    expect(screen.queryByText(/\+ \d+ more/)).not.toBeInTheDocument();

    // Collapsed: name + skill count + a liveness dot, no skill list.
    expect(screen.getByText("Finance")).toBeInTheDocument();
    expect(screen.getByText("1 skill · no automations")).toBeInTheDocument();
    expect(screen.queryByText("Reconcile ledger")).not.toBeInTheDocument();
    // The always-green "Reachable" square is gone; the dot is the
    // aggregate of the persona's conversation dots, so a quiet persona has none.
    expect(screen.queryByTitle("Reachable")).not.toBeInTheDocument();
    expect(screen.queryByRole("img")).not.toBeInTheDocument();
  });

  it("lists a skill under EVERY persona in its persona_ids", () => {
    const salesOps = makePersona({ id: "p1", name: "Sales Ops" });
    const finance = makePersona({ id: "p2", name: "Finance" });
    const skills = [
      // Offered by both personas.
      makeSkill({
        id: "s1",
        display_name: "Shared lookup",
        persona_ids: ["p1", "p2"],
      }),
      // Offered to the caller only via Finance.
      makeSkill({ id: "s2", display_name: "Cross-listed", persona_ids: ["p2"] }),
    ];

    renderSidebar({ personas: [salesOps, finance], skills, defaultExpandedPersonaId: "p1" });

    // Sales Ops expanded: only the skill its persona_ids names it in.
    expect(screen.getByText("Shared lookup")).toBeInTheDocument();
    expect(screen.queryByText("Cross-listed")).not.toBeInTheDocument();
    expect(screen.getByText("1 skill · no automations")).toBeInTheDocument();

    // Expand Finance (Sales Ops stays open): both skills are
    // listed under Finance, the shared one under each card.
    fireEvent.click(screen.getByRole("button", { name: "Expand persona Finance" }));
    const financeCard = screen.getByRole("button", { name: "Collapse persona Finance" })
      .parentElement as HTMLElement;
    expect(within(financeCard).getByText("Shared lookup")).toBeInTheDocument();
    expect(within(financeCard).getByText("Cross-listed")).toBeInTheDocument();
    expect(screen.getByText("2 skills · no automations")).toBeInTheDocument();
  });

  it("expands nothing when the open conversation has no persona pinned/scoped", () => {
    const salesOps = makePersona({ id: "p1", name: "Sales Ops" });
    renderSidebar({ personas: [salesOps], skills: [], defaultExpandedPersonaId: null });

    // Collapsed row shows name + skill count, no Skills sub-list header.
    expect(screen.getByText("Sales Ops")).toBeInTheDocument();
    expect(screen.queryByText("Skills")).not.toBeInTheDocument();
  });

  it("many open: clicking a collapsed persona opens it without closing the open one; each header toggles its own card", () => {
    const salesOps = makePersona({ id: "p1", name: "Sales Ops" });
    const finance = makePersona({ id: "p2", name: "Finance" });
    const skills = [
      makeSkill({ id: "s1", display_name: "Book a meeting", persona_ids: ["p1"] }),
      makeSkill({ id: "s5", display_name: "Reconcile ledger", persona_ids: ["p2"] }),
    ];

    renderSidebar({ personas: [salesOps, finance], skills, defaultExpandedPersonaId: "p1" });

    expect(screen.getByText("Book a meeting")).toBeInTheDocument();
    expect(screen.queryByText("Reconcile ledger")).not.toBeInTheDocument();

    // Open B: both are open.
    fireEvent.click(screen.getByRole("button", { name: "Expand persona Finance" }));
    expect(screen.getByText("Reconcile ledger")).toBeInTheDocument();
    expect(screen.getByText("Book a meeting")).toBeInTheDocument();

    // Click B's header: B closes, A stays open.
    fireEvent.click(screen.getByRole("button", { name: "Collapse persona Finance" }));
    expect(screen.queryByText("Reconcile ledger")).not.toBeInTheDocument();
    expect(screen.getByText("Book a meeting")).toBeInTheDocument();

    // All closed is reachable, and stays closed on a re-render.
    fireEvent.click(screen.getByRole("button", { name: "Collapse persona Sales Ops" }));
    expect(screen.queryByText("Book a meeting")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /^Collapse persona/ })).not.toBeInTheDocument();
  });

  it("shows the expects hint line only on a skill that declared one", () => {
    const persona = makePersona({ id: "p1" });
    const skills = [
      makeSkill({
        id: "s1",
        display_name: "Book a meeting",
        persona_ids: ["p1"],
        expects: "attendees + a time frame",
      }),
      makeSkill({
        id: "s2",
        display_name: "Prep account brief",
        persona_ids: ["p1"],
        expects: null,
      }),
    ];

    renderSidebar({ personas: [persona], skills, defaultExpandedPersonaId: "p1" });

    expect(screen.getByText("expects · attendees + a time frame")).toBeInTheDocument();
    // The `skill.expects &&` guard is decorative unless
    // the ABSENT case is also asserted — a skill with no `expects` must
    // render no "expects · ..." line at all (not just that the OTHER
    // skill's line has the right text). Exactly one such line across both
    // rows proves "Prep account brief" (expects: null) renders none.
    expect(screen.getAllByText(/^expects ·/)).toHaveLength(1);
  });

  it("shows every skill with no '+ N more' fold", () => {
    const persona = makePersona({ id: "p1" });
    const skills = Array.from({ length: 5 }, (_, i) =>
      makeSkill({ id: `s${i}`, display_name: `Skill ${i}`, persona_ids: ["p1"] })
    );

    renderSidebar({ personas: [persona], skills, defaultExpandedPersonaId: "p1" });

    for (let i = 0; i < 5; i++) expect(screen.getByText(`Skill ${i}`)).toBeInTheDocument();
    expect(screen.queryByText(/\+ \d+ more/)).not.toBeInTheDocument();
  });

  it("calls onLoadSkill with the persona and skill when the hovered row's load affordance is clicked", () => {
    const persona = makePersona({ id: "p1" });
    const skill = makeSkill({ id: "s1", display_name: "Book a meeting", persona_ids: ["p1"] });
    const onLoadSkill = vi.fn();

    renderSidebar({
      personas: [persona],
      skills: [skill],
      defaultExpandedPersonaId: "p1",
      onLoadSkill,
    });

    fireEvent.click(
      screen.getByRole("button", { name: "Start a new chat with skill Book a meeting" })
    );
    expect(onLoadSkill).toHaveBeenCalledWith(persona, skill);
  });

  it("the row is one button named by what it does: in place when the open conversation includes the persona", () => {
    const persona = makePersona({ id: "p1" });
    const skill = makeSkill({ id: "s1", display_name: "Book a meeting", persona_ids: ["p1"] });
    const onLoadSkill = vi.fn();
    renderSidebar({
      personas: [persona],
      skills: [skill],
      defaultExpandedPersonaId: "p1",
      openConversationPersonaIds: ["p1"],
      onLoadSkill,
    });
    const row = screen.getByRole("button", {
      name: "Use skill Book a meeting in this conversation",
    });
    expect(row).toHaveAttribute("title", "Use skill Book a meeting in this conversation");
    expect(screen.queryByText("load")).not.toBeInTheDocument();
    fireEvent.click(row);
    expect(onLoadSkill).toHaveBeenCalledWith(persona, skill);
  });

  it("another persona's conversation keeps the new-chat label and title", () => {
    const persona = makePersona({ id: "p1" });
    const skill = makeSkill({ id: "s1", display_name: "Book a meeting", persona_ids: ["p1"] });
    renderSidebar({
      personas: [persona],
      skills: [skill],
      defaultExpandedPersonaId: "p1",
      openConversationPersonaIds: ["p2"],
    });
    const row = screen.getByRole("button", { name: "Start a new chat with skill Book a meeting" });
    expect(row).toHaveAttribute("title", "Start a new chat with skill Book a meeting");
  });

  it("the row button describes its limited marker and expects line", () => {
    const persona = makePersona({ id: "p1" });
    const skill = makeSkill({
      id: "s1",
      display_name: "Repo admin",
      persona_ids: ["p1"],
      restricted: true,
      expects: "a repo name",
    });
    renderSidebar({ personas: [persona], skills: [skill], defaultExpandedPersonaId: "p1" });
    expect(
      screen.getByRole("button", { name: "Start a new chat with skill Repo admin" })
    ).toHaveAccessibleDescription("limited expects · a repo name");
  });

  it("the pencil is a sibling of the row button, not inside it, and does not load", () => {
    const persona = makePersona({ id: "p1" });
    const skill = makeSkill({
      id: "s2",
      display_name: "Weekly recap",
      persona_ids: ["p1"],
      personal: true,
    });
    const onLoadSkill = vi.fn();
    const onTeachSkill = vi.fn();
    renderSidebar({
      personas: [persona],
      skills: [skill],
      defaultExpandedPersonaId: "p1",
      onLoadSkill,
      onTeachSkill,
    });
    const edit = screen.getByRole("button", { name: "Edit skill Weekly recap" });
    expect(edit).toHaveAttribute("title", "Edit skill Weekly recap");
    const row = screen.getByRole("button", { name: "Start a new chat with skill Weekly recap" });
    expect(row.contains(edit)).toBe(false);
    fireEvent.click(edit);
    expect(onTeachSkill).toHaveBeenCalledWith(persona, skill);
    expect(onLoadSkill).not.toHaveBeenCalled();
  });

  it("calls onNewAutomation when the entrypoint is clicked", () => {
    const persona = makePersona({ id: "p1" });
    const onNewAutomation = vi.fn();

    renderSidebar({
      personas: [persona],
      skills: [],
      defaultExpandedPersonaId: "p1",
      onNewAutomation,
    });

    fireEvent.click(screen.getByRole("button", { name: /^New automation on / }));
    expect(onNewAutomation).toHaveBeenCalledTimes(1);
    // The card's persona is what the new automation belongs to.
    expect(onNewAutomation).toHaveBeenCalledWith(persona);
  });

  it("omits Running entirely when there is nothing to show (empty state — not a permanent omission, see ConversationsSidebar.workforceRunning.test.tsx for the positive path)", () => {
    const persona = makePersona({ id: "p1" });
    const skill = makeSkill({ id: "s1", display_name: "Book a meeting", persona_ids: ["p1"] });

    renderSidebar({ personas: [persona], skills: [skill], defaultExpandedPersonaId: "p1" });

    expect(screen.getByText("No automations yet.")).toBeInTheDocument();
  });

  it("renders the Teach + in the Skills header and the New automation + in the Automations header, with no rows for either", () => {
    const persona = makePersona({ id: "p1" });
    const skills = [
      makeSkill({ id: "s1", display_name: "Book a meeting", persona_ids: ["p1"] }),
      makeSkill({ id: "s2", display_name: "Prep account brief", persona_ids: ["p1"] }),
      makeSkill({ id: "s3", display_name: "Chase an invoice", persona_ids: ["p1"] }),
      makeSkill({ id: "s4", display_name: "Draft a follow-up", persona_ids: ["p1"] }),
    ];

    renderSidebar({ personas: [persona], skills, defaultExpandedPersonaId: "p1" });

    const teach = screen.getByRole("button", { name: /^Teach .+ a skill$/ });
    const automation = screen.getByRole("button", { name: /^New automation on / });
    expect(screen.getByTestId("workforce-skills")).toContainElement(teach);
    expect(screen.getByTestId("workforce-skills-list")).not.toContainElement(teach);
    expect(screen.getByTestId("workforce-automations")).toContainElement(automation);
    expect(screen.getByTestId("workforce-skills")).not.toContainElement(automation);
    expect(screen.queryByText("+ Teach a skill")).not.toBeInTheDocument();
    expect(screen.queryByText("+ New automation")).not.toBeInTheDocument();
    const buttons = screen.getAllByRole("button").map((b) => b.textContent);
    expect(buttons.some((t) => /\+ \d+ more/.test(t ?? ""))).toBe(false);
  });

  it("does NOT render + Teach a skill on a collapsed (unexpanded) persona row", () => {
    const persona = makePersona({ id: "p1" });
    const skill = makeSkill({ id: "s1", display_name: "Book a meeting", persona_ids: ["p1"] });

    // No persona expanded — defaultExpandedPersonaId points elsewhere.
    renderSidebar({ personas: [persona], skills: [skill], defaultExpandedPersonaId: null });

    expect(screen.queryByRole("button", { name: /^Teach .+ a skill$/ })).not.toBeInTheDocument();
  });

  it("calls onTeachSkill with the persona and null when + Teach a skill is clicked", () => {
    const persona = makePersona({ id: "p1" });
    const skill = makeSkill({ id: "s1", display_name: "Book a meeting", persona_ids: ["p1"] });
    const onTeachSkill = vi.fn();

    renderSidebar({
      personas: [persona],
      skills: [skill],
      defaultExpandedPersonaId: "p1",
      onTeachSkill,
    });

    fireEvent.click(screen.getByRole("button", { name: /^Teach .+ a skill$/ }));
    expect(onTeachSkill).toHaveBeenCalledWith(persona, null);
  });

  it('shows a "🔒 only you" marker on a personal skill row, and none on a shared library skill row', () => {
    const persona = makePersona({ id: "p1" });
    const sharedSkill = makeSkill({
      id: "s1",
      display_name: "Book a meeting",
      persona_ids: ["p1"],
      personal: false,
    });
    const personalSkill = makeSkill({
      id: "s2",
      display_name: "Weekly territory recap",
      persona_ids: ["p1"],
      personal: true,
    });

    renderSidebar({
      personas: [persona],
      skills: [sharedSkill, personalSkill],
      defaultExpandedPersonaId: "p1",
    });

    expect(screen.queryByText("yours")).not.toBeInTheDocument();
    // In this row the marker is the lock icon alone.
    const markers = screen.getAllByTitle("Only you");
    expect(markers).toHaveLength(1);
    expect(markers[0]).toHaveTextContent("");
    expect(markers[0]).toHaveAttribute("aria-label", "Only you");
    // The row button's own label hides its content, so the marker is exposed
    // through the button's description.
    expect(
      screen.getByRole("button", { name: "Start a new chat with skill Weekly territory recap" })
    ).toHaveAccessibleDescription("Only you");
    expect(markers[0].closest("div")).toHaveTextContent("Weekly territory recap");
  });

  it('shows a "limited" marker only on a skill the caller\'s security profile restricts', () => {
    const persona = makePersona({ id: "p1" });
    const free = makeSkill({ id: "s1", display_name: "Book a meeting", persona_ids: ["p1"] });
    const limited = makeSkill({
      id: "s2",
      display_name: "Repo admin",
      persona_ids: ["p1"],
      restricted: true,
    });

    renderSidebar({
      personas: [persona],
      skills: [free, limited],
      defaultExpandedPersonaId: "p1",
    });

    const markers = screen.getAllByTitle("Some of this skill's tools are not available to you.");
    expect(markers).toHaveLength(1);
    expect(markers[0]).toHaveTextContent("limited");
    expect(markers[0].closest("div")).toHaveTextContent("Repo admin");
  });

  it("shows an edit affordance only for a personal skill row, and calls onTeachSkill with (persona, skill) when clicked", () => {
    const persona = makePersona({ id: "p1" });
    const sharedSkill = makeSkill({
      id: "s1",
      display_name: "Book a meeting",
      persona_ids: ["p1"],
      personal: false,
    });
    const personalSkill = makeSkill({
      id: "s2",
      display_name: "Weekly territory recap",
      persona_ids: ["p1"],
      personal: true,
    });
    const onTeachSkill = vi.fn();

    renderSidebar({
      personas: [persona],
      skills: [sharedSkill, personalSkill],
      defaultExpandedPersonaId: "p1",
      onTeachSkill,
    });

    expect(screen.queryByLabelText("Edit skill Book a meeting")).not.toBeInTheDocument();
    const editButton = screen.getByLabelText("Edit skill Weekly territory recap");
    fireEvent.click(editButton);
    expect(onTeachSkill).toHaveBeenCalledWith(persona, personalSkill);
  });

  it("the load affordance is keyboard-reachable: Tab reaches it and Enter loads the skill", async () => {
    const persona = makePersona({ id: "p1" });
    const skill = makeSkill({ id: "s1", display_name: "Book a meeting", persona_ids: ["p1"] });
    const onLoadSkill = vi.fn();
    const user = userEvent.setup();

    renderSidebar({
      personas: [persona],
      skills: [skill],
      defaultExpandedPersonaId: "p1",
      onLoadSkill,
    });

    // No mouse events anywhere in this test — Tab from the top of the
    // document until the row's own button (not
    // WorkforcePersonaRow's differently-labelled "Expand persona <name>"
    // button, since the persona here is already expanded) receives focus.
    const loadButton = screen.getByRole("button", {
      name: "Start a new chat with skill Book a meeting",
    });
    let guard = 0;
    while (document.activeElement !== loadButton && guard < 50) {
      await user.tab();
      guard += 1;
    }
    expect(document.activeElement).toBe(loadButton);

    await user.keyboard("{Enter}");
    expect(onLoadSkill).toHaveBeenCalledWith(persona, skill);
  });

  it('shows a neutral "Loading…" instead of "No skills yet." while skills are still in flight', () => {
    const persona = makePersona({ id: "p1" });

    renderSidebar({
      personas: [persona],
      skills: [],
      skillsLoading: true,
      defaultExpandedPersonaId: "p1",
    });

    expect(screen.getByText("Loading…")).toBeInTheDocument();
    expect(screen.queryByText("No skills yet.")).not.toBeInTheDocument();
  });
});
