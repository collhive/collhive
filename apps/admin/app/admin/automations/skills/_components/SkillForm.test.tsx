/**
 * Sociable tests for SkillForm — the rewrite: a skill's
 * declared tool set is now edited as a checklist grouped by server
 * (`SkillToolsChecklist`), `expects` is a plain field, and classification
 * is read-only (no override control — see `declaredTools.ts`).
 *
 * The old "multi-tool skill save is blocked" guard is GONE —
 * multi-tool save is now the whole point of this editor. These tests prove
 * the replacement end to end, through the component's own save path:
 *   - a multi-tool, multi-server skill loads with every declared tool
 *     checked, grouped correctly by server, each row's section header
 *     showing the server's display name;
 *   - a fresh (never-before-declared) tool ALWAYS sends an EXPLICIT
 *     `mutating: null` on save — never an omitted key (omitting would
 *     freeze whatever the backend infers onto the row forever, instead of
 *     resolving live every dispatch like every other never-overridden
 *     tool);
 *   - unchecking then RE-checking the SAME tool restores its ORIGINAL
 *     override, not a fresh `null` — proven directly, and via the
 *     equivalent remove-section-then-re-add path;
 *   - saving an untouched pre-existing declaration resends its `mutating`
 *     override EXPLICITLY, so it survives the whole-set replace — proven
 *     by an edit that only touches an unrelated field (display name);
 *   - unchecking a declared tool (and leaving it unchecked) drops it from
 *     the saved set;
 *   - the per-tool row label uses the RESOLVED (override ?? inferred)
 *     value, proven with DISAGREEING declared/inferred fixtures so the
 *     override-wins branch is actually exercised, not just consistent
 *     with an inferred value that happens to match;
 *   - the "Effective classification" line derives from those SAME
 *     resolved values, not raw stored overrides — an unclassified
 *     declaration that resolves read-only via inference reads "read-only",
 *     not "mutating";
 *   - the restorations: a manually-typed tool name, a declared tool
 *     missing from the fetched manifest, and the "View in API Wrapper"
 *     link.
 *
 * External seams mocked: fetch (URL-routed) + next/navigation (a stable
 * router reference — see BulkAddTools.test.tsx's established pattern, and
 * the SkillForm.tsx module comment on useClient()'s router dependency).
 */

import { existsSync } from "node:fs";
import { join } from "node:path";
import type { BackendSchemasSkillsSkillResponse, DeclaredTool, ToolOut } from "@collhive/types";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import type { ReactNode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AuthProvider } from "@/lib/auth";
import { SkillForm } from "./SkillForm";

const fetchStub = vi.hoisted(() => {
  const stub = vi.fn();
  vi.stubGlobal("fetch", stub);
  return stub;
});

const mockRouter = { push: vi.fn() };
vi.mock("next/navigation", () => ({
  useRouter: vi.fn(() => mockRouter),
}));

process.env.NEXT_PUBLIC_API_URL = "http://localhost:8000";

function jsonResponse(data: unknown): Response {
  return new Response(JSON.stringify(data), {
    status: 200,
    headers: { "Content-Type": "application/json" },
  });
}

function makeDeclaredTool(
  mcp_server_id: string,
  mcp_tool: string,
  mutating: boolean | null = null,
  id = `${mcp_server_id}-${mcp_tool}`
): DeclaredTool {
  return { id, mcp_server_id, mcp_tool, mutating };
}

function makeSkill(tools: DeclaredTool[]): BackendSchemasSkillsSkillResponse {
  return {
    id: "skill-1",
    name: "process-invoice",
    display_name: "Process Invoice",
    description: null,
    expects: null,
    models: [],
    subagent_model_updated_at: null,
    instructions: "",
    tools,
    created_at: "2026-08-01T00:00:00Z",
  };
}

function makeTool(name: string, mutating: boolean | null = null): ToolOut {
  return { name, description: null, input_schema: null, mutating };
}

const SERVER_A = "srv-a";
const SERVER_B = "srv-b";
// The section header is the server's display name (no slug).
const SERVER_A_NAME = "Google Calendar";
const SERVER_B_NAME = "Accounting API";
const WRAPPER_ID = "wrapper-b";

function Wrapper({ children }: { children: ReactNode }) {
  return <AuthProvider>{children}</AuthProvider>;
}

