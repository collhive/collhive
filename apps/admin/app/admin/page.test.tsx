/**
 * Sociable tests for the restyled Overview page (the
 * metric row's Runs today/Failed runs completed later) — the metric row
 * (real counts), the recent-activity list, quick actions, and the
 * platform-status pill.
 *
 * Cluster: OverviewPage → useClient (real) → fetch (seam).
 * External seams mocked: fetch (URL-routed), next/navigation.
 */
import type {
  AuditEventResponse,
  AutomationRunsSummary,
  BlueprintAdminListItem,
  ProviderResponse,
} from "@collhive/types";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AuthProvider } from "@/lib/auth";
import OverviewPage from "./page";

const fetchStub = vi.hoisted(() => {
  const stub = vi.fn();
  vi.stubGlobal("fetch", stub);
  return stub;
});

const router = vi.hoisted(() => ({ push: vi.fn() }));
vi.mock("next/navigation", () => ({
  useRouter: () => router,
  usePathname: () => "/admin",
}));

process.env.NEXT_PUBLIC_API_URL = "http://localhost:8000";

function jsonResponse(data: unknown, status = 200): Response {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function makeRunsSummary(
  overrides: Partial<AutomationRunsSummary["today"]> = {}
): AutomationRunsSummary {
  const zeroCounts = {
    total: 0,
    failed: 0,
    running: 0,
    success: 0,
    error: 0,
    rbac_denied: 0,
    policy_blocked: 0,
    autonomy_denied: 0,
    clarification: 0,
    paused_reconsent: 0,
  };
  return {
    today: { ...zeroCounts, ...overrides },
    last_7_days: { ...zeroCounts, ...overrides },
  };
}

function makeBlueprint(overrides: Partial<BlueprintAdminListItem> = {}): BlueprintAdminListItem {
  return {
    id: "bp-1",
    display_name: "Daily Digest",
    published: true,
    instance_count: 3,
    enabled_instance_count: 3,
    created_at: "2026-06-29T00:00:00Z",
    updated_at: "2026-06-29T00:00:00Z",
    ...overrides,
  };
}

function makeAuditEvent(overrides: Partial<AuditEventResponse> = {}): AuditEventResponse {
  return {
    id: "audit-1",
    timestamp: new Date().toISOString(),
    user_id: "user-1",
    user_email: "priya@example.com",
    user_display_name: "Priya Nair",
    user_role: "employee",
    skill_group: "Access",
    skill_name: "grant_group_access",
    supervisor_model_id: null,
    subagent_model_id: null,
    mcp_server: null,
    mcp_tool: null,
    arguments: null,
    response_summary: null,
    latency_ms: 120,
    status: "success",
    ...overrides,
  };
}

function makeProvider(overrides: Partial<ProviderResponse> = {}): ProviderResponse {
  return {
    id: "provider-1",
    name: "anthropic",
    base_url: "https://api.anthropic.com",
    org_id: null,
    default_params: null,
    model_discovery_url: null,
    enabled: true,
    created_at: "2026-06-29T00:00:00Z",
    updated_at: "2026-06-29T00:00:00Z",
    kind: "anthropic",
    discovery_url_default: "https://api.anthropic.com/v1/models",
    ...overrides,
  };
}

function routeOverviewFetch(
  overrides: {
    userTotal?: number;
    runsSummary?: AutomationRunsSummary;
    blueprints?: BlueprintAdminListItem[];
    auditEvents?: AuditEventResponse[];
    providers?: ProviderResponse[];
    personas?: unknown[];
  } = {}
) {
  const {
    userTotal = 212,
    runsSummary = makeRunsSummary(),
    blueprints = [makeBlueprint()],
    auditEvents = [makeAuditEvent()],
    providers = [makeProvider()],
    personas = [],
  } = overrides;

  fetchStub.mockImplementation((url: string) => {
    if (typeof url === "string") {
      if (url.includes("/api/health")) {
        return Promise.resolve(jsonResponse({ status: "ok", checks: { database: "ok" } }));
      }
      if (url.includes("/api/admin/system/version")) {
        return Promise.resolve(
          jsonResponse({
            version: "0.0.1",
            commit: null,
            built_at: null,
            environment: "production",
          })
        );
      }
      if (url.includes("/api/admin/chat-runners")) {
        return Promise.resolve(
          jsonResponse({
            runners: [],
            alive_runners: 0,
            slots_in_use: 0,
            capacity: 0,
            running_turns: 0,
            queued_turns: 0,
            oldest_wait_seconds: null,
            stalled: false,
            healthy: false,
            queued: [],
          })
        );
      }
      if (url.includes("/api/admin/users")) {
        return Promise.resolve(jsonResponse({ items: [], total: userTotal }));
      }
      if (url.includes("/api/admin/automations/runs/summary"))
        return Promise.resolve(jsonResponse(runsSummary));
      if (url.includes("/api/admin/automation-blueprints"))
        return Promise.resolve(jsonResponse(blueprints));
      if (url.includes("/api/admin/audit/events"))
        return Promise.resolve(jsonResponse({ items: auditEvents, next_cursor: null }));
      if (url.includes("/api/admin/personas")) return Promise.resolve(jsonResponse(personas));
      if (url.includes("/api/admin/skills")) return Promise.resolve(jsonResponse([]));
      if (url.includes("/api/admin/providers")) return Promise.resolve(jsonResponse(providers));
    }
    return Promise.resolve(jsonResponse([]));
  });
}

function renderPage() {
  localStorage.setItem("collhive_token", "test-token");
  return render(
    <AuthProvider>
      <OverviewPage />
    </AuthProvider>
  );
}

/**
 * The exact rendered value of ONE MetricCard, found via its own label —
 * NOT a `toHaveTextContent(String(n))` substring check against the whole
 * metric row. That substring form is unsound here: several metrics'
 * default fixture values share digits (e.g. a Users total of "212"
 * already contains "2", and this file's own `makeBlueprint` default of
 * `enabled_instance_count: 3` means "3" is already on the row before a
 * test's own Roles/MCP fixture ever renders) — a mutation that breaks
 * ONE metric's computation can go undetected because a DIFFERENT,
 * unrelated metric's digit happens to satisfy the substring check
 * (confirmed live: a hardcoded-0 mutation on Roles/MCP Servers passed
 * both the ORIGINAL, substring-based versions of those two tests below).
 */
function metricValue(label: string): string | null {
  const labelEl = screen.getByText(label);
  const card = labelEl.parentElement;
  return card?.querySelector(".font-mono")?.textContent ?? null;
}

beforeEach(() => {
  fetchStub.mockReset();
  router.push.mockReset();
  localStorage.clear();
});

describe("OverviewPage — the Chat runners panel", () => {
  it("shows the panel, with the no-runner warning when none is alive", async () => {
    routeOverviewFetch();
    renderPage();
    expect(await screen.findByTestId("chat-runners-panel")).toBeTruthy();
    expect(await screen.findByTestId("chat-runners-none")).toHaveTextContent(
      "No chat runner is running — prompts are waiting"
    );
  });
});

describe("OverviewPage — the running version", () => {
  it("shows the version line under the status pill", async () => {
    routeOverviewFetch();
    renderPage();
    expect(await screen.findByTestId("overview-version")).toHaveTextContent("CollHive 0.0.1");
  });
});

describe("OverviewPage — metric row (Runs today/Failed runs)", () => {
  it("renders real counts from the existing admin endpoints", async () => {
    routeOverviewFetch({ userTotal: 212 });
    renderPage();

    const metricRow = await screen.findByTestId("overview-metric-row");
    await waitFor(() => {
      expect(metricRow).toHaveTextContent("212");
    });
    expect(metricRow).toHaveTextContent("Users");
    expect(metricRow).toHaveTextContent("Active automations");
    expect(metricRow).toHaveTextContent("Runs today");
    expect(metricRow).toHaveTextContent("Failed runs");
  });

  it("sums enabled_instance_count (not the raw instance_count) across every admin blueprint for Active automations", async () => {
    routeOverviewFetch({
      blueprints: [
        makeBlueprint({ instance_count: 3, enabled_instance_count: 2 }),
        makeBlueprint({ id: "bp-2", instance_count: 5, enabled_instance_count: 1 }),
      ],
    });
    renderPage();

    await screen.findByTestId("overview-metric-row");
    // 2 + 1 = 3 (enabled only) — NOT 3 + 5 = 8 (the raw instance_count
    // sum, which would include soft-disabled instances).
    await waitFor(() => {
      expect(metricValue("Active automations")).toBe("3");
    });
  });

  it("shows a placeholder, not a stale/zero value, while still loading", () => {
    routeOverviewFetch();
    renderPage();
    expect(screen.getByTestId("overview-metric-row")).toHaveTextContent("—");
  });

  it("Runs today shows the runs-summary endpoint's today.total, not a hardcoded or stale count", async () => {
    routeOverviewFetch({ runsSummary: makeRunsSummary({ total: 236, success: 236 }) });
    renderPage();

    await screen.findByTestId("overview-metric-row");
    await waitFor(() => {
      expect(metricValue("Runs today")).toBe("236");
    });
  });

  it("Failed runs shows the runs-summary endpoint's today.failed, not total or a hardcoded count", async () => {
    routeOverviewFetch({
      runsSummary: makeRunsSummary({ total: 5, success: 2, error: 3, failed: 3 }),
    });
    renderPage();

    await screen.findByTestId("overview-metric-row");
    await waitFor(() => {
      expect(metricValue("Failed runs")).toBe("3");
    });
    // The two metrics read different fields off the same response — not
    // both reading `.total` (which would make this indistinguishable from
    // the "Runs today" test above).
    expect(metricValue("Runs today")).toBe("5");
  });

  it("Failed runs reads today.failed, NOT today.error alone — a run that failed via rbac_denied/policy_blocked/autonomy_denied still counts", async () => {
    // `failed` (computed server-side, summing all four real failure
    // statuses) and `error` deliberately differ here — if the page read
    // `.error` instead (the pre-fix behaviour), this would render "1",
    // not "4".
    routeOverviewFetch({
      runsSummary: makeRunsSummary({
        total: 8,
        success: 1,
        running: 1,
        clarification: 1,
        paused_reconsent: 1,
        error: 1,
        rbac_denied: 1,
        policy_blocked: 1,
        autonomy_denied: 1,
        failed: 4,
      }),
    });
    renderPage();

    await screen.findByTestId("overview-metric-row");
    await waitFor(() => {
      expect(metricValue("Failed runs")).toBe("4");
    });
  });
});

describe("OverviewPage — recent activity", () => {
  it("renders each audit event's actor and skill, with a status pill", async () => {
    routeOverviewFetch({
      auditEvents: [
        makeAuditEvent({
          skill_name: "grant_group_access",
          user_display_name: "Priya Nair",
          status: "success",
        }),
      ],
    });
    renderPage();

    await waitFor(() => {
      expect(screen.getByText(/grant_group_access/)).toBeInTheDocument();
    });
    expect(screen.getByText(/Priya Nair/)).toBeInTheDocument();
    // StatusBadge renders the
    // human label, not the raw status string.
    expect(screen.getByText("Success")).toBeInTheDocument();
  });

  it("shows an empty state with no audit events", async () => {
    routeOverviewFetch({ auditEvents: [] });
    renderPage();

    await waitFor(() => {
      expect(screen.getByText("No activity yet.")).toBeInTheDocument();
    });
  });

  it('falls back to mcp_tool when skill_name is null, and to "Action" when both are null', async () => {
    routeOverviewFetch({
      auditEvents: [
        makeAuditEvent({ id: "audit-tool", skill_name: null, mcp_tool: "create_page" }),
        makeAuditEvent({ id: "audit-neither", skill_name: null, mcp_tool: null }),
      ],
    });
    renderPage();

    await waitFor(() => {
      expect(screen.getByText(/create_page/)).toBeInTheDocument();
    });
    expect(screen.getByText(/^Action/)).toBeInTheDocument();
  });

  it('falls back to user_email when user_display_name is null, and to "Unknown user" when both are null', async () => {
    routeOverviewFetch({
      auditEvents: [
        makeAuditEvent({
          id: "audit-email",
          user_display_name: null,
          user_email: "dana@example.com",
        }),
        makeAuditEvent({ id: "audit-neither-actor", user_display_name: null, user_email: null }),
      ],
    });
    renderPage();

    await waitFor(() => {
      expect(screen.getByText(/dana@example\.com/)).toBeInTheDocument();
    });
    expect(screen.getByText(/Unknown user$/)).toBeInTheDocument();
  });
});

describe("OverviewPage — quick actions navigate to the create routes", () => {
  it("New user / Add server push their own route, and there is no New role action", async () => {
    routeOverviewFetch();
    renderPage();
    const user = userEvent.setup();

    await screen.findByTestId("overview-quick-actions");
    await user.click(screen.getByRole("button", { name: "New user" }));
    expect(router.push).toHaveBeenCalledWith("/admin/users/new");

    expect(screen.queryByRole("button", { name: "New role" })).not.toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Add server" }));
    expect(router.push).toHaveBeenCalledWith("/admin/tools/mcp-servers/new");
  });
});

describe("OverviewPage — platform status", () => {
  it("polls GET /api/health and shows operational once it resolves ok", async () => {
    routeOverviewFetch();
    renderPage();

    await waitFor(() => {
      expect(screen.getByText("Platform is operational")).toBeInTheDocument();
    });
  });
});

describe("OverviewPage — Skills & Personas card (skill groups are gone)", () => {
  it("lists personas with their skill counts and counts personas, never groups", async () => {
    routeOverviewFetch({
      personas: [
        { id: "p-1", name: "Finance", skill_count: 4 },
        { id: "p-2", name: "Sales", skill_count: 1 },
      ],
    });
    renderPage();

    expect(await screen.findByText("Finance")).toBeInTheDocument();
    expect(screen.getByText("4 skills")).toBeInTheDocument();
    expect(screen.getByText("Skills & Personas")).toBeInTheDocument();
    expect(screen.queryByText(/groups/i)).toBeNull();
    expect(
      fetchStub.mock.calls.some(([u]) => typeof u === "string" && u.includes("skill-groups"))
    ).toBe(false);
  });
});
