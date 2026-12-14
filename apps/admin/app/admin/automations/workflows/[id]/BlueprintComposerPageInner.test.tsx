/**
 * Sociable tests for BlueprintComposerPageInner — the admin blueprint
 * composer host (frontend). Covers:
 * mounting the SHARED `@collhive/chat-ui` composer with the blueprint
 * adapter, the not-found fallback, and the published/draft status pill
 * (the composer's own toolbar vocabulary for this host).
 *
 * Cluster: BlueprintComposerPageInner → useClient (real) → fetch (seam).
 * External seams mocked: fetch (URL-routed), next/navigation.
 */
import type { BlueprintAdminDetail } from "@collhive/types";
import { render, screen, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterAll, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";
import { AuthProvider } from "@/lib/auth";
import { instantUserEvent as userEvent } from "@/test-support/instantUserEvent";
import { forceFetchDelay, loadedPageBudget } from "@/test-support/pageLoad";
import { BlueprintComposerPageInner } from "./BlueprintComposerPageInner";

const fetchStub = vi.hoisted(() => {
  const stub = vi.fn();
  vi.stubGlobal("fetch", stub);
  return stub;
});

const router = vi.hoisted(() => ({ push: vi.fn(), replace: vi.fn() }));

vi.mock("next/navigation", () => ({
  useRouter: () => router,
  usePathname: () => "/admin/automations/workflows/bp-1",
  useSearchParams: () => ({ get: () => null }),
}));

process.env.NEXT_PUBLIC_API_URL = "http://localhost:8000";

function jsonResponse(data: unknown, status = 200): Response {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function makeBlueprintDetail(overrides: Partial<BlueprintAdminDetail> = {}): BlueprintAdminDetail {
  return {
    id: "bp-1",
    display_name: "Daily Digest",
    published: true,
    persona_skill_readiness: { ready: true, issues: [] },
    instance_count: 1,
    created_at: "2026-09-01T00:00:00Z",
    updated_at: "2026-09-01T00:00:00Z",
    steps: [],
    edges: [],
    paths: [],
    ...overrides,
  };
}

function routeFetch(opts: { blueprint?: BlueprintAdminDetail | null; deliveryBlocks?: unknown[] }) {
  const { blueprint, deliveryBlocks = [] } = opts;
  fetchStub.mockImplementation((url: string, init?: RequestInit) =>
    forceFetchDelay(answer(url, init))
  );
  function answer(url: string, init?: RequestInit): Promise<Response> {
    const method = (init?.method ?? "GET").toUpperCase();
    if (typeof url !== "string") return Promise.resolve(jsonResponse([]));

    if (/\/automation-blueprints\/bp-1$/.test(url) && method === "GET") {
      return blueprint
        ? Promise.resolve(jsonResponse(blueprint))
        : Promise.resolve(jsonResponse({ detail: "not found" }, 404));
    }
    if (/\/api\/automations\/blocks/.test(url) && method === "GET") {
      const kind = new URL(url).searchParams.get("kind");
      return Promise.resolve(jsonResponse(kind === "delivery" ? deliveryBlocks : []));
    }
    return Promise.resolve(jsonResponse({}));
  }
}

function Wrapper({ children }: { children: ReactNode }) {
  return <AuthProvider>{children}</AuthProvider>;
}

function renderPage() {
  localStorage.setItem("collhive_token", "test-token");
  return render(
    <Wrapper>
      <BlueprintComposerPageInner blueprintId="bp-1" />
    </Wrapper>
  );
}

// Every wait here is on a loaded element, so a loaded host only needs the
// longer budget.
let restoreAsyncBudget = () => {};
beforeAll(() => {
  restoreAsyncBudget = loadedPageBudget();
});
afterAll(() => restoreAsyncBudget());
beforeEach(() => {
  fetchStub.mockReset();
  localStorage.clear();
});

describe("BlueprintComposerPageInner", () => {
  it("mounts the shared composer with the blueprint's title and a PUBLISHED pill", async () => {
    routeFetch({ blueprint: makeBlueprintDetail({ published: true }) });
    renderPage();
    await waitFor(() => expect(screen.getByText("Daily Digest")).toBeTruthy());
    expect(await screen.findByText("PUBLISHED")).toBeTruthy();
  });

  it("shows a DRAFT pill for an unpublished blueprint", async () => {
    routeFetch({ blueprint: makeBlueprintDetail({ published: false }) });
    renderPage();
    await waitFor(() => expect(screen.getByText("Daily Digest")).toBeTruthy());
    expect(await screen.findByText("DRAFT")).toBeTruthy();
  });

  // the shared component's
  // `initialSteps` seam was covered (AutomationGraphComposer.test.tsx),
  // but this host's OWN wiring of it — the actual fix, since the
  // composer fetches its OWN detail a second time internally — was not.
  it("shows the lean blueprint's real counts via initialSteps while the composer's OWN detail fetch is still in flight", async () => {
    const blueprintDetailUrl = /\/automation-blueprints\/bp-1$/;
    let blueprintCalls = 0;
    fetchStub.mockImplementation((url: string, init?: RequestInit) => {
      const method = (init?.method ?? "GET").toUpperCase();
      if (typeof url !== "string") return Promise.resolve(jsonResponse([]));
      if (blueprintDetailUrl.test(url) && method === "GET") {
        blueprintCalls += 1;
        // 1st call: this PAGE's own fetch (for title/published chrome) —
        // resolves normally, WITH steps. 2nd call: the shared composer's
        // OWN internal `getAutomation` (for the graph) — never resolves
        // within this test, so the count label must already be correct
        // from `initialSteps` alone, before it ever would.
        return blueprintCalls === 1
          ? Promise.resolve(
              jsonResponse(
                makeBlueprintDetail({
                  steps: [
                    { id: "s1", block_id: "b1", role: "trigger", position: 0, params: {} },
                    { id: "s2", block_id: "b2", role: "action", position: 0, params: {} },
                  ],
                })
              )
            )
          : new Promise<Response>(() => {});
      }
      if (/\/api\/automations\/blocks/.test(url) && method === "GET") {
        return Promise.resolve(jsonResponse([]));
      }
      return Promise.resolve(jsonResponse({}));
    });

    renderPage();
    await waitFor(() => expect(screen.getByText("Daily Digest")).toBeTruthy());
    expect(screen.getByText("2 steps · 1 trigger · 0 deliveries")).toBeTruthy();
  });

  it("shows a not-found fallback with a link back to the list when the blueprint 404s", async () => {
    routeFetch({ blueprint: null });
    renderPage();
    expect(await screen.findByText(/could not be found/i)).toBeTruthy();
    expect(screen.getByText(/Back to Automations/)).toBeTruthy();
  });

  // `delivery/webhook` has no
  // per-enabler `delivery_target_url` at authoring time — the admin API
  // rejects it outright (422). Offering it in the picker is a guaranteed
  // dead end; filtered here, admin-only (the employee catalog is
  // untouched — a webhook delivery is a fully supported user automation).
  it("excludes delivery/webhook from the SEND column of the block picker, keeping delivery/chat", async () => {
    routeFetch({
      blueprint: makeBlueprintDetail(),
      deliveryBlocks: [
        { id: "d-chat", kind: "delivery", subtype: "chat", display_name: "Chat Delivery" },
        { id: "d-webhook", kind: "delivery", subtype: "webhook", display_name: "Webhook Delivery" },
      ],
    });
    renderPage();
    await waitFor(() => expect(screen.getByText("Daily Digest")).toBeTruthy());
    // The composer fetches its OWN detail after this page's, then seeds its
    // draft: "+ Delivery" mounts only then. Wait for that button itself — a
    // "Could not load" absence check passes before the load even starts.
    await screen.findByRole("button", { name: "+ Delivery" });

    await userEvent.click(screen.getByRole("button", { name: "+ Delivery" }));

    expect(await screen.findByText("Chat Delivery")).toBeTruthy();
    expect(screen.queryByText("Webhook Delivery")).toBeNull();
  });

  // No toggle, no "Turn on" — every blueprint
  // runs as its persona; a ready one shows no band at all.
  it("shows no persona toggle, no 'Turn on' and no band for a ready blueprint", async () => {
    routeFetch({
      blueprint: makeBlueprintDetail({ persona_skill_readiness: { ready: true, issues: [] } }),
    });
    renderPage();
    expect(await screen.findByText("PUBLISHED")).toBeTruthy();
    expect(screen.queryByRole("switch", { name: /offering persona/ })).toBeNull();
    expect(screen.queryByRole("button", { name: "Turn on" })).toBeNull();
    expect(screen.queryByTestId("persona-skill-readiness")).toBeNull();
  });

  it("a blueprint whose persona misses a step's skill shows 'Needs attention' with the persona and step", async () => {
    routeFetch({
      blueprint: makeBlueprintDetail({
        persona_skill_readiness: {
          ready: false,
          issues: [
            {
              persona_id: "p-fin",
              persona_name: "Finance",
              step_id: "s-2",
              step_position: 1,
              block_name: "Check invoices",
              skill_id: "sk-1",
              skill_name: "Invoice Check",
              message: "Finance does not offer Invoice Check (step 2, Check invoices)",
            },
          ],
        },
      }),
    });
    renderPage();
    expect(await screen.findByText("Needs attention")).toBeTruthy();
    expect(
      screen.getByText("Finance does not offer Invoice Check (step 2, Check invoices)")
    ).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Turn on" })).toBeNull();
  });

  it("passes the server's write preview through to the composer's steps", async () => {
    const { stepToAutomationStepOut } = await import("../_lib/blueprintAdapter");
    const out = stepToAutomationStepOut({
      id: "s-1",
      block_id: "b-1",
      role: "action",
      position: 0,
      blocked_write_tools: [
        { server: "gmail", tool: "send", via: "persona", persona_name: "Finance" },
      ],
    });
    expect(out.blocked_write_tools).toEqual([
      { server: "gmail", tool: "send", via: "persona", persona_name: "Finance" },
    ]);
  });
});