// Server A's `freebusy.query` is inferred MUTATING (true) here — deliberately
// DISAGREEING with the `false` override several tests below declare on it,
// so a test asserting "read-only" on that row can only pass if the
// override-wins branch of resolveClassification is intact (the old same-value fixtures could not distinguish
// override-wins from falling straight through to the inferred value).
function installFetchRouting() {
  fetchStub.mockImplementation((url: string, init?: RequestInit) => {
    if (new RegExp(`/api/admin/tools/mcp-servers/${SERVER_A}/tools$`).test(url)) {
      return Promise.resolve(
        jsonResponse([makeTool("freebusy.query", true), makeTool("events.insert", true)])
      );
    }
    if (new RegExp(`/api/admin/tools/mcp-servers/${SERVER_B}/tools$`).test(url)) {
      return Promise.resolve(jsonResponse([makeTool("invoices.list", false)]));
    }
    if (new RegExp(`/api/admin/tools/mcp-servers/${SERVER_A}$`).test(url)) {
      return Promise.resolve(
        jsonResponse({
          id: SERVER_A,
          display_name: "Google Calendar",
          kind: "native_mcp",
        })
      );
    }
    if (new RegExp(`/api/admin/tools/mcp-servers/${SERVER_B}$`).test(url)) {
      return Promise.resolve(
        jsonResponse({
          id: SERVER_B,
          display_name: "Accounting API",
          kind: "wrapper",
        })
      );
    }
    if (/\/api\/admin\/tools\/mcp-servers$/.test(url)) {
      return Promise.resolve(
        jsonResponse([
          {
            id: SERVER_A,
            display_name: "Google Calendar",
            kind: "native_mcp",
          },
          { id: SERVER_B, display_name: "Accounting API", kind: "wrapper" },
        ])
      );
    }
    if (/\/api\/admin\/tools\/api-wrappers$/.test(url)) {
      return Promise.resolve(
        jsonResponse([{ id: WRAPPER_ID, mcp_server_id: SERVER_B, display_name: "Accounting" }])
      );
    }
    if (/\/api\/admin\/skills$/.test(url) && init?.method === "POST") {
      const body = JSON.parse(init.body as string);
      return Promise.resolve(
        jsonResponse(
          makeSkill(
            body.tools.map(
              (
                t: { mcp_server_id: string; mcp_tool: string; mutating?: boolean | null },
                i: number
              ) => makeDeclaredTool(t.mcp_server_id, t.mcp_tool, t.mutating ?? null, `new-${i}`)
            )
          )
        )
      );
    }
    if (/\/api\/admin\/skills\/draft-description$/.test(url) && init?.method === "POST") {
      return Promise.resolve(jsonResponse({ description: "AI-drafted description" }));
    }
    if (/\/api\/admin\/skills\/skill-1$/.test(url) && init?.method === "PATCH") {
      const body = JSON.parse(init.body as string);
      return Promise.resolve(
        jsonResponse({
          ...makeSkill(
            body.tools.map(
              (t: { mcp_server_id: string; mcp_tool: string; mutating?: boolean | null }) =>
                makeDeclaredTool(t.mcp_server_id, t.mcp_tool, t.mutating ?? null)
            )
          ),
          display_name: body.display_name,
        })
      );
    }
    return Promise.resolve(jsonResponse({}));
  });
}

/** Grabs the outgoing PATCH body for skill-1, or the POST body for a create. */
function findSavedBody(
  method: "POST" | "PATCH",
  occurrence: "first" | "last" = "first"
): Record<string, unknown> {
  const matches = (
    method === "POST"
      ? (url: string, init: RequestInit | undefined) =>
          /\/api\/admin\/skills$/.test(url) && init?.method === "POST"
      : (url: string, init: RequestInit | undefined) =>
          /\/api\/admin\/skills\/skill-1$/.test(url) && init?.method === "PATCH"
  ) as (url: string, init: RequestInit | undefined) => boolean;
  const call =
    occurrence === "first"
      ? fetchStub.mock.calls.find(([url, init]) => matches(url, init))
      : fetchStub.mock.calls.findLast(([url, init]) => matches(url, init));
  expect(call).toBeTruthy();
  return JSON.parse((call as [string, RequestInit])[1].body as string);
}

beforeEach(() => {
  fetchStub.mockReset();
  mockRouter.push.mockReset();
  localStorage.clear();
  localStorage.setItem("collhive_token", "test-token");
  installFetchRouting();
});

describe("SkillForm — loading an existing multi-tool, multi-server skill", () => {
  it("groups declared tools by server (display-name header) and checks each one", async () => {
    const skill = makeSkill([
      makeDeclaredTool(SERVER_A, "freebusy.query", false),
      makeDeclaredTool(SERVER_B, "invoices.list", true),
    ]);

    render(
      <Wrapper>
        <SkillForm skill={skill} onSaved={vi.fn()} onCancel={vi.fn()} />
      </Wrapper>
    );

    expect(await screen.findByText(SERVER_A_NAME)).toBeInTheDocument();
    expect(await screen.findByText(SERVER_B_NAME)).toBeInTheDocument();

    await waitFor(() => {
      const cb = document.getElementById(
        `skill-tool-checkbox-${SERVER_A}-freebusy.query`
      ) as HTMLInputElement;
      expect(cb).toBeChecked();
    });
    await waitFor(() => {
      const cb = document.getElementById(
        `skill-tool-checkbox-${SERVER_B}-invoices.list`
      ) as HTMLInputElement;
      expect(cb).toBeChecked();
    });
  });

  it("shows the RESOLVED label — the override wins over a disagreeing inferred value", async () => {
    // freebusy.query is fetched as inferred mutating=true (see
    // installFetchRouting) but this declaration's own override is false —
    // if resolveClassification's override-wins branch were ever deleted,
    // this would show "mutating" instead.
    const skill = makeSkill([makeDeclaredTool(SERVER_A, "freebusy.query", false)]);

    render(
      <Wrapper>
        <SkillForm skill={skill} onSaved={vi.fn()} onCancel={vi.fn()} />
      </Wrapper>
    );

    await screen.findByText(SERVER_A_NAME);
    const row = document.getElementById(`skill-tool-checkbox-${SERVER_A}-freebusy.query`)
      ?.parentElement as HTMLElement;
    await waitFor(() => expect(row).toHaveTextContent("read-only"));
  });

  it("shows 'mutating' for an undeclared tool whose inferred classification is mutating", async () => {
    const skill = makeSkill([makeDeclaredTool(SERVER_A, "freebusy.query", false)]);
    render(
      <Wrapper>
        <SkillForm skill={skill} onSaved={vi.fn()} onCancel={vi.fn()} />
      </Wrapper>
    );
    await screen.findByText(SERVER_A_NAME);
    // events.insert is available on SERVER_A but not declared — inferred
    // mutating=true, no override possible for an undeclared row.
    const row = document.getElementById(`skill-tool-checkbox-${SERVER_A}-events.insert`)
      ?.parentElement as HTMLElement;
    await waitFor(() => expect(row).toHaveTextContent("mutating"));
    expect(
      document.getElementById(`skill-tool-checkbox-${SERVER_A}-events.insert`)
    ).not.toBeChecked();
  });
});

