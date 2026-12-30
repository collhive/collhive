/**
 * Sociable tests for PersonasPageInner — the admin Personas page, migrated
 * onto the shared primitives (`PageHeader`/`FilterRow`/`DataTable`/
 * `RowMenu`/`InlinePanel`) and off every form dialog.
 *
 * Cluster: PersonasPageInner → useClient (real) → fetch (seam).
 * External seams mocked: fetch (URL+method-routed), next/navigation.
 *
 * Behaviour verified:
 *   1. Empty state when there are no personas.
 *   2. A persona row renders with the bare `data-agent-id={persona.id}`
 *      (the focus-target pattern) and its skill/automation
 *      counts in their own columns. There is no Access (role) column any
 *      more (roles no longer grant persona access).
 *   3. Edit: kebab → InlinePanel with the persona's fields prefilled;
 *      saving calls patchPersona and updates the row; Cancel discards.
 *      It carries no model fields and never sends model_id/backups.
 *  3b. Models: second in the row menu;
 *      its InlinePanel holds the model setting (primary + backups), saves
 *      only those two fields, shows a 422 refusal inline, guards Escape.
 *   4. Attach skills: kebab → InlinePanel listing the attachable-skills
 *      catalog; selecting an unattached row and confirming calls
 *      attachSkillToPersona and reloads the list; an already-attached row
 *      shows a working Detach button (the documented deviation from the original
 *      design's static "already attached" marker) that calls
 *      detachSkillFromPersona without closing the panel.
 *   5. Attach automation: same InlinePanel pattern over the blueprint
 *      catalog, including its own Detach deviation.
 *   6. Delete stays a ConfirmModal (DeletePersonaModal, unchanged).
 *   7. The search box filters rows by name/description.
 *   8. The Users column shows `connected_user_count`; the Edit
 *      panel carries the Prompt field, prefilled, sent on Save.
 *   9. No backing-group notion and no private-persona
 *      affordance (no "Show private personas" filter, no Owner column);
 *      the Edit panel's Enabled toggle PATCHes `enabled`; a disabled
 *      persona carries a "Disabled" pill.
 */

import type {
  BlueprintAdminListItem,
  PersonaAttachableSkill,
  PersonaListItem,
} from "@collhive/types";
import { cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ReactNode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AuthProvider } from "@/lib/auth";
import { PersonasPageInner } from "./PersonasPageInner";

const fetchStub = vi.hoisted(() => {
  const stub = vi.fn();
  vi.stubGlobal("fetch", stub);
  return stub;
});

const router = vi.hoisted(() => ({ push: vi.fn(), replace: vi.fn() }));
const searchParamsGet = vi.hoisted(() => vi.fn(() => null as string | null));
const searchParams = vi.hoisted(() => ({ get: searchParamsGet }));

vi.mock("next/navigation", () => ({
  useRouter: () => router,
  usePathname: () => "/admin/personas",
  useSearchParams: () => searchParams,
}));

process.env.NEXT_PUBLIC_API_URL = "http://localhost:8000";

