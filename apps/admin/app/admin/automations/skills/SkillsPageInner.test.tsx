/**
 * Sociable tests for SkillsPageInner — the flat skill library (skill
 * groups are gone).
 *
 * External seams mocked (and ONLY these):
 *   - fetch            — outbound HTTP boundary (URL-routed)
 *   - next/navigation  — router/searchParams seam unavailable in jsdom
 *
 * Behaviour verified: empty state; hide/show panel; agent-navigation
 * reload; every row names the personas offering the skill ("No
 * persona" when none); no group UI anywhere; filter by skill or tool
 * name; the effective-classification badge (ported from the deleted
 * SkillGroupSection tests); no routing-description pill; the delete
 * confirm; New skill / Bulk add open their panels.
 */

import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AGENT_NAVIGATE_EVENT } from "@/lib/agentEvents";
import { AuthProvider } from "@/lib/auth";
import { SkillsPageInner } from "./SkillsPageInner";

const fetchStub = vi.hoisted(() => {
  const stub = vi.fn();
  vi.stubGlobal("fetch", stub);
  return stub;
});

// Stable router/searchParams/pathname across renders — the real hooks are
// referentially stable, and useClient's memo depends on `router`, so a fresh
// object per call would churn the client and re-fetch on every render.
vi.mock("next/navigation", () => {
  const router = { push: vi.fn() };
  const searchParams = { get: vi.fn(() => null) };
  return {
    useRouter: () => router,
    useSearchParams: () => searchParams,
    usePathname: () => "/admin/automations/skills",
  };
});

process.env.NEXT_PUBLIC_API_URL = "http://localhost:8000";

function jsonResponse(data: unknown, status = 200): Response {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function Wrapper({ children }: { children: ReactNode }) {
  return <AuthProvider>{children}</AuthProvider>;
}

function renderPage() {
  localStorage.setItem("collhive_token", "test-token");
  // Route by URL: listSkills → [], listProviders → []
  fetchStub.mockImplementation((url: string) => {
    if (typeof url === "string") {
      if (url.includes("/api/admin/skills")) return Promise.resolve(jsonResponse([]));
      if (url.includes("/api/admin/providers")) return Promise.resolve(jsonResponse([]));
    }
    return Promise.resolve(jsonResponse({}));
  });
  return render(
    <Wrapper>
      <SkillsPageInner />
    </Wrapper>
  );
}

beforeEach(() => {
  // Unmount any component left over from a prior test — without this, a
  // still-mounted previous test's AGENT_NAVIGATE_EVENT listener
  // fires again on this test's dispatch, inflating fetch counts.
  cleanup();
  fetchStub.mockReset();
  localStorage.clear();
});

describe("SkillsPageInner — list", () => {
  it("shows the empty state when there are no skills", async () => {
    renderPage();
    expect(await screen.findByText(/No skills yet/i)).toBeInTheDocument();
  });

  it("shows the hide toggle for the Skills list", async () => {
    renderPage();
    await waitFor(() =>
      expect(screen.getByRole("button", { name: /hide skills list/i })).toBeInTheDocument()
    );
  });
});

describe("SkillsPageInner — hide/show list panel", () => {
  it("collapses and restores the skills list panel", async () => {
    renderPage();

    // Wait for the panel header to appear.
    await waitFor(() =>
      expect(screen.getByRole("button", { name: /hide skills list/i })).toBeInTheDocument()
    );

    // fireEvent auto-wraps in act for synchronous state updates — no async act needed.
    fireEvent.click(screen.getByRole("button", { name: /hide skills list/i }));

    // Collapsed: the panel title is gone; the Show button is present.
    expect(screen.queryByText("Skills")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: /show skills list/i })).toHaveAttribute(
      "aria-expanded",
      "false"
    );

    fireEvent.click(screen.getByRole("button", { name: /show skills list/i }));

    // Restored: panel title is back.
    expect(screen.getByText("Skills")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /hide skills list/i })).toBeInTheDocument();
  });
});

// ── Agent navigation refresh ─────────────────────────────────────

function skillsGetCount(): number {
  return fetchStub.mock.calls.filter(
    ([url, init]) =>
      typeof url === "string" &&
      url.includes("/api/admin/skills") &&
      ((init as RequestInit | undefined)?.method ?? "GET").toUpperCase() === "GET"
  ).length;
}

function routeSkillsFetch(skills: unknown[]) {
  fetchStub.mockImplementation((url: string) => {
    if (typeof url === "string") {
      if (url.includes("/api/admin/skills")) return Promise.resolve(jsonResponse(skills));
      if (url.includes("/api/admin/providers")) return Promise.resolve(jsonResponse([]));
    }
    return Promise.resolve(jsonResponse({}));
  });
}