describe("SkillForm — effective classification", () => {
  it("reads 'read-only' when every declared tool's RESOLVED value is read-only", async () => {
    const skill = makeSkill([makeDeclaredTool(SERVER_A, "freebusy.query", false)]);
    render(
      <Wrapper>
        <SkillForm skill={skill} onSaved={vi.fn()} onCancel={vi.fn()} />
      </Wrapper>
    );
    await screen.findByText(SERVER_A_NAME);
    await waitFor(() =>
      expect(screen.getByText("Effective classification").parentElement).toHaveTextContent(
        "read-only"
      )
    );
  });

  it("reads 'read-only' for an unclassified (no-override) declaration that RESOLVES read-only via inference", async () => {
    // Server B's invoices.list infers read-only (false). A declaration with
    // NO override (null) must resolve to that inferred value for the
    // skill-level line, not fall back to the raw-stored-value formula that
    // would have said "mutating" here (the exact bug: the skill line
    // said refuse while dispatch would actually allow it).
    const skill = makeSkill([makeDeclaredTool(SERVER_B, "invoices.list", null)]);
    render(
      <Wrapper>
        <SkillForm skill={skill} onSaved={vi.fn()} onCancel={vi.fn()} />
      </Wrapper>
    );
    await screen.findByText(SERVER_B_NAME);
    await waitFor(() =>
      expect(screen.getByText("Effective classification").parentElement).toHaveTextContent(
        "read-only"
      )
    );
    expect(
      screen.queryByText("read-only automations will refuse this skill")
    ).not.toBeInTheDocument();
  });

  it("reads 'mutating' (fail-safe) when a declared tool resolves to genuinely unknown", async () => {
    // events.insert has no manifest annotation info baked into this
    // fixture's `mutating` field except what installFetchRouting sets
    // (true) — use a tool absent from BOTH the manifest and any override
    // (a phantom/manual declaration) so resolution is null on both sides.
    const skill = makeSkill([makeDeclaredTool(SERVER_A, "totally-unknown-tool", null)]);
    render(
      <Wrapper>
        <SkillForm skill={skill} onSaved={vi.fn()} onCancel={vi.fn()} />
      </Wrapper>
    );
    await screen.findByText(SERVER_A_NAME);
    await waitFor(() =>
      expect(screen.getByText("read-only automations will refuse this skill")).toBeInTheDocument()
    );
  });
});

describe("SkillForm — create: declaring tools across two servers", () => {
  it("sends an EXPLICIT mutating:null for brand-new declarations, across two servers, and both survive a reload", async () => {
    const onSaved = vi.fn();
    const { unmount } = render(
      <Wrapper>
        <SkillForm onSaved={onSaved} onCancel={vi.fn()} />
      </Wrapper>
    );

    fireEvent.change(screen.getByLabelText("Display name"), {
      target: { value: "Book a meeting" },
    });

    await waitFor(() =>
      expect(document.querySelector('[data-agent-id="skill-tools-add-server"]')).toBeInTheDocument()
    );
    const select = document.querySelector(
      '[data-agent-id="skill-tools-add-server"]'
    ) as HTMLSelectElement;
    fireEvent.change(select, { target: { value: SERVER_A } });
    await screen.findByText(SERVER_A_NAME);
    fireEvent.click(
      document.getElementById(`skill-tool-checkbox-${SERVER_A}-freebusy.query`) as HTMLElement
    );

    fireEvent.change(select, { target: { value: SERVER_B } });
    await screen.findByText(SERVER_B_NAME);
    fireEvent.click(
      document.getElementById(`skill-tool-checkbox-${SERVER_B}-invoices.list`) as HTMLElement
    );

    fireEvent.click(screen.getByRole("button", { name: /create/i }));
    await waitFor(() => expect(onSaved).toHaveBeenCalled());

    const body = findSavedBody("POST");
    // A skill has no group and no role-grant flag any more.
    expect(body).not.toHaveProperty("group_id");
    expect(body).not.toHaveProperty("role_grant_opt_in");
    const tools = body.tools as Array<{
      mcp_server_id: string;
      mcp_tool: string;
      mutating: unknown;
    }>;
    expect(tools).toHaveLength(2);
    // The key must be PRESENT and explicitly null — never omitted.
    for (const t of tools) {
      expect(t).toHaveProperty("mutating");
      expect(t.mutating).toBeNull();
    }
    const serverIds = tools.map((t) => t.mcp_server_id).sort();
    expect(serverIds).toEqual([SERVER_A, SERVER_B].sort());

    // "reload": unmount this instance and mount a FRESH SkillForm from the
    // server's own response — both declared tools must still be checked.
    const savedSkill = onSaved.mock.calls[0][0] as BackendSchemasSkillsSkillResponse;
    expect(savedSkill.tools).toHaveLength(2);
    unmount();

    render(
      <Wrapper>
        <SkillForm skill={savedSkill} onSaved={vi.fn()} onCancel={vi.fn()} />
      </Wrapper>
    );

    await screen.findByText(SERVER_A_NAME);
    await screen.findByText(SERVER_B_NAME);
    await waitFor(() =>
      expect(
        document.getElementById(`skill-tool-checkbox-${SERVER_A}-freebusy.query`)
      ).toBeChecked()
    );
    await waitFor(() =>
      expect(document.getElementById(`skill-tool-checkbox-${SERVER_B}-invoices.list`)).toBeChecked()
    );
  });
});