function jsonResponse(data: unknown, status = 200): Response {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function makePersonaListItem(overrides: Partial<PersonaListItem> = {}): PersonaListItem {
  return {
    id: "persona-1",
    name: "Sales Ops",
    description: "Books meetings",
    prompt: "",
    icon_url: null,
    models: [],
    check_models: [],
    enabled: true,
    skill_count: 1,
    automation_count: 0,
    server_count: 0,
    connected_user_count: 0,
    created_at: "2026-08-31T00:00:00Z",
    ...overrides,
  };
}

function makeAttachableSkill(
  overrides: Partial<PersonaAttachableSkill> = {}
): PersonaAttachableSkill {
  return {
    id: "skill-1",
    display_name: "Prep account brief",
    tool_count: 2,
    server_names: ["inventory"],
    tool_names: ["get_account", "list_meetings"],
    mutating: false,
    attached: false,
    other_personas: [],
    ...overrides,
  };
}

function makeBlueprint(overrides: Partial<BlueprintAdminListItem> = {}): BlueprintAdminListItem {
  return {
    id: "bp-1",
    display_name: "Daily Digest",
    published: true,
    instance_count: 0,
    ...overrides,
  } as BlueprintAdminListItem;
}

const PERSONAS_URL = "/api/admin/personas";

function routeFetch(opts: {
  list?: PersonaListItem[];
  attachableSkills?: PersonaAttachableSkill[];
  personaAutomationIds?: string[];
  blueprints?: BlueprintAdminListItem[];
  /** The model catalog: one provider "Mistral" offering these. */
  models?: { id: string; display_name: string }[];
  onPatch?: (body: Record<string, unknown>) => Response;
  onAttachSkill?: (skillId: string) => Response;
  onDetachSkill?: (skillId: string) => Response;
  onAttachAutomation?: (blueprintId: string) => Response;
  onDetachAutomation?: (blueprintId: string) => Response;
  onDelete?: () => Response;
}) {
  const {
    list = [],
    attachableSkills = [],
    personaAutomationIds = [],
    blueprints = [],
    models = [],
    onPatch,
    onAttachSkill,
    onDetachSkill,
    onAttachAutomation,
    onDetachAutomation,
    onDelete,
  } = opts;

  fetchStub.mockImplementation((url: string, init?: RequestInit) => {
    const method = (init?.method ?? "GET").toUpperCase();
    if (typeof url !== "string") return Promise.resolve(jsonResponse([]));

    if (url.includes("/api/admin/automation-blueprints") && method === "GET") {
      return Promise.resolve(jsonResponse(blueprints));
    }
    if (url.endsWith("/api/admin/providers")) {
      return Promise.resolve(
        jsonResponse(models.length ? [{ id: "p1", name: "Mistral", enabled: true }] : [])
      );
    }
    if (url.endsWith("/api/admin/providers/p1/models")) {
      return Promise.resolve(jsonResponse(models.map((m) => ({ ...m, enabled: true }))));
    }
    if (url.includes("/api/admin/providers")) return Promise.resolve(jsonResponse([]));

    if (!url.includes(PERSONAS_URL)) return Promise.resolve(jsonResponse([]));

    // The "Servers & tools" panel's two reads.
    if (/\/personas\/[^/]+\/servers$/.test(url) && method === "GET") {
      return Promise.resolve(jsonResponse([]));
    }
    if (/\/personas\/[^/]+\/attachable-servers$/.test(url) && method === "GET") {
      return Promise.resolve(
        jsonResponse([
          {
            mcp_server_id: "srv-1",
            name: "github",
            display_name: "GitHub",
            kind: "native_mcp",
            credential_scope: "shared",
            tool_count: 2,
            tool_names: ["create_issue", "list_issues"],
          },
        ])
      );
    }
    if (/\/personas\/[^/]+\/attachable-skills$/.test(url) && method === "GET") {
      return Promise.resolve(jsonResponse(attachableSkills));
    }
    const attachSkillMatch = url.match(/\/personas\/([^/]+)\/skills$/);
    if (attachSkillMatch && method === "POST") {
      const body = init?.body ? JSON.parse(init.body as string) : {};
      return Promise.resolve(
        onAttachSkill ? onAttachSkill(body.skill_id) : jsonResponse({ id: body.skill_id })
      );
    }
    const detachSkillMatch = url.match(/\/personas\/[^/]+\/skills\/([^/]+)$/);
    if (detachSkillMatch && method === "DELETE") {
      return Promise.resolve(
        onDetachSkill ? onDetachSkill(detachSkillMatch[1]) : new Response(null, { status: 204 })
      );
    }
    const attachAutoMatch = url.match(/\/personas\/[^/]+\/automations\/([^/]+)$/);
    if (attachAutoMatch && method === "POST") {
      return Promise.resolve(
        onAttachAutomation
          ? onAttachAutomation(attachAutoMatch[1])
          : jsonResponse(makeBlueprint({ id: attachAutoMatch[1] }))
      );
    }
    if (attachAutoMatch && method === "DELETE") {
      return Promise.resolve(
        onDetachAutomation
          ? onDetachAutomation(attachAutoMatch[1])
          : new Response(null, { status: 204 })
      );
    }
    if (/\/personas\/[^/]+$/.test(url) && method === "PATCH") {
      const body = init?.body ? JSON.parse(init.body as string) : {};
      return Promise.resolve(
        onPatch ? onPatch(body) : jsonResponse(list[0] ?? makePersonaListItem())
      );
    }
    if (/\/personas\/[^/]+$/.test(url) && method === "DELETE") {
      return Promise.resolve(onDelete ? onDelete() : new Response(null, { status: 204 }));
    }
    if (/\/personas\/[^/]+$/.test(url) && method === "GET") {
      // getPersona() — used by the attach-automations panel to know which
      // blueprints are already attached to THIS persona.
      const id = url.split("/personas/")[1];
      return Promise.resolve(
        jsonResponse({
          id,
          enabled: true,
          name: list.find((p) => p.id === id)?.name ?? "Sales Ops",
          description: null,
          icon_url: null,
          models: [],
          created_at: "2026-08-31T00:00:00Z",
          updated_at: "2026-08-31T00:00:00Z",
          skills: [],
          automations: personaAutomationIds.map((bid) => makeBlueprint({ id: bid })),
        })
      );
    }
    if (url === `http://localhost:8000${PERSONAS_URL}` && method === "GET") {
      return Promise.resolve(jsonResponse(list));
    }
    return Promise.resolve(jsonResponse({}));
  });
}

function Wrapper({ children }: { children: ReactNode }) {
  return <AuthProvider>{children}</AuthProvider>;
}

function renderPage() {
  localStorage.setItem("collhive_token", "test-token");
  return render(
    <Wrapper>
      <PersonasPageInner />
    </Wrapper>
  );
}

beforeEach(() => {
  cleanup();
  fetchStub.mockReset();
  router.push.mockReset();
  router.replace.mockReset();
  searchParamsGet.mockReset();
  searchParamsGet.mockReturnValue(null);
  localStorage.clear();
});

describe("PersonasPageInner — list", () => {
  it("shows the empty state when there are no personas", async () => {
    routeFetch({ list: [] });
    renderPage();
    expect(await screen.findByText(/No personas defined yet/i)).toBeInTheDocument();
  });

  it("renders a persona row with the bare data-agent-id (pattern) and its unit-bearing counts", async () => {
    routeFetch({
      list: [makePersonaListItem({ skill_count: 6, automation_count: 2 })],
    });
    renderPage();
    await screen.findByText("Sales Ops");
    expect(document.querySelector('[data-agent-id="persona-1"]')).toBeInTheDocument();
    expect(screen.getByText("6 skills")).toBeInTheDocument();
    expect(screen.getByText("2 automations")).toBeInTheDocument();
  });

  it("has no Access (role) column — roles no longer grant persona access", async () => {
    routeFetch({ list: [makePersonaListItem({})] });
    renderPage();
    await screen.findByText("Sales Ops");
    expect(screen.queryByRole("columnheader", { name: "Access" })).not.toBeInTheDocument();
    expect(screen.getByRole("columnheader", { name: "Users" })).toBeInTheDocument();
    expect(screen.queryByText(/\d+ roles?$/)).not.toBeInTheDocument();
  });

  it("shows 'no skills'/'no automations' for zero, matching the design's own zero-case copy", async () => {
    routeFetch({
      list: [makePersonaListItem({ skill_count: 0, automation_count: 0 })],
    });
    renderPage();
    await screen.findByText("Sales Ops");
    expect(screen.getByText("no skills")).toBeInTheDocument();
    expect(screen.getByText("no automations")).toBeInTheDocument();
  });

  it("shows singular '1 skill'/'1 automation' correctly", async () => {
    routeFetch({
      list: [makePersonaListItem({ skill_count: 1, automation_count: 1 })],
    });
    renderPage();
    await screen.findByText("Sales Ops");
    expect(screen.getByText("1 skill")).toBeInTheDocument();
    expect(screen.getByText("1 automation")).toBeInTheDocument();
  });

  it("the search box filters rows by name", async () => {
    const user = userEvent.setup();
    routeFetch({
      list: [
        makePersonaListItem({ id: "persona-1", name: "Sales Ops" }),
        makePersonaListItem({ id: "persona-2", name: "Finance" }),
      ],
    });
    renderPage();
    await screen.findByText("Sales Ops");
    expect(screen.getByText("Finance")).toBeInTheDocument();

    await user.type(screen.getByPlaceholderText("Search personas…"), "Sales");
    await waitFor(() => expect(screen.queryByText("Finance")).not.toBeInTheDocument());
    expect(screen.getByText("Sales Ops")).toBeInTheDocument();
  });
});

describe("PersonasPageInner — Users column + Prompt field", () => {
  it("shows each persona's connected-user count in the Users column", async () => {
    routeFetch({
      list: [
        makePersonaListItem({ id: "persona-1", name: "Sales Ops", connected_user_count: 3 }),
        makePersonaListItem({ id: "persona-2", name: "Finance", connected_user_count: 1 }),
        makePersonaListItem({ id: "persona-3", name: "Legal", connected_user_count: 0 }),
      ],
    });
    renderPage();
    await screen.findByText("Sales Ops");
    expect(screen.getByRole("columnheader", { name: "Users" })).toBeInTheDocument();
    expect(document.querySelector('[data-agent-id="persona-users-persona-1"]')).toHaveTextContent(
      "3 users"
    );
    expect(document.querySelector('[data-agent-id="persona-users-persona-2"]')).toHaveTextContent(
      "1 user"
    );
    expect(document.querySelector('[data-agent-id="persona-users-persona-3"]')).toHaveTextContent(
      "no users"
    );
  });

  it("the Edit panel prefills the Prompt with its help text, and Save sends the edited prompt", async () => {
    const user = userEvent.setup();
    routeFetch({ list: [makePersonaListItem({ prompt: "Be brief." })] });
    renderPage();
    await screen.findByText("Sales Ops");

    await user.click(screen.getByRole("button", { name: "Actions for Sales Ops" }));
    await user.click(screen.getByRole("menuitem", { name: "Edit" }));

    const promptField = await screen.findByLabelText("Prompt");
    expect(promptField).toHaveValue("Be brief.");
    expect(
      screen.getByText(
        "Tone, how this persona introduces itself, and house rules. Task instructions belong to skills."
      )
    ).toBeInTheDocument();

    const patches: Record<string, unknown>[] = [];
    routeFetch({
      list: [makePersonaListItem({ prompt: "Be brief." })],
      onPatch: (body) => {
        patches.push(body);
        return jsonResponse(makePersonaListItem({ prompt: "Be brief. Sign off as Ada." }));
      },
    });

    await user.type(promptField, " Sign off as Ada.");
    await user.click(screen.getByRole("button", { name: "Save" }));

    await waitFor(() => expect(patches).toHaveLength(1));
    expect(patches[0].prompt).toBe("Be brief. Sign off as Ada.");
    await waitFor(() => expect(screen.queryByLabelText("Prompt")).not.toBeInTheDocument());
  });

  it("an edit to the Prompt alone makes the panel dirty (Escape no longer closes it)", async () => {
    const user = userEvent.setup();
    routeFetch({ list: [makePersonaListItem()] });
    renderPage();
    await screen.findByText("Sales Ops");

    await user.click(screen.getByRole("button", { name: "Actions for Sales Ops" }));
    await user.click(screen.getByRole("menuitem", { name: "Edit" }));
    await user.type(await screen.findByLabelText("Prompt"), "Hi");

    await user.keyboard("{Escape}");
    expect(screen.getByLabelText("Prompt")).toHaveValue("Hi");
  });
});

describe("PersonasPageInner — Edit", () => {
  it("opens an InlinePanel prefilled with the row's fields; Save patches and updates the row", async () => {
    const user = userEvent.setup();
    routeFetch({ list: [makePersonaListItem({ name: "Sales Ops" })] });
    renderPage();
    await screen.findByText("Sales Ops");

    await user.click(screen.getByRole("button", { name: "Actions for Sales Ops" }));
    await user.click(screen.getByRole("menuitem", { name: "Edit" }));

    const nameInput = await screen.findByLabelText("Name");
    expect(nameInput).toHaveValue("Sales Ops");

    routeFetch({
      list: [makePersonaListItem({ name: "Sales Ops" })],
      onPatch: () => jsonResponse(makePersonaListItem({ name: "Sales & Ops" })),
    });

    await user.clear(nameInput);
    await user.type(nameInput, "Sales & Ops");
    await user.click(screen.getByRole("button", { name: "Save" }));

    await waitFor(() => expect(screen.getByText("Sales & Ops")).toBeInTheDocument());
    // The panel closes on a successful save.
    expect(screen.queryByLabelText("Name")).not.toBeInTheDocument();
  });

  it("renders no model fields and its Save sends no models list", async () => {
    const user = userEvent.setup();
    const persona = makePersonaListItem({
      name: "Backed",
      models: [{ model_id: "model-1" }, { model_id: "model-2" }],
    });
    let patched: Record<string, unknown> | null = null;
    routeFetch({
      list: [persona],
      onPatch: (body) => {
        patched = body;
        return jsonResponse(persona);
      },
    });
    renderPage();
    await screen.findByText("Backed");
    await user.click(screen.getByRole("button", { name: "Actions for Backed" }));
    await user.click(screen.getByRole("menuitem", { name: "Edit" }));
    await user.type(await screen.findByLabelText("Name"), " 2");

    // The model setting lives in the "Models" panel now.
    expect(screen.queryByRole("group", { name: "Models setting" })).toBeNull();
    expect(screen.queryByRole("list", { name: "Models list" })).toBeNull();
    expect(screen.queryByLabelText("Entry 1 model")).toBeNull();

    await user.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(patched).not.toBeNull());
    expect(patched).toMatchObject({ name: "Backed 2" });
    expect(patched).not.toHaveProperty("models");
  });

  it("shows the 409 inline in the panel when the new name collides — no dialog, panel stays open", async () => {
    const user = userEvent.setup();
    routeFetch({ list: [makePersonaListItem({ name: "Sales Ops" })] });
    renderPage();
    await screen.findByText("Sales Ops");

    await user.click(screen.getByRole("button", { name: "Actions for Sales Ops" }));
    await user.click(screen.getByRole("menuitem", { name: "Edit" }));

    const nameInput = await screen.findByLabelText("Name");

    routeFetch({
      list: [makePersonaListItem({ name: "Sales Ops" })],
      onPatch: () => jsonResponse({ detail: "A persona named 'Finance' already exists." }, 409),
    });

    await user.clear(nameInput);
    await user.type(nameInput, "Finance");
    await user.click(screen.getByRole("button", { name: "Save" }));

    // Exact string, same reasoning as the create
    // route's own test.
    const alert = await screen.findByText("A persona named 'Finance' already exists.");
    expect(alert).toBeInTheDocument();
    // Role="alert" + focus, not stranded on <body>.
    expect(alert).toHaveAttribute("role", "alert");
    expect(alert).toHaveFocus();
    // No dialog — the panel (with the Name field) is still open.
    expect(screen.getByLabelText("Name")).toBeInTheDocument();
  });

  it("Escape is a no-op once the Edit panel has unsaved changes — Cancel is the way out", async () => {
    const user = userEvent.setup();
    routeFetch({ list: [makePersonaListItem({ name: "Sales Ops" })] });
    renderPage();
    await screen.findByText("Sales Ops");

    await user.click(screen.getByRole("button", { name: "Actions for Sales Ops" }));
    await user.click(screen.getByRole("menuitem", { name: "Edit" }));

    const nameInput = await screen.findByLabelText("Name");
    await user.type(nameInput, "X");

    await user.keyboard("{Escape}");
    expect(screen.getByLabelText("Name")).toHaveValue("Sales OpsX");

    await user.click(screen.getByRole("button", { name: "Cancel" }));
    expect(screen.queryByLabelText("Name")).not.toBeInTheDocument();
  });

  it("Escape still closes the Edit panel when nothing has been typed", async () => {
    const user = userEvent.setup();
    routeFetch({ list: [makePersonaListItem({ name: "Sales Ops" })] });
    renderPage();
    await screen.findByText("Sales Ops");

    await user.click(screen.getByRole("button", { name: "Actions for Sales Ops" }));
    await user.click(screen.getByRole("menuitem", { name: "Edit" }));
    await screen.findByLabelText("Name");

    await user.keyboard("{Escape}");
    expect(screen.queryByLabelText("Name")).not.toBeInTheDocument();
  });

  it("Cancel discards the edit and closes the panel", async () => {
    const user = userEvent.setup();
    routeFetch({ list: [makePersonaListItem({ name: "Sales Ops" })] });
    renderPage();
    await screen.findByText("Sales Ops");

    await user.click(screen.getByRole("button", { name: "Actions for Sales Ops" }));
    await user.click(screen.getByRole("menuitem", { name: "Edit" }));
    await screen.findByLabelText("Name");

    await user.click(screen.getByRole("button", { name: "Cancel" }));
    expect(screen.queryByLabelText("Name")).not.toBeInTheDocument();
    expect(screen.getByText("Sales Ops")).toBeInTheDocument();
  });
});

