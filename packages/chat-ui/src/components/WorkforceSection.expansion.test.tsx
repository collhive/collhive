/**
 * Which Workforce card is open: the group holding the
 * open conversation wins over the persona the conversation's detail names
 * (`defaultExpandedPersonaId`), which only applies when the conversation is
 * in no loaded group. The detail arrives after the selection and re-renders
 * with a different default; that must never collapse the group.
 */
import type { EmployeePersona } from "@collhive/types";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it } from "vitest";
import { makeConversation, makeGroup, makeGroupsProp } from "../testing/conversationGroups";
import WithWorkforceOpen from "../testing/WithWorkforceOpen";
import ConversationsSidebar from "./ConversationsSidebar";

const noop = () => {};
const persona = (id: string, name: string): EmployeePersona => ({
  id,
  name,
  description: null,
  icon_url: null,
  skill_count: 0,
  automations: [],
});
const SALES = persona("p-sales", "Sales Ops");
const FIN = persona("p-fin", "Finance");

const combined = makeGroup({
  key: "c:p-fin,p-sales",
  kind: "combined",
  name: "Sales Ops & Finance",
  persona_ids: [SALES.id, FIN.id],
  conversations: [makeConversation({ id: "both-1", title: "Both chat" })],
});
const other = makeGroup({
  conversations: [makeConversation({ id: "legacy-1", title: "Legacy chat" })],
});
const finGroup = makeGroup({
  key: "p:p-fin",
  kind: "persona",
  name: "Finance",
  persona_ids: [FIN.id],
  conversations: [
    makeConversation({ id: "fin-1", title: "Fin chat" }),
    makeConversation({
      id: "log-1",
      title: "Digest run log",
      automation_id: "a1",
      is_monitoring: true,
    }),
  ],
});

function tree(props: {
  selectedId: string | null;
  defaultExpandedPersonaId: string | null;
  groups: ReturnType<typeof makeGroup>[];
}) {
  return (
    <WithWorkforceOpen>
      {(open) => (
        <ConversationsSidebar
          workforceOpen={open}
          conversationGroups={makeGroupsProp({ groups: props.groups })}
          selectedId={props.selectedId}
          onSelect={noop}
          onNew={noop}
          onDelete={noop}
          onDeleteGroup={async () => {}}
          onTogglePin={noop}
          onRename={() => Promise.resolve()}
          collapsed={false}
          onToggleCollapse={noop}
          personas={[SALES, FIN]}
          skills={[]}
          skillsLoading={false}
          showTools={false}
          defaultExpandedPersonaId={props.defaultExpandedPersonaId}
          onLoadSkill={noop}
          onTeachSkill={noop}
          onNewAutomation={noop}
          onOpenAutomation={noop}
          client={null}
          historyRefreshToken={0}
          onOpenHistoryConversation={noop}
          onOpenHistoryRunInstance={noop}
        />
      )}
    </WithWorkforceOpen>
  );
}

describe("WorkforceSection — the open conversation's group stays open", () => {
  it("a combined-group conversation keeps its group open when its detail names another persona", () => {
    const groups = [finGroup, combined];
    const { rerender } = render(
      tree({ selectedId: "fin-1", defaultExpandedPersonaId: FIN.id, groups })
    );
    expect(screen.getByText("Fin chat")).toBeInTheDocument();

    // Select the combined row: selection first (detail not loaded yet) ...
    rerender(tree({ selectedId: "both-1", defaultExpandedPersonaId: FIN.id, groups }));
    expect(screen.getByText("Both chat")).toBeInTheDocument();
    // ... then the detail's first persona arrives and differs.
    rerender(tree({ selectedId: "both-1", defaultExpandedPersonaId: SALES.id, groups }));
    expect(screen.getByText("Both chat")).toBeInTheDocument();
    // Following the selection only adds; Finance's card stays open.
    expect(screen.getByText("Fin chat")).toBeInTheDocument();
  });

  it("an Other conversation whose persona is unreachable keeps 'Other' open", () => {
    const groups = [finGroup, other];
    const { rerender } = render(
      tree({ selectedId: "legacy-1", defaultExpandedPersonaId: null, groups })
    );
    rerender(tree({ selectedId: "legacy-1", defaultExpandedPersonaId: "p-gone", groups }));
    expect(screen.getByText("Legacy chat")).toBeInTheDocument();
  });

  it("a run log (detail has no personas) opens its persona's card; it is not a Recent row", () => {
    render(tree({ selectedId: "log-1", defaultExpandedPersonaId: null, groups: [finGroup] }));
    expect(screen.getByText("Fin chat")).toBeInTheDocument();
    expect(screen.queryByText("Digest run log")).not.toBeInTheDocument();
  });

  it("a partly unreachable selection opens the group it is listed in, not the disabled persona", () => {
    // Selection {Finance, disabled}: listed under Finance; the detail's first persona is the disabled one.
    render(
      tree({ selectedId: "fin-1", defaultExpandedPersonaId: "p-disabled", groups: [finGroup] })
    );
    expect(screen.getByText("Fin chat")).toBeInTheDocument();
  });

  it("falls back to the detail's persona when the conversation is in no loaded group", () => {
    render(tree({ selectedId: "fresh", defaultExpandedPersonaId: SALES.id, groups: [finGroup] }));
    expect(screen.getByRole("button", { name: /^Teach .+ a skill$/ })).toBeInTheDocument();
    expect(screen.queryByText("Fin chat")).not.toBeInTheDocument();
  });

  it("a user's own click wins until the open conversation changes", async () => {
    const user = userEvent.setup();
    const groups = [finGroup, combined];
    const { rerender } = render(
      tree({ selectedId: "both-1", defaultExpandedPersonaId: SALES.id, groups })
    );
    await user.click(screen.getByRole("button", { name: "Expand persona Finance" }));
    expect(screen.getByText("Fin chat")).toBeInTheDocument();
    rerender(tree({ selectedId: "both-1", defaultExpandedPersonaId: SALES.id, groups }));
    expect(screen.getByText("Fin chat")).toBeInTheDocument();
  });
});