describe("SkillForm — edit: overrides survive editing", () => {
  it("resends a pre-existing declaration's explicit mutating override unchanged after an unrelated edit", async () => {
    const skill = makeSkill([makeDeclaredTool(SERVER_A, "events.insert", true)]);
    const onSaved = vi.fn();

    render(
      <Wrapper>
        <SkillForm skill={skill} onSaved={onSaved} onCancel={vi.fn()} />
      </Wrapper>
    );

    await screen.findByText(SERVER_A_NAME);
    await waitFor(() =>
      expect(document.getElementById(`skill-tool-checkbox-${SERVER_A}-events.insert`)).toBeChecked()
    );

    // Change ONLY the display name — never touch the tools checklist.
    fireEvent.change(screen.getByLabelText("Display name"), {
      target: { value: "Renamed Skill" },
    });
    fireEvent.click(screen.getByRole("button", { name: /save skill/i }));
    await waitFor(() => expect(onSaved).toHaveBeenCalled());

    const body = findSavedBody("PATCH");
    expect(body.display_name).toBe("Renamed Skill");
    expect(body.tools).toEqual([
      { mcp_server_id: SERVER_A, mcp_tool: "events.insert", mutating: true },
    ]);
  });

  it("restores the ORIGINAL override after unchecking then RE-checking the SAME tool", async () => {
    const skill = makeSkill([makeDeclaredTool(SERVER_A, "events.insert", true)]);
    const onSaved = vi.fn();

    render(
      <Wrapper>
        <SkillForm skill={skill} onSaved={onSaved} onCancel={vi.fn()} />
      </Wrapper>
    );

    await screen.findByText(SERVER_A_NAME);
    const checkbox = () =>
      document.getElementById(`skill-tool-checkbox-${SERVER_A}-events.insert`) as HTMLElement;
    await waitFor(() => expect(checkbox()).toBeChecked());

    // Uncheck, then re-check the SAME tool — before the fix this would
    // silently reset the override to null (and, on save, get re-inferred
    // and CACHED — potentially settling on a different value than
    // the admin had explicitly set).
    fireEvent.click(checkbox());
    expect(checkbox()).not.toBeChecked();
    fireEvent.click(checkbox());
    expect(checkbox()).toBeChecked();

    fireEvent.click(screen.getByRole("button", { name: /save skill/i }));
    await waitFor(() => expect(onSaved).toHaveBeenCalled());

    const body = findSavedBody("PATCH");
    expect(body.tools).toEqual([
      { mcp_server_id: SERVER_A, mcp_tool: "events.insert", mutating: true },
    ]);
  });

  it("restores the ORIGINAL override via remove-section-then-re-add", async () => {
    const skill = makeSkill([makeDeclaredTool(SERVER_A, "events.insert", true)]);
    const onSaved = vi.fn();

    render(
      <Wrapper>
        <SkillForm skill={skill} onSaved={onSaved} onCancel={vi.fn()} />
      </Wrapper>
    );

    await screen.findByText(SERVER_A_NAME);
    await waitFor(() =>
      expect(document.getElementById(`skill-tool-checkbox-${SERVER_A}-events.insert`)).toBeChecked()
    );

    fireEvent.click(screen.getByTitle(`Remove all ${SERVER_A_NAME} tools from this skill`));
    expect(screen.queryByText(SERVER_A_NAME)).not.toBeInTheDocument();

    await waitFor(() =>
      expect(document.querySelector('[data-agent-id="skill-tools-add-server"]')).toBeInTheDocument()
    );
    const select = document.querySelector(
      '[data-agent-id="skill-tools-add-server"]'
    ) as HTMLSelectElement;
    fireEvent.change(select, { target: { value: SERVER_A } });
    await screen.findByText(SERVER_A_NAME);
    fireEvent.click(
      document.getElementById(`skill-tool-checkbox-${SERVER_A}-events.insert`) as HTMLElement
    );

    fireEvent.click(screen.getByRole("button", { name: /save skill/i }));
    await waitFor(() => expect(onSaved).toHaveBeenCalled());

    const body = findSavedBody("PATCH");
    expect(body.tools).toEqual([
      { mcp_server_id: SERVER_A, mcp_tool: "events.insert", mutating: true },
    ]);
  });

  it("unchecking a declared tool (and leaving it unchecked) drops it from the saved set", async () => {
    const skill = makeSkill([
      makeDeclaredTool(SERVER_A, "freebusy.query", false),
      makeDeclaredTool(SERVER_A, "events.insert", true),
    ]);
    const onSaved = vi.fn();

    render(
      <Wrapper>
        <SkillForm skill={skill} onSaved={onSaved} onCancel={vi.fn()} />
      </Wrapper>
    );

    await screen.findByText(SERVER_A_NAME);
    await waitFor(() =>
      expect(document.getElementById(`skill-tool-checkbox-${SERVER_A}-events.insert`)).toBeChecked()
    );
    fireEvent.click(
      document.getElementById(`skill-tool-checkbox-${SERVER_A}-events.insert`) as HTMLElement
    );

    fireEvent.click(screen.getByRole("button", { name: /save skill/i }));
    await waitFor(() => expect(onSaved).toHaveBeenCalled());

    const body = findSavedBody("PATCH");
    expect(body.tools).toEqual([
      { mcp_server_id: SERVER_A, mcp_tool: "freebusy.query", mutating: false },
    ]);
  });

  it("does NOT resurrect a destroyed override after a save (post-save resync guard)", async () => {
    // The post-save resync
    // (SkillForm.tsx's setOriginalOverrides/setCheckedKeys after a
    // successful save) must REPLACE local state from the server's
    // response, not merge it with what was there before. A tool the admin
    // unchecked and saved away is genuinely gone server-side; re-declaring
    // it afterward, in the SAME open form, is a fresh declaration and must
    // send explicit null — not the override it had before it was removed.
    // A merge (or a deleted resync) would leave the OLD override sitting
    // in local state forever, resurrecting it the moment the tool is
    // re-checked.
    const skill = makeSkill([
      makeDeclaredTool(SERVER_A, "freebusy.query", false),
      makeDeclaredTool(SERVER_A, "events.insert", true),
    ]);
    const onSaved = vi.fn();

    render(
      <Wrapper>
        <SkillForm skill={skill} onSaved={onSaved} onCancel={vi.fn()} />
      </Wrapper>
    );

    await screen.findByText(SERVER_A_NAME);
    const eventsInsertCheckbox = () =>
      document.getElementById(`skill-tool-checkbox-${SERVER_A}-events.insert`) as HTMLElement;
    await waitFor(() => expect(eventsInsertCheckbox()).toBeChecked());

    // Uncheck events.insert (override=true) and save — a deliberate,
    // confirmed removal. freebusy.query stays checked so the set is never
    // empty.
    fireEvent.click(eventsInsertCheckbox());
    fireEvent.click(screen.getByRole("button", { name: /save skill/i }));
    await waitFor(() => expect(onSaved).toHaveBeenCalledTimes(1));

    const firstSave = findSavedBody("PATCH", "first");
    expect(firstSave.tools).toEqual([
      { mcp_server_id: SERVER_A, mcp_tool: "freebusy.query", mutating: false },
    ]);

    // Now, in the SAME open form, re-check events.insert — it's still
    // listed (the section's fetched tool list is untouched by the save)
    // but no longer declared, so this is a genuinely NEW declaration.
    await waitFor(() => expect(eventsInsertCheckbox()).not.toBeChecked());
    fireEvent.click(eventsInsertCheckbox());
    fireEvent.click(screen.getByRole("button", { name: /save skill/i }));
    await waitFor(() => expect(onSaved).toHaveBeenCalledTimes(2));

    const secondSave = findSavedBody("PATCH", "last");
    const reAdded = (
      secondSave.tools as Array<{ mcp_server_id: string; mcp_tool: string; mutating: unknown }>
    ).find((t) => t.mcp_tool === "events.insert");
    expect(reAdded).toBeTruthy();
    expect(reAdded?.mutating).toBeNull();
  });
});