describe("PersonasPageInner — row menu order", () => {
  function menuLabels(): string[] {
    return screen.getAllByRole("menuitem").map((el) => el.textContent?.trim() ?? "");
  }

  it("a shared persona: Edit · Models · Attach skills · Servers & tools · Attach automation · Delete", async () => {
    const user = userEvent.setup();
    routeFetch({ list: [makePersonaListItem()] });
    renderPage();
    await screen.findByText("Sales Ops");
    await user.click(screen.getByRole("button", { name: "Actions for Sales Ops" }));

    expect(menuLabels()).toEqual([
      "Edit",
      "Models",
      "Attach skills",
      "Servers & tools",
      "Attach automation",
      "Delete",
    ]);
    expect(screen.getByRole("menuitem", { name: "Models" })).toHaveAttribute(
      "data-agent-id",
      "persona-models-persona-1"
    );
  });
});

describe("PersonasPageInner — Models", () => {
  const MODELS = [
    { id: "model-1", display_name: "Large" },
    { id: "model-2", display_name: "Small" },
    { id: "model-3", display_name: "Tiny" },
  ];
  const models = [
    { model_id: "model-1" },
    { model_id: "model-2" },
    { chain_id: "chain-1" },
    { model_id: "model-3" },
  ];
  const persona = makePersonaListItem({ name: "Backed", models });

  async function openModels(user: ReturnType<typeof userEvent.setup>) {
    await screen.findByText("Backed");
    await user.click(screen.getByRole("button", { name: "Actions for Backed" }));
    await user.click(screen.getByRole("menuitem", { name: "Models" }));
    return screen.findByRole("group", { name: "Models setting" });
  }

  it("opens 'Models for <name>' with the current list, first choice first, and no identity fields", async () => {
    const user = userEvent.setup();
    routeFetch({ list: [persona], models: MODELS });
    renderPage();
    const setting = await openModels(user);

    expect(screen.getByText("Models for Backed")).toBeInTheDocument();
    await waitFor(() =>
      expect(within(setting).getByLabelText("Entry 1 model")).toHaveValue("model-1")
    );
    const rows = within(screen.getByRole("list", { name: "Models list" })).getAllByRole("listitem");
    expect(rows).toHaveLength(4);
    expect(screen.getByTestId("form-persona-model-entry-caption-0")).toHaveTextContent(
      "First choice"
    );
    expect(within(setting).getByLabelText("Entry 2 model")).toHaveValue("model-2");
    // (No chain list is served here, so the chain row has no name to show.)
    expect(within(setting).getByLabelText("Entry 3 chain")).toBeInTheDocument();
    expect(within(setting).getByLabelText("Entry 4 model")).toHaveValue("model-3");
    // Identity fields stay in Edit.
    expect(screen.queryByLabelText("Name")).toBeNull();
    expect(screen.queryByLabelText("Prompt")).toBeNull();
    expect(screen.queryByRole("switch")).toBeNull();
  });

  it("Save PATCHes only the whole models list, in order, then closes and refreshes the row", async () => {
    const user = userEvent.setup();
    let patched: Record<string, unknown> | null = null;
    const saved = {
      ...persona,
      models: [{ chain_id: "chain-1" }, { model_id: "model-1" }, { model_id: "model-2" }],
    };
    routeFetch({
      list: [persona],
      models: MODELS,
      onPatch: (body) => {
        patched = body;
        return jsonResponse(saved);
      },
    });
    renderPage();
    await openModels(user);

    // Make the chain the FIRST choice (move it to the front), drop the last model.
    await user.click(screen.getByRole("button", { name: "Move entry 3 up" }));
    await user.click(screen.getByRole("button", { name: "Move entry 2 up" }));
    await user.click(screen.getByRole("button", { name: "Remove Mistral / Tiny" }));
    await user.click(screen.getByRole("button", { name: "Save" }));

    await waitFor(() => expect(patched).not.toBeNull());
    expect(patched).toEqual({
      models: [{ chain_id: "chain-1" }, { model_id: "model-1" }, { model_id: "model-2" }],
    });
    await waitFor(() => expect(screen.queryByText("Models for Backed")).toBeNull());

    // The row took the response: reopening shows the saved list.
    await user.click(screen.getByRole("button", { name: "Actions for Backed" }));
    await user.click(screen.getByRole("menuitem", { name: "Models" }));
    const list = await screen.findByRole("list", { name: "Models list" });
    expect(within(list).getAllByRole("listitem")).toHaveLength(3);
    expect(screen.getByLabelText("Entry 1 chain")).toBeInTheDocument();
    expect(screen.getByLabelText("Entry 3 model")).toHaveValue("model-2");
  });

  it("Save PATCHes only the Answer check list when only it changed, and [] turns it off", async () => {
    const user = userEvent.setup();
    const patches: Record<string, unknown>[] = [];
    const checked = { ...persona, check_models: [{ model_id: "model-2" }] };
    routeFetch({
      list: [checked],
      models: MODELS,
      onPatch: (body) => {
        patches.push(body);
        return jsonResponse({ ...checked, check_models: body.check_models });
      },
    });
    renderPage();
    await openModels(user);

    const check = within(screen.getByRole("group", { name: "Answer check setting" }));
    await waitFor(() => expect(check.getByLabelText("Entry 1 model")).toHaveValue("model-2"));
    await user.click(check.getByRole("button", { name: /^Remove / }));
    await user.click(screen.getByRole("button", { name: "Save" }));

    await waitFor(() => expect(patches).toHaveLength(1));
    // Only the changed list: the persona's own models are not re-sent.
    expect(patches[0]).toEqual({ check_models: [] });
  });

  it("shows a refusal of the Answer check list at that setting only", async () => {
    const user = userEvent.setup();
    routeFetch({
      list: [{ ...persona, check_models: [{ model_id: "model-2" }] }],
      models: MODELS,
      onPatch: () =>
        jsonResponse(
          { detail: { code: "unknown_model", setting: "check_models", message: "server" } },
          422
        ),
    });
    renderPage();
    const setting = await openModels(user);
    await user.click(screen.getByRole("button", { name: "Save" }));

    const check = screen.getByRole("group", { name: "Answer check setting" });
    expect(await within(check).findByRole("alert")).toHaveTextContent(/no longer exists/);
    expect(within(setting).queryByRole("alert")).toBeNull();
  });

  it("shows a 422 model-setting refusal inline at the setting, panel open", async () => {
    const user = userEvent.setup();
    routeFetch({
      list: [persona],
      models: MODELS,
      onPatch: () =>
        jsonResponse(
          {
            detail: { code: "duplicate_model", setting: "models", message: "server wording" },
          },
          422
        ),
    });
    renderPage();
    const setting = await openModels(user);
    await user.click(screen.getByRole("button", { name: "Save" }));

    expect(await within(setting).findByRole("alert")).toHaveTextContent(
      "A model may appear only once in a list."
    );
    // Worded by its code, never with the server's sentence.
    expect(screen.queryByText("server wording")).toBeNull();
    expect(screen.getByText("Models for Backed")).toBeInTheDocument();
  });

  it("shows an empty_list refusal (a list of only empty chains) inline, by code, panel open", async () => {
    const user = userEvent.setup();
    routeFetch({
      list: [persona],
      models: MODELS,
      onPatch: () =>
        jsonResponse(
          {
            detail: { code: "empty_list", setting: "models", message: "the chains hold none" },
          },
          422
        ),
    });
    renderPage();
    const setting = await openModels(user);
    await user.click(screen.getByRole("button", { name: "Save" }));

    expect(await within(setting).findByRole("alert")).toHaveTextContent(
      "This setting needs at least one model."
    );
    // Worded by its code, never with the server's sentence.
    expect(screen.queryByText("the chains hold none")).toBeNull();
    expect(screen.getByText("Models for Backed")).toBeInTheDocument();
  });

  it("Escape is a no-op once the setting is changed — Cancel discards and closes", async () => {
    const user = userEvent.setup();
    const patches: unknown[] = [];
    routeFetch({
      list: [persona],
      models: MODELS,
      onPatch: (body) => {
        patches.push(body);
        return jsonResponse(persona);
      },
    });
    renderPage();
    const setting = await openModels(user);
    const first = within(setting).getByLabelText("Entry 1 model");
    await waitFor(() => expect(first).toHaveValue("model-1"));
    // A changed first choice (focus stays in the panel, where Escape is heard).
    await user.click(within(setting).getByRole("button", { name: "Remove Mistral / Tiny" }));

    await user.keyboard("{Escape}");
    expect(screen.getByText("Models for Backed")).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Cancel" }));
    expect(screen.queryByText("Models for Backed")).toBeNull();
    expect(patches).toHaveLength(0);
  });

  it("Escape closes the Models panel when nothing changed", async () => {
    const user = userEvent.setup();
    routeFetch({ list: [persona], models: MODELS });
    renderPage();
    const setting = await openModels(user);
    await waitFor(() =>
      expect(within(setting).getByLabelText("Entry 1 model")).toHaveValue("model-1")
    );

    await user.keyboard("{Escape}");
    expect(screen.queryByText("Models for Backed")).toBeNull();
  });
});