describe("SkillsPageInner — agent navigation refresh", () => {
  it("reloads the skill list when the assistant navigates to this route", async () => {
    renderPage();
    await screen.findByText(/No skills yet/i);
    const before = skillsGetCount();

    routeSkillsFetch([makeSkill({ display_name: "Freshly Added Skill" })]);
    act(() => {
      window.dispatchEvent(
        new CustomEvent(AGENT_NAVIGATE_EVENT, { detail: { route: "/admin/automations/skills" } })
      );
    });

    expect(await screen.findByText("Freshly Added Skill")).toBeTruthy();
    expect(skillsGetCount()).toBeGreaterThan(before);
  });

  it("ignores a navigation to a different route", async () => {
    renderPage();
    await screen.findByText(/No skills yet/i);
    const before = skillsGetCount();

    routeSkillsFetch([makeSkill({ display_name: "Freshly Added Skill" })]);
    act(() => {
      window.dispatchEvent(
        new CustomEvent(AGENT_NAVIGATE_EVENT, { detail: { route: "/admin/automations/blocks" } })
      );
    });

    await new Promise((r) => setTimeout(r, 20));
    expect(skillsGetCount()).toBe(before);
    expect(screen.queryByText("Freshly Added Skill")).toBeNull();
  });
});

// Mutating classification lives on the declared tool row.
function makeSkill(
  overrides: Record<string, unknown> & { mutating?: boolean | null } = {}
): Record<string, unknown> {
  const { mutating = null, ...rest } = overrides;
  const id = (rest.id as string | undefined) ?? "skill-1";
  return {
    id,
    name: id,
    display_name: "Book a meeting",
    description: "Books a meeting",
    expects: null,
    models: [],
    subagent_model_updated_at: null,
    instructions: "",
    tools: [{ id: `${id}-tool-1`, mcp_server_id: "mcp-server-1", mcp_tool: id, mutating }],
    personas: [],
    created_at: "2026-01-01T00:00:00Z",
    ...rest,
  };
}

function renderPageWith(opts: {
  skills?: Record<string, unknown>[];
  onSkillDelete?: () => Response;
}) {
  const { skills = [] } = opts;
  localStorage.setItem("collhive_token", "test-token");
  fetchStub.mockImplementation((url: string, init?: RequestInit) => {
    const method = (init?.method ?? "GET").toUpperCase();
    if (typeof url === "string") {
      if (url.includes("/api/admin/skills")) {
        if (method === "DELETE")
          return Promise.resolve(
            opts.onSkillDelete ? opts.onSkillDelete() : new Response(null, { status: 204 })
          );
        return Promise.resolve(jsonResponse(skills));
      }
      if (/\/api\/admin\/providers\/[^/?]+\/models/.test(url)) {
        return Promise.resolve(
          jsonResponse([{ id: "model-1", display_name: "GPT-4", enabled: true }])
        );
      }
      if (url.includes("/api/admin/providers")) {
        return Promise.resolve(jsonResponse([{ id: "provider-1", name: "OpenAI" }]));
      }
      if (url.includes("/api/admin/tools/mcp-servers")) return Promise.resolve(jsonResponse([]));
      if (url.includes("/api/admin/tools/api-wrappers")) return Promise.resolve(jsonResponse([]));
    }
    return Promise.resolve(jsonResponse([]));
  });
  return render(
    <Wrapper>
      <SkillsPageInner />
    </Wrapper>
  );
}

function headerButton(agentId: string): HTMLElement {
  const el = document.querySelector<HTMLElement>(`[data-agent-id="${agentId}"]`);
  if (!el) throw new Error(`no ${agentId}`);
  return el;
}

describe("SkillsPageInner — a flat library with no skill groups", () => {
  it("names the personas offering each skill, and 'No persona' when none does", async () => {
    renderPageWith({
      skills: [
        makeSkill({
          id: "skill-a",
          display_name: "Book a meeting",
          personas: [
            { id: "p-1", name: "Finance" },
            { id: "p-2", name: "Sales" },
          ],
        }),
        makeSkill({ id: "skill-b", display_name: "Orphan skill", personas: [] }),
      ],
    });
    await screen.findByText("Book a meeting");

    expect(screen.getByTestId("skill-personas-skill-a").textContent).toBe("Finance · Sales");
    const orphan = screen.getByTestId("skill-personas-skill-b");
    expect(orphan.textContent).toBe("No persona");
    expect(orphan.getAttribute("title")).toMatch(/nobody can use it until a persona attaches it/i);
  });

  it("shows no group UI anywhere and requests no skill-groups endpoint", async () => {
    renderPageWith({ skills: [makeSkill()] });
    await screen.findByText("Book a meeting");

    expect(screen.queryByText(/group/i)).toBeNull();
    expect(screen.queryByRole("button", { name: /expand group/i })).toBeNull();
    expect(
      fetchStub.mock.calls.some(([u]) => typeof u === "string" && u.includes("skill-groups"))
    ).toBe(false);
    // The two header actions replace the old per-group ones.
    expect(headerButton("btn-create-skill").textContent).toMatch(/new skill/i);
    expect(headerButton("btn-bulk-add-skills").textContent).toMatch(/bulk add/i);
  });

  it("New skill opens the skill editor with no group field", async () => {
    const { default: userEvent } = await import("@testing-library/user-event");
    renderPageWith({ skills: [makeSkill()] });
    await screen.findByText("Book a meeting");

    await userEvent.click(headerButton("btn-create-skill"));
    expect(await screen.findByRole("heading", { name: "New Skill" })).toBeTruthy();
    expect(screen.queryByText(/role-grant/i)).toBeNull();
  });

  it("Bulk add opens the bulk panel for the whole library", async () => {
    const { default: userEvent } = await import("@testing-library/user-event");
    renderPageWith({ skills: [makeSkill()] });
    await screen.findByText("Book a meeting");

    await userEvent.click(headerButton("btn-bulk-add-skills"));
    expect(await screen.findByText("Bulk add tools as skills")).toBeTruthy();
  });
});