describe("SkillForm — expects", () => {
  it("pre-fills 'expects' on edit and sends it on save", async () => {
    const skill = {
      ...makeSkill([makeDeclaredTool(SERVER_A, "freebusy.query", false)]),
      expects: "attendees and a rough time frame",
    };
    const onSaved = vi.fn();

    render(
      <Wrapper>
        <SkillForm skill={skill} onSaved={onSaved} onCancel={vi.fn()} />
      </Wrapper>
    );

    await screen.findByText(SERVER_A_NAME);
    expect(screen.getByLabelText(/Expects/)).toHaveValue("attendees and a rough time frame");

    fireEvent.click(screen.getByRole("button", { name: /save skill/i }));
    await waitFor(() => expect(onSaved).toHaveBeenCalled());

    const body = findSavedBody("PATCH");
    expect(body.expects).toBe("attendees and a rough time frame");
  });
});

describe("SkillForm — instructions; no routing description", () => {
  it("pre-fills instructions on edit and sends the edited value on save, never a routing description", async () => {
    const skill = {
      ...makeSkill([makeDeclaredTool(SERVER_A, "freebusy.query", false)]),
      instructions: "Always propose two slots.",
    };
    const onSaved = vi.fn();

    render(
      <Wrapper>
        <SkillForm skill={skill} onSaved={onSaved} onCancel={vi.fn()} />
      </Wrapper>
    );

    await screen.findByText(SERVER_A_NAME);
    const instructions = screen.getByLabelText("Instructions");
    expect(instructions).toHaveValue("Always propose two slots.");
    expect(screen.queryByLabelText("Routing description")).toBeNull();
    expect(screen.getByText(/Task only — no persona, tone or greeting/)).toBeInTheDocument();
    // The description's help says who reads it now that skills are invoked.
    expect(
      screen.getByText(/Employees read this when they pick the skill with \//)
    ).toBeInTheDocument();

    fireEvent.change(instructions, { target: { value: "  Propose three slots.  " } });
    fireEvent.click(screen.getByRole("button", { name: /save skill/i }));
    await waitFor(() => expect(onSaved).toHaveBeenCalled());

    const body = findSavedBody("PATCH");
    expect(body.instructions).toBe("Propose three slots.");
    // The backend refuses the retired field with a 422.
    expect(body).not.toHaveProperty("routing_description");
  });

  it("sends instructions on create, never a routing description", async () => {
    const onSaved = vi.fn();
    render(
      <Wrapper>
        <SkillForm onSaved={onSaved} onCancel={vi.fn()} />
      </Wrapper>
    );

    fireEvent.change(screen.getByLabelText("Display name"), {
      target: { value: "Invoice Summary" },
    });
    fireEvent.change(screen.getByLabelText("Instructions"), {
      target: { value: "Report totals in USD." },
    });

    await waitFor(() =>
      expect(document.querySelector('[data-agent-id="skill-tools-add-server"]')).toBeInTheDocument()
    );
    fireEvent.change(
      document.querySelector('[data-agent-id="skill-tools-add-server"]') as HTMLElement,
      { target: { value: SERVER_B } }
    );
    await screen.findByText(SERVER_B_NAME);
    fireEvent.click(
      document.getElementById(`skill-tool-checkbox-${SERVER_B}-invoices.list`) as HTMLElement
    );

    fireEvent.click(screen.getByRole("button", { name: /create/i }));
    await waitFor(() => expect(onSaved).toHaveBeenCalled());

    const body = findSavedBody("POST");
    expect(body).not.toHaveProperty("routing_description");
    expect(body.instructions).toBe("Report totals in USD.");
  });
});

describe("SkillForm — a skill with no tools", () => {
  it("creates a skill with no tool checked and sends an empty tool list", async () => {
    const onSaved = vi.fn();
    render(
      <Wrapper>
        <SkillForm onSaved={onSaved} onCancel={vi.fn()} />
      </Wrapper>
    );

    fireEvent.change(screen.getByLabelText("Display name"), {
      target: { value: "Tone Coach" },
    });
    fireEvent.change(screen.getByLabelText("Instructions"), {
      target: { value: "Rewrite the user's text warmly." },
    });
    expect(screen.getByTestId("skill-effective-classification").textContent).toBe("no tools");
    expect(screen.getByText(/answers from its instructions, without tool calls/)).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: /create/i }));
    await waitFor(() => expect(onSaved).toHaveBeenCalled());

    const body = findSavedBody("POST");
    expect(body.tools).toEqual([]);
    expect(body.instructions).toBe("Rewrite the user's text warmly.");
    expect(screen.queryByText(/Declare at least one tool/)).toBeNull();
  });

  it("saves an existing skill after unchecking its only tool", async () => {
    const skill = makeSkill([makeDeclaredTool(SERVER_A, "freebusy.query", false)]);
    const onSaved = vi.fn();
    render(
      <Wrapper>
        <SkillForm skill={skill} onSaved={onSaved} onCancel={vi.fn()} />
      </Wrapper>
    );

    await screen.findByText(SERVER_A_NAME);
    await waitFor(() =>
      expect(
        document.getElementById(`skill-tool-checkbox-${SERVER_A}-freebusy.query`)
      ).toBeChecked()
    );
    fireEvent.click(
      document.getElementById(`skill-tool-checkbox-${SERVER_A}-freebusy.query`) as HTMLElement
    );
    expect(screen.getByTestId("skill-effective-classification").textContent).toBe("no tools");

    fireEvent.click(screen.getByRole("button", { name: /save skill/i }));
    await waitFor(() => expect(onSaved).toHaveBeenCalled());

    expect(findSavedBody("PATCH").tools).toEqual([]);
  });
});