describe("PersonasPageInner — Models: tool calls per answer", () => {
  const MODELS = [{ id: "model-1", display_name: "Large" }];
  const persona = makePersonaListItem({
    name: "Limited",
    models: [{ model_id: "model-1" }],
    tool_call_hard_limit: 10,
    tool_call_soft_limit: null,
    automation_tool_call_hard_limit: 50,
    tool_failure_retry_limit: 10,
  });

  async function openModels(user: ReturnType<typeof userEvent.setup>) {
    await screen.findByText("Limited");
    await user.click(screen.getByRole("button", { name: "Actions for Limited" }));
    await user.click(screen.getByRole("menuitem", { name: "Models" }));
    return screen.findByRole("group", { name: "Tool calls per answer" });
  }

  it("shows the group with the persona's limits and the lowest-wins helper", async () => {
    const user = userEvent.setup();
    routeFetch({ list: [persona], models: MODELS });
    renderPage();
    const group = await openModels(user);

    expect(within(group).getByLabelText("Hard limit")).toHaveValue(10);
    expect(within(group).getByLabelText("Ask to continue after")).toHaveValue(null);
    expect(within(group).getByLabelText("Tool calls per automation step")).toHaveValue(50);
    expect(
      within(group).getByLabelText("Failed tool calls in a row before the answer stops")
    ).toHaveValue(10);
    expect(group).toHaveAccessibleDescription(
      "In a conversation with several personas, the lowest hard limit and the lowest “ask to continue” among them apply."
    );
    // The panel keeps its "Models" title (decision 2026-10-08).
    expect(screen.getByText("Models for Limited")).toBeInTheDocument();
  });

  it("a persona with the hard limit off shows it empty (no limit)", async () => {
    const user = userEvent.setup();
    routeFetch({
      list: [{ ...persona, tool_call_hard_limit: null, automation_tool_call_hard_limit: null }],
      models: MODELS,
    });
    renderPage();
    const group = await openModels(user);

    const hard = within(group).getByLabelText("Hard limit");
    expect(hard).toHaveValue(null);
    expect(hard).toHaveAttribute("placeholder", "No limit");
    expect(within(group).getByLabelText("Tool calls per automation step")).toHaveValue(null);
  });

  it("Save PATCHes only the limits when only they changed, and refreshes the row", async () => {
    const user = userEvent.setup();
    let patched: Record<string, unknown> | null = null;
    routeFetch({
      list: [persona],
      models: MODELS,
      onPatch: (body) => {
        patched = body;
        return jsonResponse({
          ...persona,
          tool_call_hard_limit: 12,
          tool_call_soft_limit: 4,
          automation_tool_call_hard_limit: 80,
        });
      },
    });
    renderPage();
    const group = await openModels(user);
    const hard = within(group).getByLabelText("Hard limit");
    await user.clear(hard);
    await user.type(hard, "12");
    await user.type(within(group).getByLabelText("Ask to continue after"), "4");
    const automation = within(group).getByLabelText("Tool calls per automation step");
    await user.clear(automation);
    await user.type(automation, "80");
    await user.click(screen.getByRole("button", { name: "Save" }));

    await waitFor(() => expect(patched).not.toBeNull());
    expect(patched).toEqual({
      tool_call_hard_limit: 12,
      tool_call_soft_limit: 4,
      automation_tool_call_hard_limit: 80,
      tool_failure_retry_limit: 10,
    });
    await waitFor(() => expect(screen.queryByText("Models for Limited")).toBeNull());

    // Reopening shows the saved limits.
    const reopened = await openModels(user);
    expect(within(reopened).getByLabelText("Hard limit")).toHaveValue(12);
    expect(within(reopened).getByLabelText("Ask to continue after")).toHaveValue(4);
    expect(within(reopened).getByLabelText("Tool calls per automation step")).toHaveValue(80);
  });

  it("clearing Ask to continue after sends null (never ask)", async () => {
    const user = userEvent.setup();
    let patched: Record<string, unknown> | null = null;
    routeFetch({
      list: [{ ...persona, tool_call_soft_limit: 3 }],
      models: MODELS,
      onPatch: (body) => {
        patched = body;
        return jsonResponse(persona);
      },
    });
    renderPage();
    const group = await openModels(user);
    await user.clear(within(group).getByLabelText("Ask to continue after"));
    await user.click(screen.getByRole("button", { name: "Save" }));

    await waitFor(() => expect(patched).not.toBeNull());
    expect(patched).toEqual({
      tool_call_hard_limit: 10,
      tool_call_soft_limit: null,
      automation_tool_call_hard_limit: 50,
      tool_failure_retry_limit: 10,
    });
  });

  it("clearing the hard limit and the automation limit sends null (off)", async () => {
    const user = userEvent.setup();
    let patched: Record<string, unknown> | null = null;
    routeFetch({
      list: [persona],
      models: MODELS,
      onPatch: (body) => {
        patched = body;
        return jsonResponse({
          ...persona,
          tool_call_hard_limit: null,
          automation_tool_call_hard_limit: null,
        });
      },
    });
    renderPage();
    const group = await openModels(user);
    await user.clear(within(group).getByLabelText("Hard limit"));
    await user.clear(within(group).getByLabelText("Tool calls per automation step"));
    await user.click(screen.getByRole("button", { name: "Save" }));

    await waitFor(() => expect(patched).not.toBeNull());
    expect(patched).toEqual({
      tool_call_hard_limit: null,
      tool_call_soft_limit: null,
      automation_tool_call_hard_limit: null,
      tool_failure_retry_limit: 10,
    });
  });

  it("with the hard limit empty, Ask to continue after may be any value up to 100", async () => {
    const user = userEvent.setup();
    routeFetch({
      list: [{ ...persona, tool_call_hard_limit: null }],
      models: MODELS,
    });
    renderPage();
    const group = await openModels(user);
    const soft = within(group).getByLabelText("Ask to continue after");

    await user.type(soft, "100");
    expect(soft).not.toHaveAttribute("aria-invalid");
    await user.clear(soft);
    await user.type(soft, "101");
    expect(soft).toHaveAccessibleDescription(
      "Enter a whole number from 1 to 100, or leave it empty to never ask."
    );
  });

  it("validates inline as typed and does not save an invalid pair", async () => {
    const user = userEvent.setup();
    const patches: unknown[] = [];
    routeFetch({
      list: [persona],
      models: MODELS,
      onPatch: (body) => {
        patches.push(body);
        return jsonResponse(persona);
      },
    });
    renderPage();
    const group = await openModels(user);
    const hard = within(group).getByLabelText("Hard limit");
    const soft = within(group).getByLabelText("Ask to continue after");
    const automation = within(group).getByLabelText("Tool calls per automation step");

    await user.clear(hard);
    await user.type(hard, "101");
    expect(hard).toHaveAccessibleDescription(
      "Enter a whole number from 1 to 100, or leave it empty for no limit."
    );
    expect(hard).toHaveAttribute("aria-invalid", "true");

    await user.clear(automation);
    await user.type(automation, "0");
    expect(automation).toHaveAttribute("aria-invalid", "true");

    await user.clear(hard);
    await user.type(hard, "5");
    await user.type(soft, "5");
    expect(soft).toHaveAccessibleDescription("Ask after fewer tool calls than the hard limit (5).");

    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(patches).toHaveLength(0);
    expect(screen.getByText("Models for Limited")).toBeInTheDocument();

    await user.clear(soft);
    await user.type(soft, "4");
    expect(soft).not.toHaveAttribute("aria-invalid");
  });

  it("shows a 422 limit refusal inline at its field, worded by code", async () => {
    const user = userEvent.setup();
    routeFetch({
      list: [persona],
      models: MODELS,
      onPatch: () =>
        jsonResponse(
          {
            detail: {
              code: "soft_limit_not_below_hard",
              field: "tool_call_soft_limit",
              message: "server wording",
            },
          },
          422
        ),
    });
    renderPage();
    const group = await openModels(user);
    await user.type(within(group).getByLabelText("Ask to continue after"), "3");
    await user.click(screen.getByRole("button", { name: "Save" }));

    expect(
      await within(group).findByText("Ask after fewer tool calls than the hard limit.")
    ).toBeInTheDocument();
    expect(screen.queryByText("server wording")).toBeNull();
    expect(screen.getByText("Models for Limited")).toBeInTheDocument();
  });

  it("shows an automation-step limit refusal under its own input", async () => {
    const user = userEvent.setup();
    routeFetch({
      list: [persona],
      models: MODELS,
      onPatch: () =>
        jsonResponse(
          {
            detail: {
              code: "automation_limit_out_of_range",
              field: "automation_tool_call_hard_limit",
              message: "server wording",
            },
          },
          422
        ),
    });
    renderPage();
    const group = await openModels(user);
    const automation = within(group).getByLabelText("Tool calls per automation step");
    await user.clear(automation);
    await user.type(automation, "20");
    await user.click(screen.getByRole("button", { name: "Save" }));

    await waitFor(() => expect(automation).toHaveAttribute("aria-invalid", "true"));
    expect(automation).toHaveAccessibleDescription(
      "Enter a whole number from 1 to 100, or leave it empty for no limit."
    );
  });

  it("the failure limit is required, 1-100: an empty or out-of-range value blocks the save", async () => {
    const user = userEvent.setup();
    let patches = 0;
    routeFetch({
      list: [persona],
      models: MODELS,
      onPatch: () => {
        patches += 1;
        return jsonResponse(persona);
      },
    });
    renderPage();
    const group = await openModels(user);
    const failure = within(group).getByLabelText(
      "Failed tool calls in a row before the answer stops"
    );
    expect(failure).toBeRequired();

    await user.clear(failure);
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(failure).toHaveAccessibleDescription(/Enter a whole number from 1 to 100\./);
    await user.type(failure, "101");
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(failure).toHaveAttribute("aria-invalid", "true");
    expect(patches).toBe(0);
  });

  it("saves a changed failure limit and shows a server refusal under its input", async () => {
    const user = userEvent.setup();
    let patched: Record<string, unknown> | null = null;
    let refuse = true;
    routeFetch({
      list: [persona],
      models: MODELS,
      onPatch: (body) => {
        patched = body;
        return refuse
          ? jsonResponse(
              {
                detail: {
                  code: "failure_limit_out_of_range",
                  field: "tool_failure_retry_limit",
                  message: "server wording",
                },
              },
              422
            )
          : jsonResponse({ ...persona, tool_failure_retry_limit: 3 });
      },
    });
    renderPage();
    const group = await openModels(user);
    const failure = within(group).getByLabelText(
      "Failed tool calls in a row before the answer stops"
    );
    await user.clear(failure);
    await user.type(failure, "3");
    await user.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(failure).toHaveAttribute("aria-invalid", "true"));
    expect(patched).toMatchObject({ tool_failure_retry_limit: 3 });

    refuse = false;
    await user.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(screen.queryByText("Models for Limited")).toBeNull());
    const reopened = await openModels(user);
    expect(
      within(reopened).getByLabelText("Failed tool calls in a row before the answer stops")
    ).toHaveValue(3);
  });

  it("a changed limit makes the panel dirty — Escape is a no-op", async () => {
    const user = userEvent.setup();
    routeFetch({ list: [persona], models: MODELS });
    renderPage();
    const group = await openModels(user);
    await user.type(within(group).getByLabelText("Ask to continue after"), "3");

    await user.keyboard("{Escape}");
    expect(screen.getByText("Models for Limited")).toBeInTheDocument();
  });
});

