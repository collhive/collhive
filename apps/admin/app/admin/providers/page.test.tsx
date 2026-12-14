/**
 * Sociable tests for ProvidersPage — agent navigation refresh.
 *
 * External seams mocked: fetch, next/navigation.
 * Everything else runs real (AuthProvider, useClient, createClient).
 */

import type { ModelDeleteChainImpact, ModelResponse, ProviderResponse } from "@collhive/types";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import type { ReactNode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AGENT_NAVIGATE_EVENT } from "@/lib/agentEvents";
import { AuthProvider } from "@/lib/auth";
import { instantUserEvent as userEvent } from "@/test-support/instantUserEvent";
import { PROVIDER_KINDS_FIXTURE } from "./_components/providerKinds.fixture";
import ProvidersPage from "./page";

const fetchStub = vi.hoisted(() => {
  const stub = vi.fn();
  vi.stubGlobal("fetch", stub);
  return stub;
});

const routerPush = vi.hoisted(() => vi.fn());

// Stable router across renders — the real hook is referentially stable, and
// useClient's memo depends on `router`, so a fresh object per call would
// churn the client and re-fetch on every render.
vi.mock("next/navigation", () => {
  const router = { push: routerPush };
  return {
    useRouter: () => router,
    usePathname: () => "/admin/providers",
  };
});

process.env.NEXT_PUBLIC_API_URL = "http://localhost:8000";