describe("SkillForm — no classification override control", () => {
  it("does not render a Classification select (removed)", async () => {
    const skill = makeSkill([makeDeclaredTool(SERVER_A, "freebusy.query", false)]);
    render(
      <Wrapper>
        <SkillForm skill={skill} onSaved={vi.fn()} onCancel={vi.fn()} />
      </Wrapper>
    );
    await screen.findByText(SERVER_A_NAME);
    expect(document.getElementById("form-skill-mutating")).not.toBeInTheDocument();
  });
});

describe("SkillForm — restored capabilities", () => {
  it("declares a tool by typed name that isn't in the fetched manifest, and it survives on save", async () => {
    const onSaved = vi.fn();
    render(
      <Wrapper>
        <SkillForm onSaved={onSaved} onCancel={vi.fn()} />
      </Wrapper>
    );

    fireEvent.change(screen.getByLabelText("Display name"), {
      target: { value: "Custom Tool Skill" },
    });

    await waitFor(() =>
      expect(document.querySelector('[data-agent-id="skill-tools-add-server"]')).toBeInTheDocument()
    );
    fireEvent.change(
      document.querySelector('[data-agent-id="skill-tools-add-server"]') as HTMLElement,
      {
        target: { value: SERVER_A },
      }
    );
    await screen.findByText(SERVER_A_NAME);

    const input = document.querySelector(
      `[data-agent-id="skill-tools-manual-add-input-${SERVER_A}"]`
    ) as HTMLInputElement;
    fireEvent.change(input, { target: { value: "custom.op" } });
    fireEvent.click(
      document.querySelector(
        `[data-agent-id="skill-tools-manual-add-submit-${SERVER_A}"]`
      ) as HTMLElement
    );

    expect(document.getElementById(`skill-tool-checkbox-${SERVER_A}-custom.op`)).toBeChecked();
    expect(screen.getByText("not in manifest")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: /create/i }));
    await waitFor(() => expect(onSaved).toHaveBeenCalled());

    const body = findSavedBody("POST");
    const tools = body.tools as Array<{ mcp_tool: string }>;
    expect(tools.map((t) => t.mcp_tool)).toEqual(["custom.op"]);
  });

  it("shows a declared tool absent from the current manifest, checked, and removable", async () => {
    // A second, ordinary declared tool keeps the set non-empty after the
    // ghost tool is removed (SkillUpdate.tools rejects an empty array) so
    // this test can actually complete a save and inspect the payload.
    const skill = makeSkill([
      makeDeclaredTool(SERVER_A, "ghost.tool", true),
      makeDeclaredTool(SERVER_A, "freebusy.query", false),
    ]);
    const onSaved = vi.fn();

    render(
      <Wrapper>
        <SkillForm skill={skill} onSaved={onSaved} onCancel={vi.fn()} />
      </Wrapper>
    );

    await screen.findByText(SERVER_A_NAME);
    const checkbox = document.getElementById(
      `skill-tool-checkbox-${SERVER_A}-ghost.tool`
    ) as HTMLInputElement;
    await waitFor(() => expect(checkbox).toBeChecked());
    expect(screen.getByText("not in manifest")).toBeInTheDocument();

    // Uncheck to remove it.
    fireEvent.click(checkbox);
    fireEvent.click(screen.getByRole("button", { name: /save skill/i }));
    await waitFor(() => expect(onSaved).toHaveBeenCalled());

    const body = findSavedBody("PATCH");
    expect(body.tools).toEqual([
      { mcp_server_id: SERVER_A, mcp_tool: "freebusy.query", mutating: false },
    ]);
  });

  it("renders a 'View in API Wrapper' link pointing at a route that actually exists", async () => {
    const skill = makeSkill([makeDeclaredTool(SERVER_B, "invoices.list", false)]);
    render(
      <Wrapper>
        <SkillForm skill={skill} onSaved={vi.fn()} onCancel={vi.fn()} />
      </Wrapper>
    );

    await screen.findByText(SERVER_B_NAME);
    const link = await screen.findByTitle("View in API Wrapper");
    const href = link.getAttribute("href") ?? "";

    // The standalone /admin/tools/api-wrappers/{id}/edit editor is RETIRED (see
    // McpServersPageInner.test.tsx's own regression assertion that it's
    // never rendered there) — the form once carried a restored
    // link pointing at it verbatim, a 404 with no
    // not-found.tsx to land on. Assert against the REAL route tree, not
    // just a string, so a repeat can't stay green the same way.
    const pathname = href.split("?")[0];
    const routeDir = join(process.cwd(), "app", pathname.replace(/^\//, ""));
    expect(
      existsSync(join(routeDir, "page.tsx")),
      `no page.tsx at ${routeDir} (href=${href})`
    ).toBe(true);
    expect(href).not.toMatch(/^\/admin\/tools\/api-wrappers\//);
    expect(document.querySelector('a[href^="/admin/tools/api-wrappers"]')).toBeNull();
  });
});

// ── the window.confirm draft-replace guard is now a
// ConfirmModal ──────────────────────────────────────────────────────────

describe("SkillForm — 'Draft with AI' replace guard is a ConfirmModal, not window.confirm", () => {
  it("asks via ConfirmModal when a description already exists, and applies the draft on Confirm", async () => {
    const skill = makeSkill([makeDeclaredTool(SERVER_A, "freebusy.query", false)]);
    render(
      <Wrapper>
        <SkillForm
          skill={{ ...skill, description: "An existing description" }}
          onSaved={vi.fn()}
          onCancel={vi.fn()}
        />
      </Wrapper>
    );

    const draftButton = await screen.findByRole("button", { name: /Draft with AI/i });
    fireEvent.click(draftButton);

    expect(await screen.findByText("Replace description?")).toBeTruthy();
    expect(screen.getByText("Replace the current description with the AI draft?")).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: "Replace" }));

    await waitFor(() => expect(screen.queryByText("Replace description?")).toBeNull());
    await waitFor(() =>
      expect(screen.getByLabelText(/What this skill does/i)).toHaveValue("AI-drafted description")
    );
  });

  it("drafts straight away with no confirm when there is no existing description", async () => {
    const skill = makeSkill([makeDeclaredTool(SERVER_A, "freebusy.query", false)]);
    render(
      <Wrapper>
        <SkillForm skill={{ ...skill, description: null }} onSaved={vi.fn()} onCancel={vi.fn()} />
      </Wrapper>
    );

    const draftButton = await screen.findByRole("button", { name: /Draft with AI/i });
    fireEvent.click(draftButton);

    expect(screen.queryByText("Replace description?")).toBeNull();
    await waitFor(() =>
      expect(screen.getByLabelText(/What this skill does/i)).toHaveValue("AI-drafted description")
    );
  });

  it("Cancel on the confirm leaves the original description untouched", async () => {
    const skill = makeSkill([makeDeclaredTool(SERVER_A, "freebusy.query", false)]);
    render(
      <Wrapper>
        <SkillForm
          skill={{ ...skill, description: "An existing description" }}
          onSaved={vi.fn()}
          onCancel={vi.fn()}
        />
      </Wrapper>
    );

    fireEvent.click(await screen.findByRole("button", { name: /Draft with AI/i }));
    const dialog = (await screen.findByText("Replace description?")).closest(
      '[role="dialog"]'
    ) as HTMLElement;
    fireEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));

    expect(screen.queryByText("Replace description?")).toBeNull();
    expect(screen.getByLabelText(/What this skill does/i)).toHaveValue("An existing description");
  });
});