describe("PersonasPageInner — Servers & tools", () => {
  it("the Servers column counts attached servers and the row menu opens the panel", async () => {
    const user = userEvent.setup();
    routeFetch({
      list: [
        makePersonaListItem({ id: "persona-1", name: "Sales Ops", server_count: 2 }),
        makePersonaListItem({ id: "persona-2", name: "Support", server_count: 0 }),
      ],
    });
    renderPage();
    await screen.findByText("Sales Ops");

    expect(screen.getByRole("columnheader", { name: "Servers" })).toBeInTheDocument();
    expect(
      document.querySelector('[data-agent-id="persona-server-count-persona-1"]')
    ).toHaveTextContent("2 servers");
    expect(
      document.querySelector('[data-agent-id="persona-server-count-persona-2"]')
    ).toHaveTextContent("no servers");

    await user.click(screen.getByRole("button", { name: "Actions for Sales Ops" }));
    const item = screen.getByRole("menuitem", { name: "Servers & tools" });
    expect(item).toHaveAttribute("data-agent-id", "persona-servers-persona-1");
    await user.click(item);

    expect(await screen.findByText("Servers & tools for Sales Ops")).toBeInTheDocument();
    expect(await screen.findByText("GitHub")).toBeInTheDocument();
  });
});

describe("PersonasPageInner — Attach skills", () => {
  it("selecting an unattached skill and confirming attaches it and reloads the list", async () => {
    const user = userEvent.setup();
    let attachedSkillId: string | null = null;
    routeFetch({
      list: [makePersonaListItem({ skill_count: 0 })],
      attachableSkills: [makeAttachableSkill({ id: "skill-1", display_name: "Prep brief" })],
      onAttachSkill: (skillId) => {
        attachedSkillId = skillId;
        return jsonResponse({ id: skillId });
      },
    });
    renderPage();
    await screen.findByText("Sales Ops");

    await user.click(screen.getByRole("button", { name: "Actions for Sales Ops" }));
    await user.click(screen.getByRole("menuitem", { name: "Attach skills" }));

    await screen.findByText("Prep brief");
    await user.click(screen.getByText("Prep brief"));

    routeFetch({
      list: [makePersonaListItem({ skill_count: 1 })],
      attachableSkills: [
        makeAttachableSkill({ id: "skill-1", display_name: "Prep brief", attached: true }),
      ],
      onAttachSkill: (skillId) => {
        attachedSkillId = skillId;
        return jsonResponse({ id: skillId });
      },
    });

    await user.click(screen.getByRole("button", { name: /Attach 1 skill/ }));

    await waitFor(() => expect(attachedSkillId).toBe("skill-1"));
    await waitFor(() => expect(screen.queryByText("Prep brief")).not.toBeInTheDocument());
  });

  it("an already-attached skill shows a Detach button that removes it without closing the panel", async () => {
    const user = userEvent.setup();
    let detachedSkillId: string | null = null;
    routeFetch({
      list: [makePersonaListItem({ skill_count: 1 })],
      attachableSkills: [
        makeAttachableSkill({ id: "skill-1", display_name: "Prep brief", attached: true }),
      ],
      onDetachSkill: (skillId) => {
        detachedSkillId = skillId;
        return new Response(null, { status: 204 });
      },
    });
    renderPage();
    await screen.findByText("Sales Ops");

    await user.click(screen.getByRole("button", { name: "Actions for Sales Ops" }));
    await user.click(screen.getByRole("menuitem", { name: "Attach skills" }));
    await screen.findByText("Prep brief");

    routeFetch({
      list: [makePersonaListItem({ skill_count: 0 })],
      attachableSkills: [
        makeAttachableSkill({ id: "skill-1", display_name: "Prep brief", attached: false }),
      ],
      onDetachSkill: (skillId) => {
        detachedSkillId = skillId;
        return new Response(null, { status: 204 });
      },
    });

    await user.click(screen.getByRole("button", { name: "Detach" }));

    await waitFor(() => expect(detachedSkillId).toBe("skill-1"));
    // Still open — a select-to-attach checkbox is now visible for the row.
    await waitFor(() => expect(screen.getByText("Prep brief")).toBeInTheDocument());
  });
});

