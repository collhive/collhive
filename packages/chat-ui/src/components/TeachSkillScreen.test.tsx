/**
 * Sociable tests for TeachSkillScreen. External seam mocked: the CollHiveClient
 * (api-client calls — outbound HTTP), same convention as
 * `AutomationsScreen.test.tsx` — everything else (real component tree,
 * real React state) is exercised for real.
 */
import { ApiError } from "@collhive/api-client";
import type { EmployeeSkill } from "@collhive/chat-core";
import type { EmployeePersona, TeachableServer } from "@collhive/types";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import TeachSkillScreen from "./TeachSkillScreen";

const PERSONA: EmployeePersona = {
  id: "persona-1",
  name: "Sales Ops",
  description: null,
  icon_url: null,
  skill_count: 6,
};

const TEACHABLE: TeachableServer[] = [
  {
    mcp_server_id: "srv-crm",
    display_name: "CRM",
    tools: [{ mcp_server_id: "srv-crm", mcp_tool: "accounts.list", classification: "read_only" }],
  },
  {
    mcp_server_id: "srv-billing",
    display_name: "Billing",
    tools: [
      { mcp_server_id: "srv-billing", mcp_tool: "invoices.status", classification: "read_only" },
    ],
  },
  {
    mcp_server_id: "srv-cal",
    display_name: "Calendar",
    tools: [
      { mcp_server_id: "srv-cal", mcp_tool: "freebusy.query", classification: "read_only" },
      { mcp_server_id: "srv-cal", mcp_tool: "events.insert", classification: "read_write" },
    ],
  },
];

function makeClient(overrides: Record<string, unknown> = {}) {
  return {
    listTeachableServers: vi.fn().mockResolvedValue(TEACHABLE),
    createPersonalSkill: vi.fn().mockResolvedValue({}),
    updatePersonalSkill: vi.fn().mockResolvedValue({}),
    deletePersonalSkill: vi.fn().mockResolvedValue(undefined),
    ...overrides,
  } as unknown as Parameters<typeof TeachSkillScreen>[0]["client"];
}

const EXISTING_PERSONAL_SKILL: EmployeeSkill = {
  id: "skill-personal-1",
  // The owner-derived slug prefix — this
  // string must NEVER be rendered anywhere in the composer; only
  // `display_name` may appear.
  name: "p-1a2b3c4d-weekly-territory-recap",
  display_name: "Weekly territory recap",
  description: "Summarise my accounts by territory.",
  expects: "a week or date range",
  personal: true,
  tools: [{ mcp_server_id: "srv-crm", mcp_tool: "accounts.list", classification: "read_only" }],
};

// A personal skill whose granting skill for ONE of its
// declared tools has since been disabled/edited/revoked — `legacy.report`
// is deliberately absent from `TEACHABLE` above.
const EXISTING_PERSONAL_SKILL_WITH_REVOKED_TOOL: EmployeeSkill = {
  id: "skill-personal-2",
  name: "p-1a2b3c4d-quarterly-review",
  display_name: "Quarterly review",
  description: "Summarise the quarter.",
  expects: null,
  personal: true,
  tools: [
    { mcp_server_id: "srv-crm", mcp_tool: "accounts.list", classification: "read_only" },
    { mcp_server_id: "srv-legacy", mcp_tool: "legacy.report", classification: "read_only" },
  ],
};

// Every declared tool has been revoked — none of them appear in `TEACHABLE`.
const EXISTING_PERSONAL_SKILL_ALL_REVOKED: EmployeeSkill = {
  id: "skill-personal-3",
  name: "p-1a2b3c4d-all-gone",
  display_name: "All gone",
  description: "Nothing left.",
  expects: null,
  personal: true,
  tools: [{ mcp_server_id: "srv-legacy", mcp_tool: "legacy.report", classification: "read_only" }],
};