function jsonResponse(data: unknown, status = 200): Response {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

/** The backend computes `discovery_url_default` from the SDK + Base URL
 * (`backend/providers/registry.py::default_discovery_url`); this mock
 * "server" answers for an OpenAI-compatible provider, `{base}/models`. A
 * test for another SDK passes its own value. */
function mockDiscoveryDefault(baseUrl: string): string {
  return `${baseUrl.replace(/\/$/, "")}/models`;
}

function makeProvider(overrides: Partial<ProviderResponse> = {}): ProviderResponse {
  const p = {
    id: "provider-1",
    name: "OpenAI",
    base_url: "https://api.openai.com/v1",
    org_id: null,
    default_params: null,
    model_discovery_url: null,
    enabled: true,
    created_at: "2026-06-01T00:00:00Z",
    updated_at: "2026-06-01T00:00:00Z",
    kind: "openai" as const,
    ...overrides,
  };
  return { discovery_url_default: mockDiscoveryDefault(p.base_url), ...p };
}

function makeModel(overrides: Partial<ModelResponse> = {}): ModelResponse {
  return {
    id: "model-1",
    provider_id: "provider-1",
    model_identifier: "gpt-4",
    display_name: "GPT-4",
    context_window: null,
    cost_per_1k_input_tokens: null,
    cost_per_1k_output_tokens: null,
    thinking_level: null,
    modalities: [],
    enabled: true,
    max_retries: 3,
    honor_retry_after: true,
    retry_after_max_seconds: 120,
    retry_wait_strategy: "exponential_jitter",
    retry_fixed_wait_seconds: 5,
    output_retries: 2,
    max_output_tokens: null,
    max_tool_result_chars: null,
    thinking_budget_tokens: null,
    thinking_budget_supported: false,
    thinking_budget_unsupported_reason: "This provider takes a thinking level only.",
    created_at: "2026-06-01T00:00:00Z",
    ...overrides,
  };
}

function routeFetch(opts: {
  providers: ProviderResponse[];
  models: ModelResponse[];
  impact?: ModelDeleteChainImpact;
}) {
  fetchStub.mockImplementation((url: string) => {
    if (typeof url === "string" && url.endsWith("/delete-impact")) {
      return Promise.resolve(jsonResponse(opts.impact ?? { removed_from_chains: [] }));
    }
    if (typeof url === "string" && url.endsWith("/api/admin/providers/kinds")) {
      return Promise.resolve(jsonResponse(PROVIDER_KINDS_FIXTURE));
    }
    if (typeof url === "string") {
      if (/\/api\/admin\/providers\/[^/?]+\/models/.test(url)) {
        return Promise.resolve(jsonResponse(opts.models));
      }
      if (url.includes("/api/admin/providers")) {
        return Promise.resolve(jsonResponse(opts.providers));
      }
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
      <ProvidersPage />
    </Wrapper>
  );
}

beforeEach(() => {
  cleanup();
  fetchStub.mockReset();
  routerPush.mockReset();
  localStorage.clear();
});

describe("ProvidersPage — list rendering", () => {
  it("renders a provider and its models after loading", async () => {
    routeFetch({ providers: [makeProvider()], models: [makeModel()] });
    renderPage();
    expect((await screen.findAllByText("OpenAI")).length).toBeGreaterThan(0);
    expect(await screen.findByText("GPT-4")).toBeTruthy();
  });
});

describe("ProvidersPage — agent navigation refresh", () => {
  it("reloads the model list when the assistant navigates to this route", async () => {
    routeFetch({ providers: [makeProvider()], models: [makeModel()] });
    renderPage();
    await screen.findByText("GPT-4");

    routeFetch({
      providers: [makeProvider()],
      models: [makeModel(), makeModel({ id: "model-2", display_name: "Freshly Added Model" })],
    });
    act(() => {
      window.dispatchEvent(
        new CustomEvent(AGENT_NAVIGATE_EVENT, { detail: { route: "/admin/providers" } })
      );
    });

    expect(await screen.findByText("Freshly Added Model")).toBeTruthy();
  });

  it("ignores a navigation to a different route", async () => {
    routeFetch({ providers: [makeProvider()], models: [makeModel()] });
    renderPage();
    await screen.findByText("GPT-4");

    routeFetch({
      providers: [makeProvider()],
      models: [makeModel(), makeModel({ id: "model-2", display_name: "Freshly Added Model" })],
    });
    act(() => {
      window.dispatchEvent(
        new CustomEvent(AGENT_NAVIGATE_EVENT, { detail: { route: "/admin/tools/mcp-servers" } })
      );
    });

    await new Promise((r) => setTimeout(r, 20));
    expect(screen.queryByText("Freshly Added Model")).toBeNull();
  });
});

// ── reload must not read the wrong provider ───────────────
//
// `load()` reads the pre-reload selection to re-resolve the same provider
// after the fresh list arrives. It used to compute that from a value it
// assigned INSIDE a `setSelected` updater and then read immediately after —
// React does not run that updater synchronously here (a preceding
// `setProviders` call already dirtied the fiber), so the "next" variable was
// still `list[0]` (the first/Alpha provider) even with a different
// (Bravo) provider actually selected. That stale value drove the discovery-
// URL draft and the models fetch for the WRONG provider.

function routeProvidersFetchByProvider(opts: {
  providers: ProviderResponse[];
  modelsByProvider: Record<string, ModelResponse[]>;
}) {
  fetchStub.mockImplementation((url: string) => {
    if (typeof url === "string" && url.endsWith("/api/admin/providers/kinds")) {
      return Promise.resolve(jsonResponse(PROVIDER_KINDS_FIXTURE));
    }
    if (typeof url === "string") {
      const modelsMatch = url.match(/\/api\/admin\/providers\/([^/?]+)\/models/);
      if (modelsMatch) {
        return Promise.resolve(jsonResponse(opts.modelsByProvider[modelsMatch[1]] ?? []));
      }
      if (url.includes("/api/admin/providers")) {
        return Promise.resolve(jsonResponse(opts.providers));
      }
    }
    return Promise.resolve(jsonResponse({}));
  });
}

describe("ProvidersPage — selection identity survives a same-route reload", () => {
  it("keeps the SECOND provider's discovery URL and models after reload, not the first's", async () => {
    const alpha = makeProvider({
      id: "provider-1",
      name: "Alpha",
      model_discovery_url: "https://alpha.example/models",
    });
    const bravo = makeProvider({
      id: "provider-2",
      name: "Bravo",
      model_discovery_url: "https://bravo.example/models",
    });

    routeProvidersFetchByProvider({
      providers: [alpha, bravo],
      modelsByProvider: {
        "provider-1": [
          makeModel({ id: "model-a", provider_id: "provider-1", display_name: "Alpha Model" }),
        ],
        "provider-2": [
          makeModel({ id: "model-b", provider_id: "provider-2", display_name: "Bravo Model" }),
        ],
      },
    });
    renderPage();
    await screen.findByText("Alpha Model");

    // Select the SECOND provider.
    fireEvent.click(screen.getByText("Bravo"));
    await screen.findByText("Bravo Model");
    await screen.findByDisplayValue("https://bravo.example/models");

    // Same-route reload: re-serve a distinguishable "v2" model for Bravo so
    // we can tell which provider's models the reload actually fetched.
    routeProvidersFetchByProvider({
      providers: [alpha, bravo],
      modelsByProvider: {
        "provider-1": [
          makeModel({ id: "model-a", provider_id: "provider-1", display_name: "Alpha Model" }),
        ],
        "provider-2": [
          makeModel({
            id: "model-b2",
            provider_id: "provider-2",
            display_name: "Bravo Model v2",
          }),
        ],
      },
    });
    act(() => {
      window.dispatchEvent(
        new CustomEvent(AGENT_NAVIGATE_EVENT, { detail: { route: "/admin/providers" } })
      );
    });

    // The dependent models fetch must be for Bravo (the second, selected
    // provider), not Alpha (list[0]).
    expect(await screen.findByText("Bravo Model v2")).toBeTruthy();
    expect(screen.queryByText("Alpha Model")).toBeNull();

    // The discovery-URL draft must stay Bravo's, not revert to Alpha's.
    expect(await screen.findByDisplayValue("https://bravo.example/models")).toBeTruthy();

    // The detail header must still read Bravo.
    expect(screen.getByRole("heading", { name: "Bravo" })).toBeTruthy();
  });
});

// ── no-modal migration ──────────────────────────────────

function routeFetchWithModels(opts: {
  providers: ProviderResponse[];
  models: ModelResponse[];
  onModelsPost?: () => Response;
  onKeyPatch?: () => Response;
}) {
  fetchStub.mockImplementation((url: string, init?: RequestInit) => {
    if (typeof url === "string" && url.endsWith("/api/admin/providers/kinds")) {
      return Promise.resolve(jsonResponse(PROVIDER_KINDS_FIXTURE));
    }
    const method = (init?.method ?? "GET").toUpperCase();
    if (typeof url === "string") {
      if (
        /\/api\/admin\/providers\/[^/?]+\/models\/[^/?]+$/.test(url) === false &&
        /\/api\/admin\/providers\/[^/?]+\/models/.test(url)
      ) {
        if (method === "POST") {
          return Promise.resolve(
            opts.onModelsPost ? opts.onModelsPost() : jsonResponse(makeModel(), 201)
          );
        }
        return Promise.resolve(jsonResponse(opts.models));
      }
      if (/\/api\/admin\/providers\/[^/?]+\/rotate-key/.test(url) && method === "POST") {
        return Promise.resolve(opts.onKeyPatch ? opts.onKeyPatch() : jsonResponse(makeProvider()));
      }
      if (url.includes("/api/admin/providers")) {
        return Promise.resolve(jsonResponse(opts.providers));
      }
    }
    return Promise.resolve(jsonResponse({}));
  });
}

describe("ProvidersPage — Add Provider is now a route", () => {
  it("pushes /admin/providers/new instead of opening a modal", async () => {
    routeFetch({ providers: [], models: [] });
    renderPage();
    await screen.findByText(/No providers yet/i);

    await userEvent.click(
      document.querySelector('[data-agent-id="btn-add-provider"]') as HTMLElement
    );
    expect(routerPush).toHaveBeenCalledWith("/admin/providers/new");
  });
});

describe("ProvidersPage — rotate key is a guarded inline Change", () => {
  it("shows the masked key with a Change button, not a window.prompt", async () => {
    routeFetch({ providers: [makeProvider()], models: [] });
    renderPage();
    await screen.findAllByText("OpenAI");
    expect(screen.getByText("••••••••••••••••")).toBeTruthy();
    expect(screen.getByRole("button", { name: "Change" })).toBeTruthy();
  });

  it("Change opens an inline panel; Save calls rotateProviderKey and closes it", async () => {
    routeFetchWithModels({ providers: [makeProvider()], models: [] });
    renderPage();
    await screen.findAllByText("OpenAI");

    await userEvent.click(screen.getByRole("button", { name: "Change" }));
    const panelTitle = await screen.findByText("Change API key");
    const panel = panelTitle.closest("section") as HTMLElement;

    await userEvent.type(screen.getByLabelText("New key"), "sk-new-key");
    await userEvent.click(within(panel).getByRole("button", { name: "Save" }));

    await waitFor(() => expect(screen.queryByText("Change API key")).toBeNull());
  });

  // closeChangeKey used to call
  // `document.getElementById("btn-rotate-key")?.focus()` SYNCHRONOUSLY —
  // but the Change button and the InlinePanel are mutually exclusive
  // branches of one ternary, so the button doesn't exist in the DOM yet
  // at that instant; the focus() call found nothing, and once the panel
  // unmounted, focus landed on <body> (measured live, both on Save's
  // success path and on Escape/Cancel — see the fix's own comment for
  // the mechanism). Both regressed the identical way before the fix.
  it("Save restores focus to the Change button, not <body>", async () => {
    routeFetchWithModels({ providers: [makeProvider()], models: [] });
    renderPage();
    await screen.findAllByText("OpenAI");

    await userEvent.click(screen.getByRole("button", { name: "Change" }));
    const panelTitle = await screen.findByText("Change API key");
    const panel = panelTitle.closest("section") as HTMLElement;

    await userEvent.type(screen.getByLabelText("New key"), "sk-new-key");
    await userEvent.click(within(panel).getByRole("button", { name: "Save" }));

    await waitFor(() => expect(screen.queryByText("Change API key")).toBeNull());
    await waitFor(() =>
      expect(document.activeElement).toBe(screen.getByRole("button", { name: "Change" }))
    );
  });

  it("Escape restores focus to the Change button, not <body>", async () => {
    routeFetchWithModels({ providers: [makeProvider()], models: [] });
    renderPage();
    await screen.findAllByText("OpenAI");

    await userEvent.click(screen.getByRole("button", { name: "Change" }));
    await screen.findByText("Change API key");

    // No typing first — `dirty={keyDraft.trim() !== ""}` gates Escape
    // (the dirty-gated Escape policy); this is the "nothing typed yet"
    // case where Escape is still meant to cancel.
    fireEvent.keyDown(screen.getByLabelText("New key"), { key: "Escape" });

    await waitFor(() => expect(screen.queryByText("Change API key")).toBeNull());
    await waitFor(() =>
      expect(document.activeElement).toBe(screen.getByRole("button", { name: "Change" }))
    );
  });
});

describe("ProvidersPage — models table on DataTable with add/edit InlineEditorBand", () => {
  it("'Add model' opens an InlineEditorBand above the table", async () => {
    routeFetch({ providers: [makeProvider()], models: [] });
    renderPage();
    await screen.findAllByText("OpenAI");

    await userEvent.click(screen.getByRole("button", { name: "Add model" }));
    expect(await screen.findByLabelText("Model Identifier")).toBeTruthy();
  });

  it("editing a model via its kebab opens the band under the row", async () => {
    routeFetch({ providers: [makeProvider()], models: [makeModel()] });
    renderPage();
    await screen.findByText("GPT-4");

    await userEvent.click(screen.getByRole("button", { name: /Actions for GPT-4/i }));
    await userEvent.click(screen.getByRole("menuitem", { name: "Edit" }));

    expect(await screen.findByDisplayValue("gpt-4")).toBeTruthy();
    expect(screen.getByDisplayValue("GPT-4")).toBeTruthy();
  });

  it("carries a bare data-agent-id + tabIndex=-1 on the model's own focus target", async () => {
    routeFetch({ providers: [makeProvider()], models: [makeModel({ id: "model-xyz" })] });
    renderPage();
    await screen.findByText("GPT-4");
    const el = document.querySelector('[data-agent-id="model-xyz"]');
    expect(el).not.toBeNull();
    expect(el?.getAttribute("tabindex")).toBe("-1");
  });
});

// ── Name / Base URL / Org ID are editable after creation ─────

type PatchCall = { url: string; body: Record<string, unknown> };

/** URL-routing fetch for the "Provider" block: GETs serve `providers` (the
 * CURRENT list — a PATCH replaces the matching row, like the backend) and
 * `models`; PATCH /api/admin/providers/{id} is recorded and answered by
 * `onPatch` (default: the provider with the body merged in). */
function routeProviderPatch(opts: {
  providers: ProviderResponse[];
  models?: ModelResponse[];
  onPatch?: (body: Record<string, unknown>) => Response | Promise<Response>;
}): PatchCall[] {
  const calls: PatchCall[] = [];
  let providers = opts.providers;
  fetchStub.mockImplementation((url: string, init?: RequestInit) => {
    if (typeof url === "string" && url.endsWith("/api/admin/providers/kinds")) {
      return Promise.resolve(jsonResponse(PROVIDER_KINDS_FIXTURE));
    }
    const method = (init?.method ?? "GET").toUpperCase();
    if (/\/api\/admin\/providers\/[^/?]+\/models/.test(url)) {
      return Promise.resolve(jsonResponse(opts.models ?? []));
    }
    const patchMatch = url.match(/\/api\/admin\/providers\/([^/?]+)$/);
    if (/\/api\/admin\/providers\/[^/?]+\/test$/.test(url) && method === "POST") {
      return Promise.resolve(jsonResponse({ reachable: true, latency_ms: 42, error: null }));
    }
    if (patchMatch && method === "PATCH") {
      const body = JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown>;
      calls.push({ url, body });
      if (opts.onPatch) return Promise.resolve(opts.onPatch(body));
      const current = providers.find((p) => p.id === patchMatch[1]) as ProviderResponse;
      const updated = { ...current, ...body } as ProviderResponse;
      if (typeof body.base_url === "string") {
        updated.discovery_url_default = mockDiscoveryDefault(body.base_url);
      }
      providers = providers.map((p) => (p.id === updated.id ? updated : p));
      return Promise.resolve(jsonResponse(updated));
    }
    if (url.includes("/api/admin/providers")) {
      return Promise.resolve(jsonResponse(providers));
    }
    return Promise.resolve(jsonResponse({}));
  });
  return calls;
}

const saveDetailsBtn = () =>
  document.querySelector('[data-agent-id="btn-save-provider-details"]') as HTMLButtonElement;
const discoveryInput = () =>
  document.querySelector('[data-agent-id="model-discovery-url-input"]') as HTMLInputElement;

describe("ProvidersPage — the Provider block edits Name / Base URL / Org ID", () => {
  it("renders the saved values, with Save disabled until something differs", async () => {
    routeProviderPatch({ providers: [makeProvider({ org_id: "org-1" })] });
    renderPage();
    expect(((await screen.findByLabelText("Name")) as HTMLInputElement).value).toBe("OpenAI");
    expect((screen.getByLabelText("Base URL") as HTMLInputElement).value).toBe(
      "https://api.openai.com/v1"
    );
    expect((screen.getByLabelText("Org ID (optional)") as HTMLInputElement).value).toBe("org-1");
    // The name is a free label — no "the name selects the SDK" help.
    expect(screen.queryByText(/The name selects the SDK/)).toBeNull();
    // The Base URL help is the kind's, from GET /api/admin/providers/kinds:
    // an OpenAI provider's Base URL keeps its version segment.
    expect(screen.getByText(/including any version segment/)).toBeTruthy();
    expect((screen.getByLabelText("Kind") as HTMLSelectElement).value).toBe("openai");
    expect(saveDetailsBtn().disabled).toBe(true);

    await userEvent.type(screen.getByLabelText("Name"), "X");
    expect(saveDetailsBtn().disabled).toBe(false);
    // Typing it back to the saved value is not a change.
    await userEvent.type(screen.getByLabelText("Name"), "{Backspace}");
    expect(saveDetailsBtn().disabled).toBe(true);
  });

  it("a Name-only change sends {name} and nothing else; the card and header follow", async () => {
    const calls = routeProviderPatch({ providers: [makeProvider({ org_id: "org-1" })] });
    renderPage();
    const name = (await screen.findByLabelText("Name")) as HTMLInputElement;
    await userEvent.clear(name);
    await userEvent.type(name, "OpenAI Prod");
    await userEvent.click(saveDetailsBtn());

    await waitFor(() => expect(calls).toHaveLength(1));
    expect(calls[0].url).toMatch(/\/api\/admin\/providers\/provider-1$/);
    expect(calls[0].body).toEqual({ name: "OpenAI Prod" });
    expect(await screen.findByRole("heading", { name: "OpenAI Prod" })).toBeTruthy();
    const card = document.querySelector('div[role="button"]') as HTMLElement;
    expect(within(card).getByText("OpenAI Prod")).toBeTruthy();
    await waitFor(() => expect(saveDetailsBtn().disabled).toBe(true));
    // Not a Base URL change, so no "run Test" hint.
    expect(document.querySelector('[data-agent-id="provider-details-test-hint"]')).toBeNull();
  });

  it("clearing Org ID sends {org_id: null}", async () => {
    const calls = routeProviderPatch({ providers: [makeProvider({ org_id: "org-1" })] });
    renderPage();
    await userEvent.clear(await screen.findByLabelText("Org ID (optional)"));
    await userEvent.click(saveDetailsBtn());
    await waitFor(() => expect(calls).toHaveLength(1));
    expect(calls[0].body).toEqual({ org_id: null });
  });

  it("refuses a blank Name or Base URL inline, with no request", async () => {
    const calls = routeProviderPatch({ providers: [makeProvider()] });
    renderPage();
    await userEvent.clear(await screen.findByLabelText("Name"));
    await userEvent.clear(screen.getByLabelText("Base URL"));
    await userEvent.type(screen.getByLabelText("Base URL"), "   ");
    await userEvent.click(saveDetailsBtn());

    expect(await screen.findByText("Name is required.")).toBeTruthy();
    expect(screen.getByText("Base URL is required.")).toBeTruthy();
    await new Promise((r) => setTimeout(r, 20));
    expect(calls).toHaveLength(0);
  });

  it("a 409 shows inline under the block and keeps the drafts", async () => {
    const calls = routeProviderPatch({
      providers: [makeProvider()],
      // The backend's real 409 body (backend/services/providers.py::_name_conflict).
      onPatch: () => jsonResponse({ detail: "A provider named 'Anthropic' already exists." }, 409),
    });
    renderPage();
    const name = (await screen.findByLabelText("Name")) as HTMLInputElement;
    await userEvent.clear(name);
    await userEvent.type(name, "Anthropic");
    await userEvent.click(saveDetailsBtn());

    await waitFor(() => expect(calls).toHaveLength(1));
    const err = await waitFor(() => {
      const el = document.querySelector('[data-agent-id="provider-details-error"]');
      expect(el).not.toBeNull();
      return el as HTMLElement;
    });
    expect(err.textContent).toMatch(/409/);
    expect(err.textContent).toMatch(/already exists/);
    expect((screen.getByLabelText("Name") as HTMLInputElement).value).toBe("Anthropic");
    expect(saveDetailsBtn().disabled).toBe(false);
    expect(screen.getByRole("heading", { name: "OpenAI" })).toBeTruthy();
  });

  it("a Base URL change is sent trimmed; the card, the discovery placeholder and a Test hint follow — key, discovery draft and models untouched", async () => {
    const calls = routeProviderPatch({
      providers: [makeProvider({ model_discovery_url: "https://disc.example/models" })],
      models: [makeModel()],
    });
    renderPage();
    await screen.findByText("GPT-4");
    expect(discoveryInput().placeholder).toBe("https://api.openai.com/v1/models");
    const hint = () => discoveryInput().closest("div.border-t")?.querySelector("code")?.textContent;
    expect(hint()).toBe("https://api.openai.com/v1/models");

    const baseUrl = screen.getByLabelText("Base URL") as HTMLInputElement;
    await userEvent.clear(baseUrl);
    await userEvent.type(baseUrl, "  https://proxy.example/  ");
    await userEvent.click(saveDetailsBtn());

    await waitFor(() => expect(calls).toHaveLength(1));
    expect(calls[0].body).toEqual({ base_url: "https://proxy.example/" });
    // The placeholder and the "Leave blank to use" line both show the
    // backend's computed default for the NEW Base URL.
    await waitFor(() => expect(discoveryInput().placeholder).toBe("https://proxy.example/models"));
    expect(hint()).toBe("https://proxy.example/models");
    const card = document.querySelector('div[role="button"]') as HTMLElement;
    expect(within(card).getByText("https://proxy.example/")).toBeTruthy();
    expect(
      document.querySelector('[data-agent-id="provider-details-test-hint"]')?.textContent
    ).toMatch(/run Test/);

    // Untouched neighbours: the discovery draft, the masked key + Change, the models.
    expect(discoveryInput().value).toBe("https://disc.example/models");
    expect(screen.getByText("••••••••••••••••")).toBeTruthy();
    expect(screen.getByRole("button", { name: "Change" })).toBeTruthy();
    expect(screen.getByText("GPT-4")).toBeTruthy();
    // Only the one PATCH — no rotate-key, no discovery or model writes.
    const writes = fetchStub.mock.calls.filter(
      ([, init]) => ((init as RequestInit | undefined)?.method ?? "GET").toUpperCase() !== "GET"
    );
    expect(writes).toHaveLength(1);
  });

  it("the Model Discovery URL block's blank Save sends {model_discovery_url: null} and the field stays blank", async () => {
    const calls = routeProviderPatch({
      providers: [makeProvider({ model_discovery_url: "https://disc.example/models" })],
    });
    renderPage();
    await screen.findByDisplayValue("https://disc.example/models");
    await userEvent.clear(discoveryInput());
    const discoveryBlock = discoveryInput().closest("div.border-t") as HTMLElement;
    await userEvent.click(within(discoveryBlock).getByRole("button", { name: "Save" }));

    await waitFor(() => expect(calls).toHaveLength(1));
    expect(calls[0].body).toEqual({ model_discovery_url: null });
    await waitFor(() => expect(discoveryInput().value).toBe(""));
    expect(within(discoveryBlock).getByText("https://api.openai.com/v1/models")).toBeTruthy();
  });

  it("a Google (or Anthropic) provider's Base URL help says host only, with the Google example", async () => {
    routeProviderPatch({
      providers: [
        makeProvider({
          name: "Google",
          base_url: "https://generativelanguage.googleapis.com",
          kind: "google",
          discovery_url_default: "https://generativelanguage.googleapis.com/v1beta/models",
        }),
      ],
    });
    renderPage();
    await screen.findByLabelText("Base URL");
    expect(screen.getByText(/Host only, as in the default/)).toBeTruthy();
    expect(screen.queryByText(/including any version segment/)).toBeNull();
  });

  it("a provider stored with surrounding whitespace is not dirty on load, and an Org ID edit sends only org_id", async () => {
    const calls = routeProviderPatch({
      providers: [makeProvider({ name: " OpenAI ", base_url: "https://api.openai.com/v1 " })],
    });
    renderPage();
    await screen.findByLabelText("Name");
    expect(saveDetailsBtn().disabled).toBe(true);

    await userEvent.type(screen.getByLabelText("Org ID (optional)"), "org-9");
    await userEvent.click(saveDetailsBtn());
    await waitFor(() => expect(calls).toHaveLength(1));
    expect(calls[0].body).toEqual({ org_id: "org-9" });
  });

  it("a Base URL save clears the previous Test result", async () => {
    routeProviderPatch({ providers: [makeProvider()] });
    renderPage();
    await screen.findByLabelText("Base URL");
    await userEvent.click(
      document.querySelector('[data-agent-id="btn-test-provider"]') as HTMLElement
    );
    expect(await screen.findByText(/Reachable/)).toBeTruthy();

    const baseUrl = screen.getByLabelText("Base URL");
    await userEvent.clear(baseUrl);
    await userEvent.type(baseUrl, "https://proxy.example/v1");
    await userEvent.click(saveDetailsBtn());
    await waitFor(() =>
      expect(document.querySelector('[data-agent-id="provider-details-test-hint"]')).not.toBeNull()
    );
    expect(screen.queryByText(/Reachable/)).toBeNull();
  });

  it("the 'run Test' hint clears once Test has run", async () => {
    routeProviderPatch({ providers: [makeProvider()] });
    renderPage();
    const baseUrl = await screen.findByLabelText("Base URL");
    await userEvent.clear(baseUrl);
    await userEvent.type(baseUrl, "https://proxy.example/v1");
    await userEvent.click(saveDetailsBtn());
    await waitFor(() =>
      expect(document.querySelector('[data-agent-id="provider-details-test-hint"]')).not.toBeNull()
    );

    await userEvent.click(
      document.querySelector('[data-agent-id="btn-test-provider"]') as HTMLElement
    );
    expect(await screen.findByText(/Reachable/)).toBeTruthy();
    expect(document.querySelector('[data-agent-id="provider-details-test-hint"]')).toBeNull();
  });

  it("the three inputs are disabled while a save is in flight", async () => {
    let release: (r: Response) => void = () => {};
    const pending = new Promise<Response>((resolve) => {
      release = resolve;
    });
    routeProviderPatch({ providers: [makeProvider()], onPatch: () => pending });
    renderPage();
    const name = (await screen.findByLabelText("Name")) as HTMLInputElement;
    await userEvent.type(name, " Prod");
    await userEvent.click(saveDetailsBtn());

    await waitFor(() => expect(name.disabled).toBe(true));
    expect((screen.getByLabelText("Base URL") as HTMLInputElement).disabled).toBe(true);
    expect((screen.getByLabelText("Org ID (optional)") as HTMLInputElement).disabled).toBe(true);

    await act(async () => {
      release(jsonResponse(makeProvider({ name: "OpenAI Prod" })));
    });
    await waitFor(() => expect(name.disabled).toBe(false));
    expect(name.value).toBe("OpenAI Prod");
  });

  it("the Google provider's discovery default is the backend's /v1beta/models", async () => {
    routeProviderPatch({
      providers: [
        makeProvider({
          name: "Google",
          base_url: "https://generativelanguage.googleapis.com",
          kind: "google",
          discovery_url_default: "https://generativelanguage.googleapis.com/v1beta/models",
        }),
      ],
    });
    renderPage();
    await screen.findByLabelText("Base URL");
    expect(discoveryInput().placeholder).toBe(
      "https://generativelanguage.googleapis.com/v1beta/models"
    );
  });

  it("the 'run Test' hint clears when another provider is selected", async () => {
    routeProviderPatch({
      providers: [makeProvider(), makeProvider({ id: "provider-2", name: "Bravo" })],
    });
    renderPage();
    const baseUrl = await screen.findByLabelText("Base URL");
    await userEvent.clear(baseUrl);
    await userEvent.type(baseUrl, "https://proxy.example/v1");
    await userEvent.click(saveDetailsBtn());
    await waitFor(() =>
      expect(document.querySelector('[data-agent-id="provider-details-test-hint"]')).not.toBeNull()
    );

    fireEvent.click(screen.getByText("Bravo"));
    expect(await screen.findByRole("heading", { name: "Bravo" })).toBeTruthy();
    expect(document.querySelector('[data-agent-id="provider-details-test-hint"]')).toBeNull();
  });
});

describe("ProvidersPage — the provider kind", () => {
  const kindSelect = () => screen.getByLabelText("Kind") as HTMLSelectElement;

  it("each card shows its kind's label", async () => {
    routeFetch({
      providers: [
        makeProvider(),
        makeProvider({ id: "provider-2", name: "Anthropic (prod)", kind: "anthropic" }),
        makeProvider({ id: "provider-3", name: "local", kind: "ollama" }),
      ],
      models: [],
    });
    renderPage();
    await screen.findAllByText("Anthropic (prod)");
    const labels = Array.from(
      document.querySelectorAll('[data-agent-id="provider-card-kind"]')
    ).map((el) => el.textContent);
    expect(labels).toEqual(["OpenAI", "Anthropic", "Ollama"]);
  });

  it("the Kind select lists every kind by label; changing it sends {kind} and notes the SDK switch", async () => {
    const calls = routeProviderPatch({ providers: [makeProvider()] });
    renderPage();
    await screen.findByLabelText("Name");
    await waitFor(() =>
      expect(Array.from(kindSelect().options).map((o) => o.textContent)).toEqual(
        PROVIDER_KINDS_FIXTURE.map((k) => k.label)
      )
    );
    expect(screen.queryByText(/SDK on their next call/)).toBeNull();

    await userEvent.selectOptions(kindSelect(), "groq");
    expect(
      screen.getByText("This provider's models use the Groq SDK on their next call.")
    ).toBeTruthy();
    // The Base URL help follows the drafted kind (Groq: host only).
    expect(screen.getByText(/Host only, as in the default/)).toBeTruthy();
    await userEvent.click(saveDetailsBtn());

    await waitFor(() => expect(calls).toHaveLength(1));
    expect(calls[0].body).toEqual({ kind: "groq" });
    // Saved: the note goes away and the card's label follows.
    await waitFor(() => expect(screen.queryByText(/SDK on their next call/)).toBeNull());
    expect(document.querySelector('[data-agent-id="provider-card-kind"]')?.textContent).toBe(
      "Groq"
    );
  });

  it("Org ID shows only for a kind it applies to — or while one is stored", async () => {
    routeProviderPatch({
      providers: [makeProvider({ name: "Anthropic", kind: "anthropic", org_id: null })],
    });
    renderPage();
    await screen.findByLabelText("Name");
    expect(screen.queryByLabelText("Org ID (optional)")).toBeNull();
    // Drafting the kind to OpenAI shows it.
    await waitFor(() => expect(kindSelect().options.length).toBeGreaterThan(1));
    await userEvent.selectOptions(kindSelect(), "openai");
    expect(screen.getByLabelText("Org ID (optional)")).toBeTruthy();

    cleanup();
    routeProviderPatch({
      providers: [makeProvider({ name: "Anthropic", kind: "anthropic", org_id: "org-left" })],
    });
    renderPage();
    expect(((await screen.findByLabelText("Org ID (optional)")) as HTMLInputElement).value).toBe(
      "org-left"
    );
  });

  it("a kind with no default model list says so under the discovery URL", async () => {
    routeProviderPatch({
      providers: [
        makeProvider({
          name: "HF",
          kind: "huggingface",
          base_url: "https://endpoint.example",
          discovery_url_default: null,
        }),
      ],
    });
    renderPage();
    expect(await screen.findByText(/has no default model list/)).toBeTruthy();
    expect(discoveryInput().placeholder).toBe("");
  });
});

describe("ProvidersPage — removing a model shows the server's chain impact", () => {
  it("the Remove confirm asks the server which chains lose the model and words its answer", async () => {
    routeFetch({
      providers: [makeProvider()],
      models: [makeModel()],
      impact: {
        removed_from_chains: [
          { id: "c1", name: "EU only", left_empty: false },
          { id: "c2", name: "Solo", left_empty: true },
        ],
      },
    });
    renderPage();
    await screen.findByText("GPT-4");
    await userEvent.click(screen.getByRole("button", { name: /Actions for GPT-4/i }));
    await userEvent.click(await screen.findByRole("menuitem", { name: "Remove" }));
    const dialog = await screen.findByRole("dialog");
    expect(await within(dialog).findByTestId("chain-impact-note")).toHaveTextContent(
      "It will also be removed from the chains EU only, Solo. Solo will be left with no models."
    );
    // The page never fetches the chain list itself — the server owns this.
    expect(fetchStub.mock.calls.some((c) => String(c[0]).endsWith("/api/admin/model-chains"))).toBe(
      false
    );
  });
});

// ── the model form's Retries tab ──────────

type ModelWrite = { method: string; body: Record<string, unknown> };

/** URL-routing fetch for a model create/edit: GETs serve the provider and
 * `models`; a model POST/PATCH is recorded and answered by `onWrite`
 * (default: the model with the body merged in). */
function routeModelWrite(opts: {
  models?: ModelResponse[];
  onWrite?: (w: ModelWrite) => Response;
  provider?: Partial<ProviderResponse>;
}): ModelWrite[] {
  const writes: ModelWrite[] = [];
  fetchStub.mockImplementation((url: string, init?: RequestInit) => {
    const method = (init?.method ?? "GET").toUpperCase();
    if (url.endsWith("/api/admin/providers/kinds")) {
      return Promise.resolve(jsonResponse(PROVIDER_KINDS_FIXTURE));
    }
    if (/\/api\/admin\/providers\/[^/?]+\/models/.test(url)) {
      if (method === "POST" || method === "PATCH") {
        const w = { method, body: JSON.parse(String(init?.body ?? "{}")) };
        writes.push(w);
        if (opts.onWrite) return Promise.resolve(opts.onWrite(w));
        return Promise.resolve(jsonResponse(makeModel({ id: "model-new", ...w.body })));
      }
      return Promise.resolve(jsonResponse(opts.models ?? []));
    }
    if (url.includes("/api/admin/providers")) {
      return Promise.resolve(jsonResponse([makeProvider(opts.provider)]));
    }
    return Promise.resolve(jsonResponse({}));
  });
  return writes;
}

/** Selects one of the model editor's tabs by its visible name. */
async function openTab(name: string) {
  await userEvent.click(screen.getByRole("tab", { name: new RegExp(`^${name}`) }));
}
const saveBtn = () =>
  within(screen.getByRole("region", { name: "Inline editor" })).getByRole("button", {
    name: "Save",
  }) as HTMLButtonElement;
const maxRetriesInput = () => screen.getByLabelText("Retries before moving on") as HTMLInputElement;
const honorBox = () =>
  screen.getByRole("checkbox", {
    name: "Respect the provider's Retry-After and quota reset",
  }) as HTMLInputElement;
const afterMaxInput = () =>
  screen.getByLabelText("Longest wait to honour (seconds)") as HTMLInputElement;
const fixedRadio = () => screen.getByRole("radio", { name: "Fixed" }) as HTMLInputElement;
const jitterRadio = () =>
  screen.getByRole("radio", {
    name: "Exponential backoff with random jitter",
  }) as HTMLInputElement;
const outputRetriesInput = () => screen.getByLabelText("Output retries") as HTMLInputElement;
const fixedWaitInput = () => screen.getByLabelText("Fixed wait (seconds)") as HTMLInputElement;

async function openEdit(model: ModelResponse = makeModel()) {
  await screen.findByText(model.display_name);
  await userEvent.click(
    screen.getByRole("button", { name: new RegExp(`Actions for ${model.display_name}`) })
  );
  await userEvent.click(screen.getByRole("menuitem", { name: "Edit" }));
  await screen.findByDisplayValue(model.model_identifier);
}

async function openAdd() {
  await screen.findAllByText("OpenAI");
  await userEvent.click(screen.getByRole("button", { name: "Add model" }));
  await userEvent.type(await screen.findByLabelText("Model Identifier"), "gpt-5");
  await userEvent.type(screen.getByLabelText("Display Name"), "GPT-5");
}

async function retype(input: HTMLInputElement, text: string) {
  await userEvent.clear(input);
  if (text) await userEvent.type(input, text);
}

describe("ProvidersPage — the model's retry settings", () => {
  it("the Retries tab holds the five settings and their helper text, hidden until selected", async () => {
    routeModelWrite({ models: [makeModel()] });
    renderPage();
    await openEdit();

    const panel = document.getElementById("model-editor-panel-retries") as HTMLElement;
    expect(panel).not.toBeVisible();
    await openTab("Retries");
    expect(panel).toBeVisible();
    expect(maxRetriesInput().value).toBe("3");
    expect(honorBox().checked).toBe(true);
    expect(afterMaxInput().value).toBe("120");
    expect(jitterRadio().checked).toBe(true);
    expect(fixedWaitInput().value).toBe("5");
    expect(outputRetriesInput().value).toBe("2");
    expect(
      screen.getByText(
        "Retries before moving on, the Retry-After rule and the wait between retries apply to temporary failures (rate limited, overloaded, connection dropped). Permanent errors go straight to the next model in the list."
      )
    ).toBeTruthy();
  });

  it("an invalid value marks the Retries tab and blocks Save until fixed", async () => {
    routeModelWrite({ models: [makeModel()] });
    renderPage();
    await openEdit();
    await openTab("Retries");
    await retype(maxRetriesInput(), "21");
    expect(saveBtn()).toBeDisabled();
    expect(screen.getByRole("tab", { name: "Retries, has errors" })).toBeTruthy();
    expect(screen.getByText("Enter a whole number from 0 to 20.")).toBeVisible();

    await retype(maxRetriesInput(), "2");
    expect(screen.getByRole("tab", { name: "Retries" })).toBeTruthy();
    expect(saveBtn()).not.toBeDisabled();
  });

  it("the longest wait follows the checkbox, the fixed wait follows the radio", async () => {
    routeModelWrite({ models: [makeModel()] });
    renderPage();
    await openEdit();
    await openTab("Retries");

    expect(afterMaxInput()).not.toBeDisabled();
    await userEvent.click(honorBox());
    expect(afterMaxInput()).toBeDisabled();
    await userEvent.click(honorBox());
    expect(afterMaxInput()).not.toBeDisabled();

    expect(fixedWaitInput()).toBeDisabled();
    await userEvent.click(fixedRadio());
    expect(fixedWaitInput()).not.toBeDisabled();
    await userEvent.click(jitterRadio());
    expect(fixedWaitInput()).toBeDisabled();
  });

  it("create sends the six defaults", async () => {
    const writes = routeModelWrite({ models: [] });
    renderPage();
    await openAdd();
    await userEvent.click(saveBtn());

    await waitFor(() => expect(writes).toHaveLength(1));
    expect(writes[0].method).toBe("POST");
    expect(writes[0].body).toMatchObject({
      model_identifier: "gpt-5",
      display_name: "GPT-5",
      max_retries: 3,
      honor_retry_after: true,
      retry_after_max_seconds: 120,
      retry_wait_strategy: "exponential_jitter",
      retry_fixed_wait_seconds: 5,
      output_retries: 2,
    });
  });

  it("edit sends only the retry fields that changed", async () => {
    const writes = routeModelWrite({ models: [makeModel()] });
    renderPage();
    await openEdit();
    await openTab("Retries");
    await retype(maxRetriesInput(), "7");
    await userEvent.click(fixedRadio());
    await retype(fixedWaitInput(), "30");
    await userEvent.click(saveBtn());

    await waitFor(() => expect(writes).toHaveLength(1));
    expect(writes[0].method).toBe("PATCH");
    const retryKeys = Object.keys(writes[0].body).filter(
      (k) => k.startsWith("retry") || k === "max_retries" || k === "honor_retry_after"
    );
    expect(retryKeys.sort()).toEqual(
      ["max_retries", "retry_fixed_wait_seconds", "retry_wait_strategy"].sort()
    );
    expect(writes[0].body).toMatchObject({
      max_retries: 7,
      retry_wait_strategy: "fixed",
      retry_fixed_wait_seconds: 30,
    });
  });

  it("the output retries setting shows the stored value, is bounded 0-5, and patches alone", async () => {
    const writes = routeModelWrite({ models: [makeModel({ output_retries: 4 })] });
    renderPage();
    await openEdit(makeModel({ output_retries: 4 }));
    await openTab("Retries");
    expect(outputRetriesInput().value).toBe("4");

    await retype(outputRetriesInput(), "6");
    expect(screen.getByText("Enter a whole number from 0 to 5.")).toBeTruthy();
    expect(outputRetriesInput()).toHaveAttribute("aria-invalid", "true");
    expect(saveBtn()).toBeDisabled();
    await retype(outputRetriesInput(), "0");
    expect(screen.queryByText("Enter a whole number from 0 to 5.")).toBeNull();
    expect(saveBtn()).not.toBeDisabled();

    await userEvent.click(saveBtn());
    await waitFor(() => expect(writes).toHaveLength(1));
    expect(writes[0].method).toBe("PATCH");
    expect(writes[0].body).toMatchObject({ output_retries: 0 });
    expect(writes[0].body).not.toHaveProperty("max_retries");
  });

  it("an edit that leaves the retries alone sends none of them", async () => {
    const writes = routeModelWrite({ models: [makeModel()] });
    renderPage();
    await openEdit();
    await retype(screen.getByLabelText("Display Name") as HTMLInputElement, "GPT-4 Turbo");
    await userEvent.click(saveBtn());

    await waitFor(() => expect(writes).toHaveLength(1));
    for (const k of [
      "max_retries",
      "honor_retry_after",
      "retry_after_max_seconds",
      "retry_wait_strategy",
      "retry_fixed_wait_seconds",
      "output_retries",
    ]) {
      expect(writes[0].body).not.toHaveProperty(k);
    }
  });

  it("out-of-range input shows under its field and blocks Save; a disabled field never blocks", async () => {
    const writes = routeModelWrite({ models: [makeModel()] });
    renderPage();
    await openEdit();
    await openTab("Retries");

    await retype(maxRetriesInput(), "21");
    expect(screen.getByText("Enter a whole number from 0 to 20.")).toBeTruthy();
    expect(maxRetriesInput()).toHaveAttribute("aria-invalid", "true");
    expect(saveBtn()).toBeDisabled();
    await retype(maxRetriesInput(), "0");
    expect(screen.queryByText("Enter a whole number from 0 to 20.")).toBeNull();

    await retype(afterMaxInput(), "3601");
    expect(screen.getByText("Enter a whole number from 1 to 3600.")).toBeTruthy();
    expect(saveBtn()).toBeDisabled();
    // Unticking the box disables the input: its bad value no longer blocks,
    // and is not sent (the stored value stands).
    await userEvent.click(honorBox());
    expect(screen.queryByText("Enter a whole number from 1 to 3600.")).toBeNull();
    expect(saveBtn()).not.toBeDisabled();

    await userEvent.click(fixedRadio());
    await retype(fixedWaitInput(), "0");
    expect(screen.getByText("Enter a whole number from 1 to 300.")).toBeTruthy();
    expect(saveBtn()).toBeDisabled();
    await retype(fixedWaitInput(), "300");
    expect(saveBtn()).not.toBeDisabled();

    await userEvent.click(saveBtn());
    await waitFor(() => expect(writes).toHaveLength(1));
    expect(writes[0].body).toMatchObject({
      max_retries: 0,
      honor_retry_after: false,
      retry_wait_strategy: "fixed",
      retry_fixed_wait_seconds: 300,
    });
    expect(writes[0].body).not.toHaveProperty("retry_after_max_seconds");
  });

  it("a server RetrySettingError shows under the input its field names", async () => {
    routeModelWrite({
      models: [makeModel()],
      onWrite: () =>
        jsonResponse(
          {
            detail: {
              code: "out_of_range",
              field: "retry_after_max_seconds",
              message: "SERVER TEXT — never shown",
            },
          },
          422
        ),
    });
    renderPage();
    await openEdit();
    await openTab("Retries");
    await retype(afterMaxInput(), "600");
    // Leave the tab: the refusal must bring the admin back to it.
    await openTab("General");
    await userEvent.click(saveBtn());

    expect(await screen.findByText("Enter a whole number from 1 to 3600.")).toBeVisible();
    expect(screen.getByRole("tab", { name: "Retries, has errors" })).toHaveAttribute(
      "aria-selected",
      "true"
    );
    expect(afterMaxInput()).toHaveFocus();
    expect(afterMaxInput()).toHaveAttribute("aria-invalid", "true");
    expect(maxRetriesInput()).not.toHaveAttribute("aria-invalid");
    expect(screen.queryByText(/SERVER TEXT/)).toBeNull();
    // The band stays open with the draft intact.
    expect(afterMaxInput().value).toBe("600");

    // Editing the form clears the refusal.
    await retype(afterMaxInput(), "601");
    expect(screen.queryByText("Enter a whole number from 1 to 3600.")).toBeNull();
  });

  it("a list-shaped 422 shows a generic error, not a field error", async () => {
    routeModelWrite({
      models: [makeModel()],
      onWrite: () =>
        jsonResponse(
          {
            detail: [
              {
                type: "int_type",
                loc: ["body", "max_retries"],
                msg: "Input should be a valid integer",
                input: true,
              },
            ],
          },
          422
        ),
    });
    renderPage();
    await openEdit();
    await openTab("Retries");
    await retype(maxRetriesInput(), "4");
    await userEvent.click(saveBtn());

    expect(
      await screen.findByText(
        "The server could not accept these values. Check the fields and try again."
      )
    ).toBeTruthy();
    expect(maxRetriesInput()).not.toHaveAttribute("aria-invalid");
    expect(screen.queryByText(/valid integer/)).toBeNull();
  });

  it("an object-shaped 422 it does not recognise shows the generic error", async () => {
    routeModelWrite({
      models: [makeModel()],
      onWrite: () =>
        jsonResponse(
          { detail: { code: "something_new", field: "max_retries", message: "x" } },
          422
        ),
    });
    renderPage();
    await openEdit();
    await openTab("Retries");
    await retype(maxRetriesInput(), "4");
    await userEvent.click(saveBtn());

    expect(
      await screen.findByText(
        "The server could not accept these values. Check the fields and try again."
      )
    ).toBeTruthy();
    expect(screen.queryByText(/object Object/)).toBeNull();
    expect(maxRetriesInput()).not.toHaveAttribute("aria-invalid");
  });

  it("a dependent input's label dims with it", async () => {
    routeModelWrite({ models: [makeModel()] });
    renderPage();
    await openEdit();
    await openTab("Retries");
    const fixedLabel = screen.getByText("Fixed wait (seconds)");
    const afterLabel = screen.getByText("Longest wait to honour (seconds)");
    expect(fixedLabel.closest('[style*="opacity: 0.4"]')).not.toBeNull();
    expect(afterLabel.closest('[style*="opacity: 0.4"]')).toBeNull();
    await userEvent.click(fixedRadio());
    expect(fixedLabel.closest('[style*="opacity: 0.4"]')).toBeNull();
    await userEvent.click(honorBox());
    expect(afterLabel.closest('[style*="opacity: 0.4"]')).not.toBeNull();
  });

  it("the model list shows each model's retry count", async () => {
    routeModelWrite({
      models: [
        makeModel(),
        makeModel({ id: "m2", display_name: "Patient", model_identifier: "p", max_retries: 10 }),
        makeModel({ id: "m3", display_name: "Once", model_identifier: "o", max_retries: 1 }),
        makeModel({ id: "m4", display_name: "Never", model_identifier: "n", max_retries: 0 }),
      ],
    });
    renderPage();
    await screen.findByText("GPT-4");
    const table = screen.getByRole("table", { name: "Models" });
    expect(within(table).getByRole("columnheader", { name: "Retries" })).toBeTruthy();
    const row = (name: string) => screen.getByText(name).closest("tr") as HTMLElement;
    expect(within(row("GPT-4")).getByText("3 retries")).toBeTruthy();
    expect(within(row("Patient")).getByText("10 retries")).toBeTruthy();
    expect(within(row("Once")).getByText("1 retry")).toBeTruthy();
    expect(within(row("Never")).getByText("No retries")).toBeTruthy();
  });
});

// ---------------------------------------------------------------------------
// Max output tokens
// ---------------------------------------------------------------------------

const maxTokensInput = () =>
  screen.getByLabelText("Max output tokens (optional)") as HTMLInputElement;

describe("ProvidersPage — the model's max output tokens", () => {
  it("is empty with its helper text when the model has no cap", async () => {
    routeModelWrite({ models: [makeModel()] });
    renderPage();
    await openEdit();
    expect(maxTokensInput().value).toBe("");
    expect(maxTokensInput().placeholder).toBe("Provider default");
    expect(screen.getByText(/Empty uses the provider's default\./)).toBeTruthy();
  });

  it("create sends the number when set and omits it when empty", async () => {
    const writes = routeModelWrite({ models: [] });
    renderPage();
    await openAdd();
    await userEvent.click(saveBtn());
    await waitFor(() => expect(writes).toHaveLength(1));
    expect(writes[0].body).not.toHaveProperty("max_output_tokens");

    await userEvent.click(await screen.findByRole("button", { name: "Add model" }));
    await userEvent.type(await screen.findByLabelText("Model Identifier"), "gpt-6");
    await userEvent.type(screen.getByLabelText("Display Name"), "GPT-6");
    await userEvent.type(maxTokensInput(), "8192");
    await userEvent.click(saveBtn());
    await waitFor(() => expect(writes).toHaveLength(2));
    expect(writes[1].body).toMatchObject({ model_identifier: "gpt-6", max_output_tokens: 8192 });
  });

  it("edit sends the new number, sends null to clear it, and nothing when unchanged", async () => {
    const writes = routeModelWrite({ models: [makeModel({ max_output_tokens: 4096 })] });
    renderPage();
    await openEdit(makeModel({ max_output_tokens: 4096 }));
    expect(maxTokensInput().value).toBe("4096");
    await retype(maxTokensInput(), "");
    await userEvent.click(saveBtn());
    await waitFor(() => expect(writes).toHaveLength(1));
    expect(writes[0].body).toHaveProperty("max_output_tokens", null);
  });

  it("an unchanged cap is not sent", async () => {
    const writes = routeModelWrite({ models: [makeModel({ max_output_tokens: 4096 })] });
    renderPage();
    await openEdit(makeModel({ max_output_tokens: 4096 }));
    await retype(screen.getByLabelText("Display Name") as HTMLInputElement, "GPT-4 renamed");
    await userEvent.click(saveBtn());
    await waitFor(() => expect(writes).toHaveLength(1));
    expect(writes[0].body).not.toHaveProperty("max_output_tokens");
  });

  it("blocks Save on a value out of range, with an inline error, and marks its own tab only", async () => {
    routeModelWrite({ models: [makeModel()] });
    renderPage();
    await openEdit();
    await openTab("Limits");
    for (const bad of ["0", "1000001", "1.5", "8k", "8,000", "-3"]) {
      await retype(maxTokensInput(), bad);
      expect(saveBtn()).toBeDisabled();
      expect(
        screen.getByText("Enter a whole number from 1 to 1,000,000, or leave it empty.")
      ).toBeVisible();
      expect(maxTokensInput()).toHaveAttribute("aria-invalid", "true");
    }
    expect(screen.getByRole("tab", { name: "Limits & cost, has errors" })).toBeTruthy();
    expect(screen.getByRole("tab", { name: "Retries" })).toBeTruthy();
    await retype(maxTokensInput(), "1000000");
    expect(saveBtn()).not.toBeDisabled();
  });

  it("an unparsable entry never silently clears a stored cap", async () => {
    const writes = routeModelWrite({ models: [makeModel({ max_output_tokens: 4096 })] });
    renderPage();
    await openEdit(makeModel({ max_output_tokens: 4096 }));
    await retype(maxTokensInput(), "8k");
    expect(maxTokensInput().value).toBe("8k");
    expect(saveBtn()).toBeDisabled();
    await userEvent.click(saveBtn());
    expect(writes).toHaveLength(0);
  });

  it("a server refusal of the field shows under it", async () => {
    routeModelWrite({
      models: [makeModel()],
      onWrite: () =>
        jsonResponse(
          { detail: { code: "out_of_range", field: "max_output_tokens", message: "SERVER TEXT" } },
          422
        ),
    });
    renderPage();
    await openEdit();
    await retype(maxTokensInput(), "5000");
    await userEvent.click(saveBtn());
    // The server's own sentence (it names the rule: range, context window, thinking budget).
    expect(await screen.findByText("SERVER TEXT")).toBeVisible();
    expect(maxTokensInput().value).toBe("5000");
  });
});

// ---------------------------------------------------------------------------
// Max tool result size
// ---------------------------------------------------------------------------

const maxToolResultInput = () =>
  screen.getByLabelText("Max tool result size (optional)") as HTMLInputElement;

describe("ProvidersPage — the model's max tool result size", () => {
  it("is empty with the automatic helper text when the model has no limit", async () => {
    routeModelWrite({ models: [makeModel()] });
    renderPage();
    await openEdit();
    expect(maxToolResultInput().value).toBe("");
    expect(maxToolResultInput().placeholder).toBe("Automatic");
    expect(screen.getByText(/Empty = automatic: 5% of the model's context window/)).toBeTruthy();
  });

  it("create sends the number when set and omits it when empty", async () => {
    const writes = routeModelWrite({ models: [] });
    renderPage();
    await openAdd();
    await userEvent.click(saveBtn());
    await waitFor(() => expect(writes).toHaveLength(1));
    expect(writes[0].body).not.toHaveProperty("max_tool_result_chars");

    await userEvent.click(await screen.findByRole("button", { name: "Add model" }));
    await userEvent.type(await screen.findByLabelText("Model Identifier"), "gpt-6");
    await userEvent.type(screen.getByLabelText("Display Name"), "GPT-6");
    await userEvent.type(maxToolResultInput(), "20000");
    await userEvent.click(saveBtn());
    await waitFor(() => expect(writes).toHaveLength(2));
    expect(writes[1].body).toMatchObject({
      model_identifier: "gpt-6",
      max_tool_result_chars: 20000,
    });
  });

  it("edit sends null to clear it back to automatic", async () => {
    const writes = routeModelWrite({ models: [makeModel({ max_tool_result_chars: 20000 })] });
    renderPage();
    await openEdit(makeModel({ max_tool_result_chars: 20000 }));
    expect(maxToolResultInput().value).toBe("20000");
    await retype(maxToolResultInput(), "");
    await userEvent.click(saveBtn());
    await waitFor(() => expect(writes).toHaveLength(1));
    expect(writes[0].body).toHaveProperty("max_tool_result_chars", null);
  });

  it("an unchanged limit is not sent", async () => {
    const writes = routeModelWrite({ models: [makeModel({ max_tool_result_chars: 20000 })] });
    renderPage();
    await openEdit(makeModel({ max_tool_result_chars: 20000 }));
    await retype(screen.getByLabelText("Display Name") as HTMLInputElement, "renamed");
    await userEvent.click(saveBtn());
    await waitFor(() => expect(writes).toHaveLength(1));
    expect(writes[0].body).not.toHaveProperty("max_tool_result_chars");
  });

  it("blocks Save on a value out of range, with an inline error", async () => {
    routeModelWrite({ models: [makeModel()] });
    renderPage();
    await openEdit();
    await openTab("Limits");
    for (const bad of ["0", "1023", "4194305", "1.5", "20k", "20,000", "-3"]) {
      await retype(maxToolResultInput(), bad);
      expect(saveBtn()).toBeDisabled();
      expect(
        screen.getByText(
          "Enter a whole number from 1,024 to 4,194,304, or leave it empty for automatic."
        )
      ).toBeVisible();
      expect(maxToolResultInput()).toHaveAttribute("aria-invalid", "true");
    }
    expect(screen.getByRole("tab", { name: "Limits & cost, has errors" })).toBeTruthy();
    await retype(maxToolResultInput(), "1024");
    expect(saveBtn()).not.toBeDisabled();
  });

  it("a server refusal of the field shows its sentence under it", async () => {
    routeModelWrite({
      models: [makeModel()],
      onWrite: () =>
        jsonResponse(
          {
            detail: {
              code: "out_of_range",
              field: "max_tool_result_chars",
              message: "SERVER TEXT",
            },
          },
          422
        ),
    });
    renderPage();
    await openEdit();
    await retype(maxToolResultInput(), "5000");
    await userEvent.click(saveBtn());
    expect(await screen.findByText("SERVER TEXT")).toBeVisible();
    expect(maxToolResultInput().value).toBe("5000");
  });
});

// ---------------------------------------------------------------------------
// Thinking budget
// ---------------------------------------------------------------------------

const budgetInput = () =>
  screen.getByLabelText("Thinking budget (tokens, optional)") as HTMLInputElement;
const levelSelect = () => screen.getByLabelText("Thinking effort") as HTMLSelectElement;
const GEMINI = { id: "provider-1", name: "Gemini", kind: "google" as const };
const geminiModel = (o: Partial<ModelResponse> = {}) =>
  makeModel({
    model_identifier: "gemini-2.5-flash",
    display_name: "Flash",
    thinking_budget_supported: true,
    thinking_budget_unsupported_reason: null,
    ...o,
  });

describe("ProvidersPage — the model's thinking budget", () => {
  it("is disabled with the provider's reason when the model takes a level only", async () => {
    routeModelWrite({ models: [makeModel()] });
    renderPage();
    await openEdit();
    await openTab("Reasoning");
    expect(budgetInput()).toBeDisabled();
    expect(screen.getByText("This provider takes a thinking level only.")).toBeVisible();
  });

  it("is live with its helper text when the model takes a number", async () => {
    routeModelWrite({ provider: GEMINI, models: [geminiModel()] });
    renderPage();
    await openEdit(geminiModel());
    expect(budgetInput()).not.toBeDisabled();
    expect(budgetInput().value).toBe("");
    expect(screen.getByText(/the thinking effort is not sent/)).toBeTruthy();
  });

  it("add: disabled for a kind that takes a level only, live for one that takes a number", async () => {
    routeModelWrite({ models: [] });
    renderPage();
    await openAdd();
    expect(budgetInput()).toBeDisabled();
    cleanup();

    const writes = routeModelWrite({ provider: GEMINI, models: [] });
    renderPage();
    await screen.findAllByText("Gemini");
    await userEvent.click(screen.getByRole("button", { name: "Add model" }));
    await userEvent.type(await screen.findByLabelText("Model Identifier"), "gemini-2.5-pro");
    await userEvent.type(screen.getByLabelText("Display Name"), "Pro");
    expect(budgetInput()).not.toBeDisabled();
    await userEvent.click(saveBtn());
    await waitFor(() => expect(writes).toHaveLength(1));
    expect(writes[0].body).not.toHaveProperty("thinking_budget_tokens");

    await userEvent.click(await screen.findByRole("button", { name: "Add model" }));
    await userEvent.type(await screen.findByLabelText("Model Identifier"), "gemini-2.5-flash");
    await userEvent.type(screen.getByLabelText("Display Name"), "Flash");
    await userEvent.type(budgetInput(), "4096");
    await userEvent.click(saveBtn());
    await waitFor(() => expect(writes).toHaveLength(2));
    expect(writes[1].body).toMatchObject({ thinking_budget_tokens: 4096 });
  });

  it("edit sends the new number, null to clear, and nothing when unchanged", async () => {
    const stored = geminiModel({ thinking_budget_tokens: 2048 });
    const writes = routeModelWrite({ provider: GEMINI, models: [stored] });
    renderPage();
    await openEdit(stored);
    expect(budgetInput().value).toBe("2048");
    await retype(screen.getByLabelText("Display Name") as HTMLInputElement, "Renamed");
    await userEvent.click(saveBtn());
    await waitFor(() => expect(writes).toHaveLength(1));
    expect(writes[0].body).not.toHaveProperty("thinking_budget_tokens");

    await openEdit(stored);
    await retype(budgetInput(), "4096");
    await userEvent.click(saveBtn());
    await waitFor(() => expect(writes).toHaveLength(2));
    expect(writes[1].body).toHaveProperty("thinking_budget_tokens", 4096);

    await openEdit(stored);
    await retype(budgetInput(), "");
    await userEvent.click(saveBtn());
    await waitFor(() => expect(writes).toHaveLength(3));
    expect(writes[2].body).toHaveProperty("thinking_budget_tokens", null);
  });

  it("blocks Save on a value out of range, with an inline error", async () => {
    routeModelWrite({ provider: GEMINI, models: [geminiModel()] });
    renderPage();
    await openEdit(geminiModel());
    await openTab("Reasoning");
    for (const bad of ["0", "1000001", "1.5", "4k", "-2"]) {
      await retype(budgetInput(), bad);
      expect(saveBtn()).toBeDisabled();
      expect(
        screen.getByText("Enter a whole number from 1 to 1,000,000, or leave it empty.")
      ).toBeVisible();
      expect(budgetInput()).toHaveAttribute("aria-invalid", "true");
    }
    await retype(budgetInput(), "1000");
    expect(saveBtn()).not.toBeDisabled();
  });

  it("blocks Save on a budget with thinking Off, and clears when a level is picked", async () => {
    routeModelWrite({ provider: GEMINI, models: [geminiModel()] });
    renderPage();
    await openEdit(geminiModel());
    await openTab("Reasoning");
    await userEvent.type(budgetInput(), "1000");
    await userEvent.selectOptions(levelSelect(), "off");
    expect(saveBtn()).toBeDisabled();
    expect(
      screen.getByText("Thinking is off. Clear the thinking budget or pick a thinking level.")
    ).toBeVisible();
    await userEvent.selectOptions(levelSelect(), "low");
    expect(saveBtn()).not.toBeDisabled();
  });

  it("blocks Save while Max output tokens is not larger than the budget, under the cap", async () => {
    routeModelWrite({ provider: GEMINI, models: [geminiModel()] });
    renderPage();
    await openEdit(geminiModel());
    await openTab("Reasoning");
    await userEvent.type(budgetInput(), "4000");
    await userEvent.type(maxTokensInput(), "4000");
    expect(saveBtn()).toBeDisabled();
    // The refusal sits under Max output tokens, on the Limits tab: the tab says so.
    expect(tab("Limits & cost, has errors")).toBeTruthy();
    await openTab("Limits");
    expect(
      screen.getByText("Max output tokens (4000) must be larger than the thinking budget (4000).")
    ).toBeVisible();
    expect(maxTokensInput()).toHaveAttribute("aria-invalid", "true");
    await retype(maxTokensInput(), "4001");
    expect(saveBtn()).not.toBeDisabled();
  });

  it("an Anthropic budget under 1024 is blocked", async () => {
    const m = makeModel({
      model_identifier: "claude-sonnet-4-5",
      display_name: "Sonnet",
      thinking_budget_supported: true,
      thinking_budget_unsupported_reason: null,
    });
    routeModelWrite({ provider: { name: "Anthropic", kind: "anthropic" }, models: [m] });
    renderPage();
    await openEdit(m);
    await openTab("Reasoning");
    await userEvent.type(budgetInput(), "1023");
    expect(saveBtn()).toBeDisabled();
    expect(
      screen.getByText("An Anthropic thinking budget must be at least 1024 tokens.")
    ).toBeVisible();
    await retype(budgetInput(), "1024");
    expect(saveBtn()).not.toBeDisabled();
  });

  it("a server refusal shows under the budget field", async () => {
    routeModelWrite({
      provider: GEMINI,
      models: [geminiModel()],
      onWrite: () =>
        jsonResponse(
          {
            detail: {
              code: "thinking_budget_unsupported",
              field: "thinking_budget_tokens",
              message: "SERVER REASON",
            },
          },
          422
        ),
    });
    renderPage();
    await openEdit(geminiModel());
    await userEvent.type(budgetInput(), "2000");
    await userEvent.click(saveBtn());
    expect(await screen.findByText("SERVER REASON")).toBeVisible();
    expect(budgetInput().value).toBe("2000");
  });

  it("a stranded budget on a model that no longer takes one stays editable and can be cleared", async () => {
    const stranded = makeModel({ thinking_budget_tokens: 2048 }); // supported: false
    const writes = routeModelWrite({ models: [stranded] });
    renderPage();
    await openEdit(stranded);
    expect(budgetInput()).not.toBeDisabled();
    expect(budgetInput().value).toBe("2048");
    await retype(budgetInput(), "");
    await userEvent.click(saveBtn());
    await waitFor(() => expect(writes).toHaveLength(1));
    expect(writes[0].body).toHaveProperty("thinking_budget_tokens", null);
  });

  it("the server's refusal of a stranded budget is shown under the field", async () => {
    const stranded = makeModel({ thinking_budget_tokens: 2048 });
    routeModelWrite({
      models: [stranded],
      onWrite: () =>
        jsonResponse(
          {
            detail: {
              code: "thinking_budget_unsupported",
              field: "thinking_budget_tokens",
              message: "This provider takes a thinking level only. Clear the thinking budget.",
            },
          },
          422
        ),
    });
    renderPage();
    await openEdit(stranded);
    await userEvent.click(saveBtn());
    expect(
      await screen.findByText(
        "This provider takes a thinking level only. Clear the thinking budget."
      )
    ).toBeVisible();
  });
});

// ---------------------------------------------------------------------------
// The model editor's tabs
// ---------------------------------------------------------------------------

const tab = (name: RegExp | string) => screen.getByRole("tab", { name });
const panelOf = (key: string) =>
  document.getElementById(`model-editor-panel-${key}`) as HTMLElement;

describe("ProvidersPage — the model editor in tabs", () => {
  it("opens on General, with each tab holding its own fields in a hidden-until-selected panel", async () => {
    routeModelWrite({ models: [makeModel()] });
    renderPage();
    await openEdit();

    expect(screen.getAllByRole("tab").map((t) => t.textContent?.replace(/\s•.*$/, ""))).toEqual([
      "General",
      "Limits & cost",
      "Reasoning & inputs",
      "Retries",
    ]);
    expect(tab("General")).toHaveAttribute("aria-selected", "true");
    expect(tab("General")).toHaveAttribute("data-agent-id", "model-editor-tab-general");
    expect(tab("Retries")).toHaveAttribute("data-agent-id", "model-editor-tab-retries");

    const expected: Record<string, string[]> = {
      general: ["Model Identifier", "Display Name"],
      limits: [
        "Context Window (optional)",
        "Max output tokens (optional)",
        "Max tool result size (optional)",
        "Cost / 1k input ($)",
        "Cost / 1k output ($)",
      ],
      reasoning: ["Thinking effort", "Thinking budget (tokens, optional)"],
      retries: [
        "Retries before moving on",
        "Longest wait to honour (seconds)",
        "Fixed wait (seconds)",
        "Output retries",
      ],
    };
    for (const [key, labels] of Object.entries(expected)) {
      for (const label of labels) {
        expect(panelOf(key).contains(screen.getByLabelText(label))).toBe(true);
      }
    }
    expect(panelOf("reasoning").contains(screen.getByLabelText("Image"))).toBe(true);
    expect(panelOf("general")).toBeVisible();
    for (const key of ["limits", "reasoning", "retries"]) expect(panelOf(key)).not.toBeVisible();
    // A visible fields list follows the selection.
    await openTab("Limits");
    expect(panelOf("limits")).toBeVisible();
    expect(panelOf("general")).not.toBeVisible();
  });

  it("keeps every value through a tab switch, and Save sends all of them", async () => {
    const writes = routeModelWrite({ models: [makeModel()] });
    renderPage();
    await openEdit();
    await retype(screen.getByLabelText("Display Name") as HTMLInputElement, "Renamed");
    await openTab("Limits");
    await retype(maxTokensInput(), "4096");
    await openTab("Retries");
    await retype(maxRetriesInput(), "9");
    await openTab("General");
    expect((screen.getByLabelText("Display Name") as HTMLInputElement).value).toBe("Renamed");
    await openTab("Limits");
    expect(maxTokensInput().value).toBe("4096");
    await openTab("Retries");
    expect(maxRetriesInput().value).toBe("9");

    await userEvent.click(saveBtn());
    await waitFor(() => expect(writes).toHaveLength(1));
    expect(writes[0].body).toMatchObject({
      display_name: "Renamed",
      max_output_tokens: 4096,
      max_retries: 9,
    });
  });

  it("Add mode has the same four tabs, opening on General", async () => {
    routeModelWrite({ models: [] });
    renderPage();
    await openAdd();
    expect(screen.getAllByRole("tab")).toHaveLength(4);
    expect(tab("General")).toHaveAttribute("aria-selected", "true");
    expect(screen.getByRole("button", { name: "Discover" })).toBeVisible();
    await openTab("Reasoning");
    expect(screen.getByRole("checkbox", { name: "Image" })).toBeVisible();
  });

  it("a server refusal on another tab selects the first tab with an error and focuses the field", async () => {
    routeModelWrite({
      models: [makeModel()],
      onWrite: () =>
        jsonResponse(
          { detail: { code: "out_of_range", field: "max_output_tokens", message: "x" } },
          422
        ),
    });
    renderPage();
    await openEdit();
    await openTab("Limits");
    await retype(maxTokensInput(), "5000");
    await openTab("General");
    expect(tab("Limits & cost")).not.toHaveAccessibleName(/has errors/);

    await userEvent.click(saveBtn());
    await waitFor(() =>
      expect(tab("Limits & cost, has errors")).toHaveAttribute("aria-selected", "true")
    );
    expect(maxTokensInput()).toHaveFocus();
    expect(tab("General")).toHaveAttribute("aria-selected", "false");
  });

  it("marks General while the required display name is empty, and not before", async () => {
    routeModelWrite({ models: [makeModel()] });
    renderPage();
    await openEdit();
    expect(tab("General")).not.toHaveAccessibleName(/has errors/);
    await userEvent.clear(screen.getByLabelText("Display Name"));
    expect(tab("General, has errors")).toBeTruthy();
    expect(saveBtn()).toBeDisabled();
  });

  it("an error on a tab you are not on still shows its dot", async () => {
    routeModelWrite({ models: [makeModel()] });
    renderPage();
    await openEdit();
    await openTab("Retries");
    await retype(maxRetriesInput(), "21");
    await openTab("General");
    expect(tab("Retries, has errors")).toBeTruthy();
    expect(tab("Limits & cost")).toBeTruthy();
  });
});

describe("ProvidersPage — a refused budget on a model that takes none", () => {
  it("shows the server's message in the band's error line instead of hiding it", async () => {
    routeModelWrite({
      models: [makeModel()],
      onWrite: () =>
        jsonResponse(
          {
            detail: {
              code: "thinking_budget_unsupported",
              field: "thinking_budget_tokens",
              message: "SERVER BUDGET REASON",
            },
          },
          422
        ),
    });
    renderPage();
    await openEdit();
    await retype(screen.getByLabelText("Display Name") as HTMLInputElement, "Renamed");
    await userEvent.click(saveBtn());
    expect(await screen.findByText("SERVER BUDGET REASON")).toBeVisible();
    expect(screen.getByRole("tab", { name: "Reasoning & inputs" })).toBeTruthy();
  });
});