describe("PersonasPageInner — Attach automation", () => {
  it("selecting an unattached blueprint and confirming attaches it", async () => {
    const user = userEvent.setup();
    let attached = false;
    routeFetch({
      list: [makePersonaListItem({ automation_count: 0 })],
      blueprints: [makeBlueprint({ id: "bp-1", display_name: "Daily Digest" })],
      personaAutomationIds: [],
      onAttachAutomation: () => {
        attached = true;
        return jsonResponse(makeBlueprint());
      },
    });
    renderPage();
    await screen.findByText("Sales Ops");

    await user.click(screen.getByRole("button", { name: "Actions for Sales Ops" }));
    await user.click(screen.getByRole("menuitem", { name: "Attach automation" }));

    await screen.findByText("Daily Digest");
    await user.click(screen.getByText("Daily Digest"));

    routeFetch({
      list: [makePersonaListItem({ automation_count: 1 })],
      blueprints: [makeBlueprint({ id: "bp-1", display_name: "Daily Digest" })],
      personaAutomationIds: ["bp-1"],
      onAttachAutomation: () => {
        attached = true;
        return jsonResponse(makeBlueprint());
      },
    });

    await user.click(screen.getByRole("button", { name: /Attach 1 blueprint/ }));
    await waitFor(() => expect(attached).toBe(true));
  });

  it("an already-attached blueprint shows a Detach button", async () => {
    const user = userEvent.setup();
    let detached = false;
    routeFetch({
      list: [makePersonaListItem({ automation_count: 1 })],
      blueprints: [makeBlueprint({ id: "bp-1", display_name: "Daily Digest" })],
      personaAutomationIds: ["bp-1"],
      onDetachAutomation: () => {
        detached = true;
        return new Response(null, { status: 204 });
      },
    });
    renderPage();
    await screen.findByText("Sales Ops");

    await user.click(screen.getByRole("button", { name: "Actions for Sales Ops" }));
    await user.click(screen.getByRole("menuitem", { name: "Attach automation" }));
    await screen.findByText("Daily Digest");

    routeFetch({
      list: [makePersonaListItem({ automation_count: 0 })],
      blueprints: [makeBlueprint({ id: "bp-1", display_name: "Daily Digest" })],
      personaAutomationIds: [],
      onDetachAutomation: () => {
        detached = true;
        return new Response(null, { status: 204 });
      },
    });

    await user.click(screen.getByRole("button", { name: "Detach" }));
    await waitFor(() => expect(detached).toBe(true));
  });
});