describe("SkillsPageInner — filter by skill or tool", () => {
  const skills = [
    makeSkill({ id: "skill-a", display_name: "Book a meeting" }),
    makeSkill({
      id: "skill-b",
      display_name: "Send invoice",
      tools: [{ id: "t", mcp_server_id: "srv", mcp_tool: "create_order", mutating: null }],
    }),
  ];

  it("filters by display name", async () => {
    renderPageWith({ skills });
    await screen.findByText("Book a meeting");
    fireEvent.change(screen.getByPlaceholderText(/filter by skill or tool/i), {
      target: { value: "meeting" },
    });
    expect(screen.getByText("Book a meeting")).toBeTruthy();
    expect(screen.queryByText("Send invoice")).toBeNull();
  });

  it("filters by a declared tool's mcp_tool name", async () => {
    renderPageWith({ skills });
    await screen.findByText("Book a meeting");
    fireEvent.change(screen.getByPlaceholderText(/filter by skill or tool/i), {
      target: { value: "create_order" },
    });
    expect(screen.getByText("Send invoice")).toBeTruthy();
    expect(screen.queryByText("Book a meeting")).toBeNull();
  });

  it("shows 'No matching skills' when the filter matches nothing", async () => {
    renderPageWith({ skills });
    await screen.findByText("Book a meeting");
    fireEvent.change(screen.getByPlaceholderText(/filter by skill or tool/i), {
      target: { value: "zzz" },
    });
    expect(screen.getByText(/No matching skills/i)).toBeTruthy();
  });
});

describe("SkillsPageInner — row badges (ported from SkillGroupSection)", () => {
  it("shows the effective classification: read-only only when every tool is explicitly false", async () => {
    renderPageWith({
      skills: [
        makeSkill({ id: "skill-ro", display_name: "Read only", mutating: false }),
        makeSkill({ id: "skill-w", display_name: "Writes", mutating: true }),
        makeSkill({ id: "skill-u", display_name: "Unclassified", mutating: null }),
      ],
    });
    await screen.findByText("Read only");
    expect(screen.getAllByText("read-only")).toHaveLength(1);
    expect(screen.getAllByText("writes")).toHaveLength(2);
  });

  it("shows 'no tools' in place of the classification for a tool-less skill", async () => {
    renderPageWith({
      skills: [
        makeSkill({ id: "skill-talk", display_name: "Talks only", tools: [] }),
        makeSkill({ id: "skill-ro", display_name: "Read only", mutating: false }),
      ],
    });
    await screen.findByText("Talks only");
    expect(screen.getByTestId("skill-no-tools-skill-talk").textContent).toBe("no tools");
    expect(screen.queryByTestId("skill-no-tools-skill-ro")).toBeNull();
    // The tool-less row carries no classification badge of its own.
    expect(screen.getAllByText("read-only")).toHaveLength(1);
    expect(screen.queryByText("writes")).toBeNull();
  });

  it("shows no routing-description pill — the field was dropped", async () => {
    renderPageWith({
      skills: [makeSkill({ id: "skill-plain", display_name: "Plain", description: "" })],
    });
    await screen.findByText("Plain");
    expect(screen.queryByTestId("skill-no-routing-description-skill-plain")).toBeNull();
    expect(screen.queryByText("no routing description")).toBeNull();
  });
});

describe("SkillsPageInner — skill delete confirms", () => {
  it("deleting a skill opens a ConfirmModal instead of deleting immediately", async () => {
    const { default: userEvent } = await import("@testing-library/user-event");
    renderPageWith({ skills: [makeSkill()] });

    await userEvent.click(await screen.findByText("Book a meeting"));

    await userEvent.click(await screen.findByRole("button", { name: /^Delete$/i }));
    expect(await screen.findByText(/Delete skill/i)).toBeTruthy();
    expect(
      fetchStub.mock.calls.some(
        ([u, i]) =>
          typeof u === "string" &&
          u.includes("/api/admin/skills/skill-1") &&
          (i as RequestInit | undefined)?.method === "DELETE"
      )
    ).toBe(false);

    const confirmButtons = screen.getAllByRole("button", { name: /delete/i });
    await userEvent.click(confirmButtons[confirmButtons.length - 1]);
    await waitFor(() => expect(screen.queryByText("Book a meeting")).toBeNull());
  });
});