describe("TeachSkillScreen — create mode", () => {
  it("renders the form's fields and the grouped checklist, with display names never the p- slug", async () => {
    const client = makeClient();
    render(
      <TeachSkillScreen
        client={client}
        persona={PERSONA}
        editingSkill={null}
        onClose={vi.fn()}
        onSaved={vi.fn()}
      />
    );

    expect(screen.getByText("Teach Sales Ops a skill")).toBeTruthy();
    expect(screen.getByText("Name")).toBeTruthy();
    expect(screen.getByText("What it should do")).toBeTruthy();
    expect(
      screen.getByText("The model reads this — describe the task, not the endpoints.")
    ).toBeTruthy();
    expect(screen.getByText(/optional/)).toBeTruthy();
    expect(screen.getByText("Tools it may use")).toBeTruthy();
    expect(screen.getByText("the tools Sales Ops attaches — this can't add access")).toBeTruthy();
    expect(
      screen.getByText(
        "Runs under your grants, checked per tool call — a personal skill packages instructions; it never expands what you can touch."
      )
    ).toBeTruthy();

    await waitFor(() => expect(client.listTeachableServers).toHaveBeenCalledWith("persona-1"));

    // Grouped by attached server, display name only.
    expect(await screen.findByText("via CRM")).toBeTruthy();
    expect(screen.getByText("via Billing")).toBeTruthy();
    expect(screen.getByText("via Calendar")).toBeTruthy();
    expect(screen.getByText("accounts.list")).toBeTruthy();
    expect(screen.getByText("invoices.status")).toBeTruthy();
    expect(screen.getByText("freebusy.query")).toBeTruthy();
    expect(screen.getByText("events.insert")).toBeTruthy();

    // Classification badges.
    expect(screen.getAllByText("read-only")).toHaveLength(3);
    expect(screen.getAllByText("read/write")).toHaveLength(1);

    // No dimmed "not granted to you" row exists at all.
    expect(screen.queryByText("not granted to you")).not.toBeInTheDocument();

    // The footer action text names the persona.
    expect(screen.getByText("visible only to you · listed under Sales Ops")).toBeTruthy();
    // The header says where the skill will live and never mentions a "My skills" persona.
    expect(screen.getByText(/It will be listed under Sales Ops/)).toBeTruthy();
    expect(document.body.textContent).not.toMatch(/My skills/);

    // Never the raw skill slug — only display_name is ever a valid render
    // source here (this screen never receives a granting skill's `name`
    // at all — TeachableServer carries no `name` field — so this also
    // pins that the wire shape itself can't leak one).
    expect(document.body.textContent).not.toMatch(/\bp-[0-9a-f]{8}-/);
  });

  it("submits a POST with persona_id and the checked tools as {mcp_server_id, mcp_tool} pairs", async () => {
    const client = makeClient();
    render(
      <TeachSkillScreen
        client={client}
        persona={PERSONA}
        editingSkill={null}
        onClose={vi.fn()}
        onSaved={vi.fn()}
      />
    );

    await screen.findByText("via CRM");

    fireEvent.change(screen.getByLabelText("Name"), {
      target: { value: "Weekly territory recap" },
    });
    fireEvent.change(screen.getByLabelText("What it should do"), {
      target: { value: "Summarise accounts by territory." },
    });
    fireEvent.click(screen.getByLabelText("Use tool accounts.list"));
    fireEvent.click(screen.getByLabelText("Use tool freebusy.query"));

    fireEvent.click(screen.getByText("Create skill"));

    await waitFor(() => expect(client.createPersonalSkill).toHaveBeenCalledTimes(1));
    const body = client.createPersonalSkill.mock.calls[0][0];
    expect(body.persona_id).toBe("persona-1");
    expect(body.display_name).toBe("Weekly territory recap");
    expect(body.tools).toEqual(
      expect.arrayContaining([
        { mcp_server_id: "srv-crm", mcp_tool: "accounts.list" },
        { mcp_server_id: "srv-cal", mcp_tool: "freebusy.query" },
      ])
    );
    expect(body.tools).toHaveLength(2);
  });

  it("disables Create skill until a name is entered — tools are optional", async () => {
    const client = makeClient();
    render(
      <TeachSkillScreen
        client={client}
        persona={PERSONA}
        editingSkill={null}
        onClose={vi.fn()}
        onSaved={vi.fn()}
      />
    );
    await screen.findByText("via CRM");

    expect(screen.getByText("Create skill")).toHaveProperty("disabled", true);

    fireEvent.change(screen.getByLabelText("Name"), { target: { value: "Recap" } });
    expect(screen.getByText("Create skill")).toHaveProperty("disabled", false);
    expect(screen.getByTestId("teach-skill-no-tools").textContent).toBe(
      "No tools checked — this skill will answer from what it should do, without tool calls."
    );

    fireEvent.click(screen.getByLabelText("Use tool accounts.list"));
    expect(screen.getByText("Create skill")).toHaveProperty("disabled", false);
    expect(screen.queryByTestId("teach-skill-no-tools")).not.toBeInTheDocument();
  });

  it("shows only the checklist's empty state when nothing is teachable", async () => {
    const client = makeClient({ listTeachableServers: vi.fn().mockResolvedValue([]) });
    render(
      <TeachSkillScreen
        client={client}
        persona={PERSONA}
        editingSkill={null}
        onClose={vi.fn()}
        onSaved={vi.fn()}
      />
    );
    expect(
      await screen.findByText(
        "Sales Ops attaches no tools you can use — this skill will answer without tools."
      )
    ).toBeTruthy();
    expect(screen.queryByTestId("teach-skill-no-tools")).not.toBeInTheDocument();
  });

  it("creates a tool-less skill with no tool checked: POST tools: []", async () => {
    const onSaved = vi.fn();
    const client = makeClient();
    render(
      <TeachSkillScreen
        client={client}
        persona={PERSONA}
        editingSkill={null}
        onClose={vi.fn()}
        onSaved={onSaved}
      />
    );
    await screen.findByText("via CRM");

    fireEvent.change(screen.getByLabelText("Name"), { target: { value: "Warm rewrite" } });
    fireEvent.change(screen.getByLabelText("What it should do"), {
      target: { value: "Rewrite my text in a warmer tone." },
    });
    fireEvent.click(screen.getByText("Create skill"));

    await waitFor(() => expect(client.createPersonalSkill).toHaveBeenCalledTimes(1));
    const body = client.createPersonalSkill.mock.calls[0][0];
    expect(body.tools).toEqual([]);
    expect(body.description).toBe("Rewrite my text in a warmer tone.");
    await waitFor(() => expect(onSaved).toHaveBeenCalled());
  });

  it("renders a 422 (a tool no longer teachable) inline, naming only what the server named", async () => {
    const client = makeClient({
      createPersonalSkill: vi
        .fn()
        .mockRejectedValue(
          new ApiError(
            422,
            "Tool 'events.insert' is not part of any skill you have access to — a personal skill can only reuse tools you can already use through another skill"
          )
        ),
    });
    render(
      <TeachSkillScreen
        client={client}
        persona={PERSONA}
        editingSkill={null}
        onClose={vi.fn()}
        onSaved={vi.fn()}
      />
    );
    await screen.findByText("via CRM");

    fireEvent.change(screen.getByLabelText("Name"), { target: { value: "Recap" } });
    fireEvent.click(screen.getByLabelText("Use tool accounts.list"));
    fireEvent.click(screen.getByText("Create skill"));

    expect(
      await screen.findByText(
        "Tool 'events.insert' is not part of any skill you have access to — a personal skill can only reuse tools you can already use through another skill"
      )
    ).toBeTruthy();
  });

  it("renders a 403 (no group grant) inline, naming only what the server named", async () => {
    const client = makeClient({
      createPersonalSkill: vi
        .fn()
        .mockRejectedValue(new ApiError(403, "You do not have access to persona 'Sales Ops'")),
    });
    render(
      <TeachSkillScreen
        client={client}
        persona={PERSONA}
        editingSkill={null}
        onClose={vi.fn()}
        onSaved={vi.fn()}
      />
    );
    await screen.findByText("via CRM");

    fireEvent.change(screen.getByLabelText("Name"), { target: { value: "Recap" } });
    fireEvent.click(screen.getByLabelText("Use tool accounts.list"));
    fireEvent.click(screen.getByText("Create skill"));

    expect(await screen.findByText("You do not have access to persona 'Sales Ops'")).toBeTruthy();
  });

  // A genuine name-collision 409 is NOT reachable through this endpoint as
  // built: `create_personal_skill` (backend/services/personal_skills.py)
  // never takes the caller's `display_name` as the model-facing slug — it
  // always derives an owner-prefixed one (`p-<owner8>-<slug>`) and
  // de-duplicates it server-side via `unique_slug`, specifically so it can
  // never collide. `extractDetail`/the inline
  // error rendering below is status-code-agnostic by design (it reads only
  // `ApiError.detail`, never branches on `.status`), so this test proves
  // that generic surfacing handles a 409 exactly like the 422/403 cases
  // above — the same assertion would catch a regression if a future
  // 409-shaped error (e.g. a persona-level conflict) is ever added here.
  it("renders a 409 inline the same way as any other ApiError, naming only what the server named", async () => {
    const client = makeClient({
      createPersonalSkill: vi
        .fn()
        .mockRejectedValue(new ApiError(409, "A skill by that name already exists")),
    });
    render(
      <TeachSkillScreen
        client={client}
        persona={PERSONA}
        editingSkill={null}
        onClose={vi.fn()}
        onSaved={vi.fn()}
      />
    );
    await screen.findByText("via CRM");

    fireEvent.change(screen.getByLabelText("Name"), { target: { value: "Recap" } });
    fireEvent.click(screen.getByLabelText("Use tool accounts.list"));
    fireEvent.click(screen.getByText("Create skill"));

    expect(await screen.findByText("A skill by that name already exists")).toBeTruthy();
  });

  it("calls onSaved (not onClose directly) on a successful create", async () => {
    const client = makeClient();
    const onSaved = vi.fn();
    render(
      <TeachSkillScreen
        client={client}
        persona={PERSONA}
        editingSkill={null}
        onClose={vi.fn()}
        onSaved={onSaved}
      />
    );
    await screen.findByText("via CRM");

    fireEvent.change(screen.getByLabelText("Name"), { target: { value: "Recap" } });
    fireEvent.click(screen.getByLabelText("Use tool accounts.list"));
    fireEvent.click(screen.getByText("Create skill"));

    await waitFor(() => expect(onSaved).toHaveBeenCalledTimes(1));
  });

  // FastAPI's own request-validation 422s (as opposed
  // to a service-raised ValidationError, which carries a plain string)
  // carry `detail` as an ARRAY of Pydantic error objects — the real shape
  // the backend sends for e.g. a tool pair declared twice
  // (`PersonalSkillCreate`'s own duplicate-pair validator). `ApiError`'s `detail` param is typed
  // `string`, but nothing validates that at the wire — cast to construct
  // the real runtime shape.
  it("renders an array-shaped 422 detail by joining every msg, instead of the generic fallback", async () => {
    const client = makeClient({
      createPersonalSkill: vi.fn().mockRejectedValue(
        new ApiError(422, [
          {
            type: "value_error",
            loc: ["body", "tools"],
            msg: "Value error, tool 'accounts.list' on server srv-crm is declared more than once",
          },
        ] as unknown as string)
      ),
    });
    render(
      <TeachSkillScreen
        client={client}
        persona={PERSONA}
        editingSkill={null}
        onClose={vi.fn()}
        onSaved={vi.fn()}
      />
    );
    await screen.findByText("via CRM");

    fireEvent.change(screen.getByLabelText("Name"), { target: { value: "Recap" } });
    fireEvent.click(screen.getByLabelText("Use tool accounts.list"));
    fireEvent.click(screen.getByText("Create skill"));

    expect(
      await screen.findByText(
        "Value error, tool 'accounts.list' on server srv-crm is declared more than once"
      )
    ).toBeTruthy();
  });

  it("joins MULTIPLE array-shaped 422 messages with '; ', proving it isn't just reading detail[0]", async () => {
    const client = makeClient({
      createPersonalSkill: vi.fn().mockRejectedValue(
        new ApiError(422, [
          { type: "value_error", loc: ["body", "display_name"], msg: "First problem" },
          { type: "value_error", loc: ["body", "tools"], msg: "Second problem" },
        ] as unknown as string)
      ),
    });
    render(
      <TeachSkillScreen
        client={client}
        persona={PERSONA}
        editingSkill={null}
        onClose={vi.fn()}
        onSaved={vi.fn()}
      />
    );
    await screen.findByText("via CRM");

    fireEvent.change(screen.getByLabelText("Name"), { target: { value: "Recap" } });
    fireEvent.click(screen.getByLabelText("Use tool accounts.list"));
    fireEvent.click(screen.getByText("Create skill"));

    expect(await screen.findByText("First problem; Second problem")).toBeTruthy();
  });
});

