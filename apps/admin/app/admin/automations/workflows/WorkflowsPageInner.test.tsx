/**
 * Sociable tests for WorkflowsPageInner — the admin blueprint library
 * (frontend). Covers: list rendering
 * (published/unpublished, instance count, attached personas), the
 * publish/unpublish toggle, create -> navigate to the composer, and
 * delete-409-while-instances-exist being surfaced, not swallowed.
 *
 * Cluster: WorkflowsPageInner → useClient (real) → fetch (seam).
 * External seams mocked: fetch (URL-routed), next/navigation.
 */
import type { BlueprintAdminListItem, PersonaListItem, PersonaResponse } from "@collhive/types";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ReactNode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AGENT_NAVIGATE_EVENT } from "@/lib/agentEvents";
import { AuthProvider } from "@/lib/auth";
import { WorkflowsPageInner } from "./WorkflowsPageInner";

const fetchStub = vi.hoisted(() => {
  const stub = vi.fn();
  vi.stubGlobal("fetch", stub);
  return stub;
});

const routerPush = vi.hoisted(() => vi.fn());
const router = vi.hoisted(() => ({ push: routerPush, replace: vi.fn() }));

vi.mock("next/navigation", () => ({
  useRouter: () => router,
  usePathname: () => "/admin/automations/workflows",
  useSearchParams: () => ({ get: () => null }),
}));

process.env.NEXT_PUBLIC_API_URL = "http://localhost:8000";