describe("PersonasPageInner — Delete", () => {
  it("stays a ConfirmModal (DeletePersonaModal) and removes the row on confirm", async () => {
    const user = userEvent.setup();
    let deleteCalled = false;
    routeFetch({
      list: [makePersonaListItem({ name: "Sales Ops" })],
      onDelete: () => {
        deleteCalled = true;
        return new Response(null, { status: 204 });
      },
    });
    renderPage();
    await screen.findByText("Sales Ops");

    await user.click(screen.getByRole("button", { name: "Actions for Sales Ops" }));
    await user.click(screen.getByRole("menuitem", { name: "Delete" }));

    const dialog = await screen.findByRole("dialog");
    await user.click(within(dialog).getByRole("button", { name: "Delete" }));

    await waitFor(() => expect(deleteCalled).toBe(true));
    await waitFor(() => expect(screen.queryByText("Sales Ops")).not.toBeInTheDocument());
  });
});

describe("PersonasPageInner — no private personas, and the enabled flag", () => {
  const shared = makePersonaListItem({ id: "persona-1", name: "Sales Ops" });

  it("has no private-persona affordance: one plain list request, no filter, no Owner column", async () => {
    routeFetch({ list: [shared] });
    renderPage();
    await screen.findByText("Sales Ops");

    const listRequests = fetchStub.mock.calls
      .map(([u, i]) => [u, (i as RequestInit | undefined)?.method ?? "GET"] as const)
      .filter(
        ([u, m]) => typeof u === "string" && m === "GET" && /\/api\/admin\/personas(\?|$)/.test(u)
      )
      .map(([u]) => u as string);
    expect(listRequests.length).toBeGreaterThan(0);
    expect(listRequests.every((u) => !u.includes("?"))).toBe(true);
    expect(screen.queryByLabelText("Show private personas")).toBeNull();
    expect(screen.queryByRole("columnheader", { name: "Owner" })).toBeNull();
  });

  it("the Edit panel's Enabled toggle PATCHes {enabled: false} and the row shows Disabled", async () => {
    const user = userEvent.setup();
    let patched: Record<string, unknown> | null = null;
    routeFetch({
      list: [shared],
      onPatch: (body) => {
        patched = body;
        return jsonResponse({ ...shared, enabled: false });
      },
    });
    renderPage();
    await screen.findByText("Sales Ops");
    expect(screen.queryByTestId("persona-disabled-persona-1")).toBeNull();

    await user.click(screen.getByRole("button", { name: "Actions for Sales Ops" }));
    await user.click(screen.getByRole("menuitem", { name: "Edit" }));
    const toggle = await screen.findByRole("switch");
    expect(toggle).toHaveAttribute("aria-checked", "true");
    await user.click(toggle);
    await user.click(screen.getByRole("button", { name: "Save" }));

    await waitFor(() => expect(patched).not.toBeNull());
    expect(patched).toMatchObject({ enabled: false });
    expect(await screen.findByTestId("persona-disabled-persona-1")).toHaveTextContent("Disabled");
  });

  it("carries no backing-group notion anywhere on the page", async () => {
    routeFetch({ list: [shared] });
    renderPage();
    await screen.findByText("Sales Ops");
    expect(screen.queryByText(/skill group/i)).toBeNull();
    expect(screen.queryByText(/backing group/i)).toBeNull();
  });
});