describe("TeachSkillScreen — edit mode", () => {
  it("prefills every field and the already-checked tools from the editing skill", async () => {
    const client = makeClient();
    render(
      <TeachSkillScreen
        client={client}
        persona={PERSONA}
        editingSkill={EXISTING_PERSONAL_SKILL}
        onClose={vi.fn()}
        onSaved={vi.fn()}
      />
    );

    expect(screen.getByText('Edit "Weekly territory recap"')).toBeTruthy();
    expect(screen.getByLabelText("Name")).toHaveProperty("value", "Weekly territory recap");
    expect(screen.getByLabelText("What it should do")).toHaveProperty(
      "value",
      "Summarise my accounts by territory."
    );
    expect(screen.getByLabelText(/^Expects/)).toHaveProperty("value", "a week or date range");

    await screen.findByText("via CRM");
    expect(screen.getByLabelText("Use tool accounts.list")).toHaveProperty("checked", true);
    expect(screen.getByLabelText("Use tool freebusy.query")).toHaveProperty("checked", false);

    expect(screen.getByText("Save changes")).toBeTruthy();
    expect(screen.queryByText("Create skill")).not.toBeInTheDocument();
    // Never the raw slug, even in edit mode.
    expect(document.body.textContent).not.toMatch(/\bp-[0-9a-f]{8}-/);
  });

  it("warns about a revoked tool and omits it from the PATCH, while keeping Save enabled for the surviving tool", async () => {
    const client = makeClient();
    render(
      <TeachSkillScreen
        client={client}
        persona={PERSONA}
        editingSkill={EXISTING_PERSONAL_SKILL_WITH_REVOKED_TOOL}
        onClose={vi.fn()}
        onSaved={vi.fn()}
      />
    );
    await screen.findByText("via CRM");

    expect(
      await screen.findByText(
        "1 tool this skill used is no longer available to you and will be removed on save: legacy.report."
      )
    ).toBeTruthy();
    // The revoked tool never gets a checkbox — there is nothing to show
    // it as checked or unchecked.
    expect(screen.queryByLabelText("Use tool legacy.report")).not.toBeInTheDocument();

    const saveButton = screen.getByText("Save changes");
    expect(saveButton).toHaveProperty("disabled", false);
    fireEvent.click(saveButton);

    await waitFor(() => expect(client.updatePersonalSkill).toHaveBeenCalledTimes(1));
    expect(client.updatePersonalSkill.mock.calls[0][1].tools).toEqual([
      { mcp_server_id: "srv-crm", mcp_tool: "accounts.list" },
    ]);
  });

  // Save is not disabled here: a skill
  // with no tools is valid — saving drops the revoked tools (as the notice
  // says) and the skill becomes tool-less: PATCH carries `tools: []`.
  it("saves as a tool-less skill when every declared tool has been revoked", async () => {
    const client = makeClient();
    render(
      <TeachSkillScreen
        client={client}
        persona={PERSONA}
        editingSkill={EXISTING_PERSONAL_SKILL_ALL_REVOKED}
        onClose={vi.fn()}
        onSaved={vi.fn()}
      />
    );
    await screen.findByText("via CRM");

    expect(
      await screen.findByText(
        "1 tool this skill used is no longer available to you and will be removed on save: legacy.report."
      )
    ).toBeTruthy();
    // The checklist itself still shows the caller's OTHER reachable
    // skills (this fixture's revoked tool isn't declared by any of
    // them) — none of them checked, since nothing in `checked` matches
    // a pair any of them declare.
    expect(screen.getByLabelText("Use tool accounts.list")).toHaveProperty("checked", false);

    expect(screen.getByText("Save changes")).toHaveProperty("disabled", false);

    fireEvent.click(screen.getByText("Save changes"));
    await waitFor(() => expect(client.updatePersonalSkill).toHaveBeenCalledTimes(1));
    expect(client.updatePersonalSkill.mock.calls[0][1].tools).toEqual([]);
  });

  it("submits a PATCH to the editing skill's id on Save changes", async () => {
    const client = makeClient();
    render(
      <TeachSkillScreen
        client={client}
        persona={PERSONA}
        editingSkill={EXISTING_PERSONAL_SKILL}
        onClose={vi.fn()}
        onSaved={vi.fn()}
      />
    );
    await screen.findByText("via CRM");

    fireEvent.click(screen.getByText("Save changes"));

    await waitFor(() => expect(client.updatePersonalSkill).toHaveBeenCalledTimes(1));
    expect(client.updatePersonalSkill.mock.calls[0][0]).toBe("skill-personal-1");
    expect(client.updatePersonalSkill.mock.calls[0][1].tools).toEqual([
      { mcp_server_id: "srv-crm", mcp_tool: "accounts.list" },
    ]);
  });

  it('shows a "Delete skill" affordance only in edit mode, confirms via modal, and calls deletePersonalSkill + onSaved', async () => {
    const client = makeClient();
    const onSaved = vi.fn();
    render(
      <TeachSkillScreen
        client={client}
        persona={PERSONA}
        editingSkill={EXISTING_PERSONAL_SKILL}
        onClose={vi.fn()}
        onSaved={onSaved}
      />
    );
    await screen.findByText("via CRM");

    fireEvent.click(screen.getByText("Delete skill"));
    expect(await screen.findByText('Delete "Weekly territory recap"?')).toBeTruthy();
    expect(client.deletePersonalSkill).not.toHaveBeenCalled();

    fireEvent.click(screen.getByText("Delete"));

    await waitFor(() =>
      expect(client.deletePersonalSkill).toHaveBeenCalledWith("skill-personal-1")
    );
    await waitFor(() => expect(onSaved).toHaveBeenCalledTimes(1));
  });

  it('warns "Used by N of your automations." in the delete confirmation when automations run the skill', async () => {
    render(
      <TeachSkillScreen
        client={makeClient()}
        persona={PERSONA}
        editingSkill={{ ...EXISTING_PERSONAL_SKILL, automation_count: 2 }}
        onClose={vi.fn()}
        onSaved={vi.fn()}
      />
    );
    await screen.findByText("via CRM");

    fireEvent.click(screen.getByText("Delete skill"));
    await screen.findByText('Delete "Weekly territory recap"?');
    expect(screen.getByText(/Used by 2 of your automations\./)).toBeInTheDocument();
  });

  it("shows no automations warning when none run the skill", async () => {
    render(
      <TeachSkillScreen
        client={makeClient()}
        persona={PERSONA}
        editingSkill={{ ...EXISTING_PERSONAL_SKILL, automation_count: 0 }}
        onClose={vi.fn()}
        onSaved={vi.fn()}
      />
    );
    await screen.findByText("via CRM");

    fireEvent.click(screen.getByText("Delete skill"));
    await screen.findByText('Delete "Weekly territory recap"?');
    expect(screen.queryByText(/Used by/)).not.toBeInTheDocument();
  });

  it("cancelling the delete confirmation never calls deletePersonalSkill", async () => {
    const client = makeClient();
    render(
      <TeachSkillScreen
        client={client}
        persona={PERSONA}
        editingSkill={EXISTING_PERSONAL_SKILL}
        onClose={vi.fn()}
        onSaved={vi.fn()}
      />
    );
    await screen.findByText("via CRM");

    fireEvent.click(screen.getByText("Delete skill"));
    await screen.findByText('Delete "Weekly territory recap"?');
    fireEvent.click(screen.getByText("Cancel"));

    expect(screen.queryByText('Delete "Weekly territory recap"?')).not.toBeInTheDocument();
    expect(client.deletePersonalSkill).not.toHaveBeenCalled();
  });

  it("renders a failed delete's error inline, keeps the modal closed, and never calls onSaved", async () => {
    const client = makeClient({
      deletePersonalSkill: vi.fn().mockRejectedValue(new ApiError(404, "Skill not found")),
    });
    const onSaved = vi.fn();
    render(
      <TeachSkillScreen
        client={client}
        persona={PERSONA}
        editingSkill={EXISTING_PERSONAL_SKILL}
        onClose={vi.fn()}
        onSaved={onSaved}
      />
    );
    await screen.findByText("via CRM");

    fireEvent.click(screen.getByText("Delete skill"));
    await screen.findByText('Delete "Weekly territory recap"?');
    fireEvent.click(screen.getByText("Delete"));

    expect(await screen.findByText("Skill not found")).toBeTruthy();
    expect(screen.queryByText('Delete "Weekly territory recap"?')).not.toBeInTheDocument();
    expect(onSaved).not.toHaveBeenCalled();
  });

  it("does not render a Delete skill affordance in create mode", async () => {
    const client = makeClient();
    render(
      <TeachSkillScreen
        client={client}
        persona={PERSONA}
        editingSkill={null}
        onClose={vi.fn()}
        onSaved={vi.fn()}
      />
    );
    await screen.findByText("via CRM");
    expect(screen.queryByText("Delete skill")).not.toBeInTheDocument();
  });
});