describe("SkillForm — the model override is one ModelSetting", () => {
  function renderEdit(overrides: Partial<BackendSchemasSkillsSkillResponse>) {
    const skill = {
      ...makeSkill([makeDeclaredTool(SERVER_A, "freebusy.query", false)]),
      ...overrides,
    };
    const onSaved = vi.fn();
    render(
      <Wrapper>
        <SkillForm skill={skill} onSaved={onSaved} onCancel={vi.fn()} />
      </Wrapper>
    );
    return onSaved;
  }

  it("sends the whole models list, in order — the chain moved to first", async () => {
    const onSaved = renderEdit({
      models: [{ model_id: "model-1" }, { model_id: "model-2" }, { chain_id: "chain-1" }],
    });
    await screen.findByRole("list", { name: "Override Models list" });
    fireEvent.click(screen.getByRole("button", { name: "Move entry 3 up" }));
    fireEvent.click(screen.getByRole("button", { name: "Move entry 2 up" }));
    fireEvent.click(screen.getByRole("button", { name: /save skill/i }));
    await waitFor(() => expect(onSaved).toHaveBeenCalled());

    const body = findSavedBody("PATCH");
    expect(body.models).toEqual([
      { chain_id: "chain-1" },
      { model_id: "model-1" },
      { model_id: "model-2" },
    ]);
    for (const retired of ["subagent_model_id", "subagent_backups"]) {
      expect(body).not.toHaveProperty(retired);
    }
  });

  it("sends no models when the override is untouched", async () => {
    const onSaved = renderEdit({ models: [{ model_id: "model-1" }, { model_id: "model-2" }] });
    await screen.findByRole("list", { name: "Override Models list" });
    fireEvent.click(screen.getByRole("button", { name: /save skill/i }));
    await waitFor(() => expect(onSaved).toHaveBeenCalled());

    expect(findSavedBody("PATCH")).not.toHaveProperty("models");
  });

  it("clearing the override sends an empty list (the skill then uses its persona's models)", async () => {
    const onSaved = renderEdit({ models: [{ model_id: "model-1" }] });
    await screen.findByRole("list", { name: "Override Models list" });
    const group = screen.getByRole("group", { name: "Override Models setting" });
    fireEvent.click(within(group).getByRole("button", { name: "Remove entry 1" }));
    expect(
      screen.getByText("No override — this skill runs on its persona's models.")
    ).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: /save skill/i }));
    await waitFor(() => expect(onSaved).toHaveBeenCalled());

    expect(findSavedBody("PATCH").models).toEqual([]);
  });

  it("shows a 422 model-setting refusal inline at the override", async () => {
    const base = fetchStub.getMockImplementation();
    fetchStub.mockImplementation((url: string, init?: RequestInit) =>
      /\/api\/admin\/skills\/skill-1$/.test(url) && init?.method === "PATCH"
        ? Promise.resolve(
            new Response(
              JSON.stringify({
                detail: {
                  code: "unknown_model",
                  setting: "models",
                  message: "server wording",
                },
              }),
              { status: 422, headers: { "Content-Type": "application/json" } }
            )
          )
        : base?.(url, init)
    );
    const onSaved = renderEdit({ models: [{ model_id: "model-1" }, { model_id: "model-2" }] });
    await screen.findByRole("list", { name: "Override Models list" });
    fireEvent.click(
      within(screen.getByRole("group", { name: "Override Models setting" })).getByRole("button", {
        name: "Remove entry 2",
      })
    );
    fireEvent.click(screen.getByRole("button", { name: /save skill/i }));

    const setting = screen.getByRole("group", { name: "Override Models setting" });
    expect(await within(setting).findByRole("alert")).toHaveTextContent(
      "A chosen model no longer exists — reload the page and pick again."
    );
    expect(onSaved).not.toHaveBeenCalled();
  });
});