function jsonResponse(data: unknown, status = 200): Response {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function makeBlueprint(overrides: Partial<BlueprintAdminListItem> = {}): BlueprintAdminListItem {
  return {
    id: "bp-1",
    display_name: "Daily Digest",
    published: true,
    persona_skill_readiness: { ready: true, issues: [] },
    instance_count: 3,
    created_at: "2026-09-01T00:00:00Z",
    updated_at: "2026-09-01T00:00:00Z",
    ...overrides,
  };
}

function makePersonaListItem(overrides: Partial<PersonaListItem> = {}): PersonaListItem {
  return {
    id: "persona-1",
    name: "Sales Ops",
    description: null,
    icon_url: null,
    models: [],
    prompt: "",
    enabled: true,
    skill_count: 0,
    automation_count: 0,
    connected_user_count: 0,
    created_at: "2026-08-31T00:00:00Z",
    ...overrides,
  };
}

function makePersonaDetail(overrides: Partial<PersonaResponse> = {}): PersonaResponse {
  return {
    id: "persona-1",
    name: "Sales Ops",
    description: null,
    icon_url: null,
    models: [],
    prompt: "",
    enabled: true,
    connected_user_count: 0,
    created_at: "2026-08-31T00:00:00Z",
    updated_at: "2026-08-31T00:00:00Z",
    skills: [],
    automations: [],
    ...overrides,
  };
}

function routeFetch(opts: {
  blueprints?: BlueprintAdminListItem[];
  personas?: PersonaListItem[];
  personaDetails?: Record<string, PersonaResponse>;
  onDelete?: (id: string) => Response;
  onPatch?: (id: string, body: { display_name?: string }) => Response;
  onCreate?: () => Response;
  onPublish?: (id: string, publish: boolean) => Response;
  listFails?: boolean;
}) {
  const {
    blueprints = [],
    personas = [],
    personaDetails = {},
    onDelete,
    onPatch,
    onCreate,
    onPublish,
    listFails = false,
  } = opts;
  fetchStub.mockImplementation((url: string, init?: RequestInit) => {
    const method = (init?.method ?? "GET").toUpperCase();
    if (typeof url !== "string") return Promise.resolve(jsonResponse([]));

    if (url.endsWith("/api/admin/automation-blueprints") && method === "GET") {
      return Promise.resolve(
        listFails
          ? jsonResponse({ detail: "Internal Server Error" }, 500)
          : jsonResponse(blueprints)
      );
    }
    if (url.endsWith("/api/admin/automation-blueprints") && method === "POST") {
      return Promise.resolve(
        onCreate ? onCreate() : jsonResponse({ ...makeBlueprint(), id: "bp-new" }, 201)
      );
    }
    const publishMatch = url.match(/\/automation-blueprints\/([^/]+)\/(publish|unpublish)$/);
    if (publishMatch && method === "POST") {
      const [, id, action] = publishMatch;
      return Promise.resolve(
        onPublish
          ? onPublish(id, action === "publish")
          : jsonResponse({ ...makeBlueprint({ id }), published: action === "publish" })
      );
    }
    const patchMatch = url.match(/\/automation-blueprints\/([^/]+)$/);
    if (patchMatch && method === "PATCH") {
      const [, id] = patchMatch;
      const body = JSON.parse(String(init?.body));
      return Promise.resolve(
        onPatch ? onPatch(id, body) : jsonResponse({ ...makeBlueprint({ id }), ...body })
      );
    }
    const deleteMatch = url.match(/\/automation-blueprints\/([^/]+)$/);
    if (deleteMatch && method === "DELETE") {
      const [, id] = deleteMatch;
      return Promise.resolve(onDelete ? onDelete(id) : new Response(null, { status: 204 }));
    }
    if (url.endsWith("/api/admin/personas") && method === "GET") {
      return Promise.resolve(jsonResponse(personas));
    }
    const personaMatch = url.match(/\/api\/admin\/personas\/([^/]+)$/);
    if (personaMatch && method === "GET") {
      const [, id] = personaMatch;
      return Promise.resolve(jsonResponse(personaDetails[id] ?? makePersonaDetail({ id })));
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
      <WorkflowsPageInner />
    </Wrapper>
  );
}

beforeEach(() => {
  cleanup();
  fetchStub.mockReset();
  routerPush.mockReset();
  localStorage.clear();
});

describe("WorkflowsPageInner — list", () => {
  it("shows the empty state when there are no blueprints", async () => {
    routeFetch({ blueprints: [] });
    renderPage();
    expect(await screen.findByText(/No blueprints yet/i)).toBeInTheDocument();
  });

  // a failed list fetch used to be
  // indistinguishable from an empty catalog (`load().catch(() => {})`
  // swallowed everything) — an API outage rendered "No blueprints yet".
  it("shows a distinct error state (not the empty state) when the list fetch fails, with a working Retry", async () => {
    routeFetch({ listFails: true });
    renderPage();

    expect(await screen.findByText(/Failed to load blueprints/i)).toBeInTheDocument();
    expect(screen.queryByText(/No blueprints yet/i)).not.toBeInTheDocument();

    // Retry against a now-healthy backend recovers the real list.
    routeFetch({ blueprints: [makeBlueprint()] });
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(await screen.findByText("Daily Digest")).toBeInTheDocument();
  });

  // a failed REFRESH (e.g.
  // an agent-triggered reload after a create/save) must not blank an
  // already-loaded table — the admin would lose sight of real rows over a
  // transient failure. The stale-but-real list stays up, with an inline
  // notice, rather than being replaced by the full "Failed to load" state
  // (that state is reserved for when there's truly nothing to fall back on).
  it("a failed agent-triggered refresh keeps the already-loaded table, with an inline notice, instead of blanking it", async () => {
    routeFetch({ blueprints: [makeBlueprint()] });
    renderPage();
    expect(await screen.findByText("Daily Digest")).toBeInTheDocument();

    routeFetch({ listFails: true });
    act(() => {
      window.dispatchEvent(
        new CustomEvent(AGENT_NAVIGATE_EVENT, { detail: { route: "/admin/automations/workflows" } })
      );
    });

    // The row survives — never replaced by the full-page error state.
    expect(await screen.findByText(/Failed to refresh/i)).toBeInTheDocument();
    expect(screen.getByText("Daily Digest")).toBeInTheDocument();
    expect(screen.queryByText(/^Failed to load blueprints\.$/)).not.toBeInTheDocument();
  });

  it("renders a blueprint row with its published pill, instance count, and the bare data-agent-id", async () => {
    routeFetch({ blueprints: [makeBlueprint()] });
    renderPage();
    await screen.findByText("Daily Digest");
    expect(screen.getByText("Published")).toBeTruthy();
    expect(screen.getByText("3 instances")).toBeTruthy();
    expect(document.querySelector('[data-agent-id="bp-1"]')).toBeInTheDocument();
  });

  it("shows a Writes badge on the row of a blueprint whose steps could make changes", async () => {
    routeFetch({
      blueprints: [
        makeBlueprint({ writes: true }),
        makeBlueprint({ id: "bp-2", display_name: "Read Only", writes: false }),
      ],
    });
    renderPage();
    await screen.findByText("Daily Digest");
    expect(screen.getByTestId("blueprint-writes-badge-bp-1").textContent).toContain("Writes");
    expect(screen.queryByTestId("blueprint-writes-badge-bp-2")).toBeNull();
  });

  it("the Writes pill reads blocked while the workspace does not let automations write", async () => {
    routeFetch({ blueprints: [makeBlueprint({ writes: true, writes_blocked: true })] });
    renderPage();
    await screen.findByText("Daily Digest");
    expect(screen.getByTestId("blueprint-writes-badge-bp-1").textContent).toContain("blocked");
  });

  it("renders an Unpublished pill for an unpublished blueprint", async () => {
    routeFetch({ blueprints: [makeBlueprint({ published: false })] });
    renderPage();
    await screen.findByText("Daily Digest");
    expect(screen.getByText("Unpublished")).toBeTruthy();
  });

  it("shows attached persona names alongside a blueprint, built from personas reporting automation_count > 0", async () => {
    routeFetch({
      blueprints: [makeBlueprint()],
      personas: [makePersonaListItem({ automation_count: 1 })],
      personaDetails: {
        "persona-1": makePersonaDetail({
          automations: [
            { id: "bp-1", display_name: "Daily Digest", published: true, instance_count: 3 },
          ],
        }),
      },
    });
    renderPage();
    expect(await screen.findByText(/Sales Ops/)).toBeTruthy();
  });

  it("clicking a row navigates to its composer route", async () => {
    const user = userEvent.setup();
    routeFetch({ blueprints: [makeBlueprint()] });
    renderPage();
    await user.click(await screen.findByText("Daily Digest"));
    expect(routerPush).toHaveBeenCalledWith("/admin/automations/workflows/bp-1");
  });

  it("the row menu lists Edit, Rename, then Delete", async () => {
    const user = userEvent.setup();
    routeFetch({ blueprints: [makeBlueprint()] });
    renderPage();
    await user.click(await screen.findByRole("button", { name: /Actions for Daily Digest/i }));
    const items = screen.getAllByRole("menuitem").map((i) => i.textContent);
    expect(items).toEqual(["Edit", "Rename", "Delete"]);
    // The separator sits before Delete.
    const menu = screen.getByRole("menu");
    const order = Array.from(menu.querySelectorAll("hr, [role='menuitem']")).map((el) =>
      el.tagName === "HR" ? "|" : el.textContent
    );
    expect(order).toEqual(["Edit", "Rename", "|", "Delete"]);
  });

  it("the row menu's Edit goes to the same route as clicking the name", async () => {
    const user = userEvent.setup();
    routeFetch({ blueprints: [makeBlueprint()] });
    renderPage();
    await user.click(await screen.findByText("Daily Digest"));
    const viaName = routerPush.mock.calls.at(-1)?.[0];
    routerPush.mockReset();

    await user.click(screen.getByRole("button", { name: /Actions for Daily Digest/i }));
    await user.click(screen.getByRole("menuitem", { name: "Edit" }));
    expect(routerPush).toHaveBeenCalledTimes(1);
    expect(routerPush).toHaveBeenCalledWith(viaName);
    expect(viaName).toBe("/admin/automations/workflows/bp-1");
  });
});

describe("WorkflowsPageInner — rename", () => {
  async function openRename(user: ReturnType<typeof userEvent.setup>) {
    await user.click(await screen.findByRole("button", { name: /Actions for Daily Digest/i }));
    await user.click(screen.getByRole("menuitem", { name: "Rename" }));
    return screen.getByRole("textbox", { name: "Name" });
  }

  it("the band says who the rename reaches, and a rename PATCHes the trimmed name and updates the row", async () => {
    const user = userEvent.setup();
    const patched: Array<{ id: string; body: { display_name?: string } }> = [];
    routeFetch({
      blueprints: [makeBlueprint()],
      onPatch: (id, body) => {
        patched.push({ id, body });
        return jsonResponse({ ...makeBlueprint({ id }), ...body });
      },
    });
    renderPage();
    const input = await openRename(user);
    // An inline band, never a dialog (the admin portal has no typed-input dialogs).
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(screen.getByTestId("rename-blueprint-band").textContent).toMatch(
      /every employee who has not given it a name of their own/
    );
    // Nothing changed yet: Save is disabled.
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();

    await user.clear(input);
    await user.type(input, "  Weekly Digest  ");
    await user.click(screen.getByRole("button", { name: "Save" }));

    await waitFor(() => expect(screen.queryByTestId("rename-blueprint-band")).toBeNull());
    expect(patched).toEqual([{ id: "bp-1", body: { display_name: "Weekly Digest" } }]);
    expect(screen.getByText("Weekly Digest")).toBeTruthy();
    expect(screen.queryByText("Daily Digest")).toBeNull();
  });

  it("a refused rename keeps the band open with the server's reason and leaves the name", async () => {
    const user = userEvent.setup();
    routeFetch({
      blueprints: [makeBlueprint()],
      onPatch: () => jsonResponse({ detail: "Blueprint not found" }, 404),
    });
    renderPage();
    const input = await openRename(user);
    await user.clear(input);
    await user.type(input, "Weekly Digest");
    await user.click(screen.getByRole("button", { name: "Save" }));

    expect(await screen.findByText("Blueprint not found")).toBeTruthy();
    expect(screen.getByTestId("rename-blueprint-band")).toBeTruthy();
    await user.click(screen.getByRole("button", { name: "Cancel" }));
    expect(screen.queryByTestId("rename-blueprint-band")).toBeNull();
    expect(screen.getByText("Daily Digest")).toBeTruthy();
  });
});

describe("WorkflowsPageInner — create is a route", () => {
  it("'New blueprint' pushes /admin/automations/workflows/new instead of opening a modal", async () => {
    const user = userEvent.setup();
    routeFetch({ blueprints: [] });
    renderPage();
    await screen.findByText(/No blueprints yet/i);

    await user.click(screen.getByRole("button", { name: /New blueprint/i }));
    expect(routerPush).toHaveBeenCalledWith("/admin/automations/workflows/new");
  });
});

describe("WorkflowsPageInner — publish/unpublish", () => {
  it("clicking Unpublish calls the unpublish endpoint and flips the row's pill", async () => {
    const user = userEvent.setup();
    let unpublishCalled = false;
    routeFetch({
      blueprints: [makeBlueprint({ published: true })],
      onPublish: (id, publish) => {
        unpublishCalled = !publish;
        return jsonResponse({ ...makeBlueprint({ id, published: publish }) });
      },
    });
    renderPage();
    await screen.findByText("Daily Digest");

    await user.click(screen.getByRole("button", { name: "Unpublish" }));

    await waitFor(() => expect(screen.getByText("Unpublished")).toBeTruthy());
    expect(unpublishCalled).toBe(true);
    expect(screen.getByRole("button", { name: "Publish" })).toBeTruthy();
  });
});

describe("WorkflowsPageInner — delete (409 explained)", () => {
  it("delete succeeds and removes the row when no instance exists", async () => {
    const user = userEvent.setup();
    routeFetch({
      blueprints: [makeBlueprint({ instance_count: 0 })],
      onDelete: () => new Response(null, { status: 204 }),
    });
    renderPage();
    await screen.findByText("Daily Digest");

    await user.click(screen.getByRole("button", { name: /Actions for Daily Digest/i }));
    await user.click(screen.getByRole("menuitem", { name: "Delete" }));
    await user.click(screen.getByRole("button", { name: /^Delete$/ }));

    await waitFor(() => expect(screen.queryByText("Daily Digest")).not.toBeInTheDocument());
  });

  it("a 409 while instances exist is surfaced with the backend's own explanation, not swallowed", async () => {
    const user = userEvent.setup();
    routeFetch({
      blueprints: [makeBlueprint({ instance_count: 2 })],
      onDelete: () =>
        jsonResponse(
          { detail: "Cannot delete this blueprint: 2 user(s) currently have it enabled." },
          409
        ),
    });
    renderPage();
    await screen.findByText("Daily Digest");

    await user.click(screen.getByRole("button", { name: /Actions for Daily Digest/i }));
    await user.click(screen.getByRole("menuitem", { name: "Delete" }));
    await user.click(screen.getByRole("button", { name: /^Delete$/ }));

    expect(await screen.findByText(/2 user\(s\) currently have it enabled/)).toBeInTheDocument();
    // The row must survive the failed delete (also present behind the
    // still-open modal, which repeats the name in its own confirm copy).
    expect(screen.getAllByText("Daily Digest").length).toBeGreaterThan(0);
  });
});

describe("WorkflowsPageInner — persona skill readiness", () => {
  it("a blueprint whose persona misses a step's skill names the persona and the step, with no 'Turn on'", async () => {
    routeFetch({
      blueprints: [
        makeBlueprint({
          persona_skill_readiness: {
            ready: false,
            issues: [
              {
                persona_id: "p-fin",
                persona_name: "Finance",
                step_id: "step-2",
                step_position: 1,
                block_name: "Check invoices",
                skill_id: "sk-1",
                skill_name: "Invoice Check",
                message: "Finance does not offer Invoice Check (step 2, Check invoices)",
              },
            ],
          },
        }),
      ],
    });
    renderPage();
    await screen.findByText("Daily Digest");
    const band = screen.getByTestId("persona-skill-readiness");
    expect(band.getAttribute("data-ready")).toBe("false");
    expect(screen.getByText("Needs attention")).toBeTruthy();
    expect(
      screen.getByText("Finance does not offer Invoice Check (step 2, Check invoices)")
    ).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Turn on" })).toBeNull();
  });

  it("a ready blueprint shows no band and no 'Turn on'", async () => {
    routeFetch({
      blueprints: [makeBlueprint({ persona_skill_readiness: { ready: true, issues: [] } })],
    });
    renderPage();
    await screen.findByText("Daily Digest");
    expect(screen.queryByTestId("persona-skill-readiness")).toBeNull();
    expect(screen.queryByRole("button", { name: "Turn on" })).toBeNull();
  });
});