describe("TeachSkillScreen — navigation", () => {
  it("calls onClose when Back to chat is clicked", () => {
    const client = makeClient();
    const onClose = vi.fn();
    render(
      <TeachSkillScreen
        client={client}
        persona={PERSONA}
        editingSkill={null}
        onClose={onClose}
        onSaved={vi.fn()}
      />
    );
    fireEvent.click(screen.getByText("Back to chat"));
    expect(onClose).toHaveBeenCalledTimes(1);
  });
});

// The backend screens a personal skill's name + description
// with the caller's chat policy on save — a blocked save is a 422 carrying
// the policy's own refusal message, a guard that cannot run is a 503 with
// a distinct "try again" message. Both render inline and leave the form
// editable so the employee can reword and save again.
describe("TeachSkillScreen — chat-policy screening on save", () => {
  const POLICY_REFUSAL = "That topic is off-limits in this workspace.";
  const SCREEN_UNAVAILABLE =
    "This skill could not be checked against your workspace's chat policy right now, so it was not saved. Please try again.";

  it("shows the policy's refusal inline, keeps what was typed, and saves once reworded", async () => {
    const onSaved = vi.fn();
    const createPersonalSkill = vi
      .fn()
      .mockRejectedValueOnce(new ApiError(422, POLICY_REFUSAL))
      .mockResolvedValueOnce({});
    const client = makeClient({ createPersonalSkill });
    render(
      <TeachSkillScreen
        client={client}
        persona={PERSONA}
        editingSkill={null}
        onClose={vi.fn()}
        onSaved={onSaved}
      />
    );
    await screen.findByText("via CRM");

    fireEvent.change(screen.getByLabelText("Name"), { target: { value: "Heist planner" } });
    fireEvent.change(screen.getByLabelText("What it should do"), {
      target: { value: "Plan the ZANZIBAR heist." },
    });
    fireEvent.click(screen.getByText("Create skill"));

    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toBe(POLICY_REFUSAL);
    expect(onSaved).not.toHaveBeenCalled();
    // The form is untouched and still editable — nothing was lost.
    expect((screen.getByLabelText("Name") as HTMLInputElement).value).toBe("Heist planner");
    const description = screen.getByLabelText("What it should do") as HTMLTextAreaElement;
    expect(description.value).toBe("Plan the ZANZIBAR heist.");
    expect(description.disabled).toBe(false);
    const submit = screen.getByText("Create skill").closest("button") as HTMLButtonElement;
    expect(submit.disabled).toBe(false);

    fireEvent.change(description, { target: { value: "Summarise my renewals." } });
    fireEvent.click(submit);

    await waitFor(() => expect(onSaved).toHaveBeenCalledTimes(1));
    expect(createPersonalSkill).toHaveBeenCalledTimes(2);
    expect(createPersonalSkill.mock.calls[1][0].description).toBe("Summarise my renewals.");
  });

  it("shows the distinct 'could not be checked' message inline when the guard is unavailable", async () => {
    const onSaved = vi.fn();
    const client = makeClient({
      updatePersonalSkill: vi.fn().mockRejectedValue(new ApiError(503, SCREEN_UNAVAILABLE)),
    });
    render(
      <TeachSkillScreen
        client={client}
        persona={PERSONA}
        editingSkill={EXISTING_PERSONAL_SKILL}
        onClose={vi.fn()}
        onSaved={onSaved}
      />
    );
    await screen.findByText("via CRM");

    fireEvent.click(screen.getByText("Save changes"));

    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toBe(SCREEN_UNAVAILABLE);
    expect(onSaved).not.toHaveBeenCalled();
    const save = screen.getByText("Save changes").closest("button") as HTMLButtonElement;
    expect(save.disabled).toBe(false);
  });
});

describe("TeachSkillScreen — reports unsaved edits", () => {
  function renderScreen(editing: EmployeeSkill | null, onDirtyChange: (d: boolean) => void) {
    return render(
      <TeachSkillScreen
        client={makeClient()}
        persona={PERSONA}
        editingSkill={editing}
        onClose={vi.fn()}
        onSaved={vi.fn()}
        onDirtyChange={onDirtyChange}
      />
    );
  }

  it("a new form is clean until something is typed, and clean again once it is emptied", async () => {
    const onDirtyChange = vi.fn();
    renderScreen(null, onDirtyChange);
    await screen.findByText("via CRM");
    expect(onDirtyChange).toHaveBeenLastCalledWith(false);

    fireEvent.change(screen.getByLabelText("Name"), { target: { value: "X" } });
    expect(onDirtyChange).toHaveBeenLastCalledWith(true);
    fireEvent.change(screen.getByLabelText("Name"), { target: { value: "" } });
    expect(onDirtyChange).toHaveBeenLastCalledWith(false);
  });

  it("an edit form opens clean; a changed field or tool choice makes it dirty", async () => {
    const onDirtyChange = vi.fn();
    renderScreen(EXISTING_PERSONAL_SKILL, onDirtyChange);
    await screen.findByText("via CRM");
    expect(onDirtyChange).toHaveBeenLastCalledWith(false);

    fireEvent.click(screen.getByLabelText("Use tool accounts.list"));
    expect(onDirtyChange).toHaveBeenLastCalledWith(true);
    fireEvent.click(screen.getByLabelText("Use tool accounts.list"));
    expect(onDirtyChange).toHaveBeenLastCalledWith(false);
    fireEvent.change(screen.getByLabelText("Expects", { exact: false }), {
      target: { value: "something else" },
    });
    expect(onDirtyChange).toHaveBeenLastCalledWith(true);
  });

  it("unmounting clears the flag", async () => {
    const onDirtyChange = vi.fn();
    const { unmount } = renderScreen(null, onDirtyChange);
    await screen.findByText("via CRM");
    fireEvent.change(screen.getByLabelText("Name"), { target: { value: "X" } });
    unmount();
    expect(onDirtyChange).toHaveBeenLastCalledWith(false);
  });
});
