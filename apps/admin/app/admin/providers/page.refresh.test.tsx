/**
 * Sociable tests on the Providers page: the Add-model pick
 * pre-fills the limits a provider reports (every field stays editable), and
 * "Refresh from provider" / "Refresh all models" show the diff first, write
 * only the ticked fields, and report a model the provider no longer lists.
 *
 * External seams mocked: fetch, next/navigation. Everything else is real.
 */

import type {
  ModelRefreshPreview,
  ModelRefreshResult,
  ModelResponse,
  ProviderResponse,
} from "@collhive/types";
import { cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AuthProvider } from "@/lib/auth";
import { PROVIDER_KINDS_FIXTURE } from "./_components/providerKinds.fixture";
import ProvidersPage from "./page";

const fetchStub = vi.hoisted(() => {
  const stub = vi.fn();
  vi.stubGlobal("fetch", stub);
  return stub;
});

vi.mock("next/navigation", () => {
  const router = { push: vi.fn() };
  return { useRouter: () => router, usePathname: () => "/admin/providers" };
});

process.env.NEXT_PUBLIC_API_URL = "http://localhost:8000";

function jsonResponse(data: unknown, status = 200): Response {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function makeProvider(overrides: Partial<ProviderResponse> = {}): ProviderResponse {
  return {
    id: "provider-1",
    name: "OpenRouter",
    base_url: "https://openrouter.ai/api/v1",
    org_id: null,
    default_params: null,
    model_discovery_url: null,
    enabled: true,
    created_at: "2026-06-01T00:00:00Z",
    updated_at: "2026-06-01T00:00:00Z",
    kind: "openrouter",
    discovery_url_default: "https://openrouter.ai/api/v1/models",
    ...overrides,
  } as ProviderResponse;
}

function makeModel(overrides: Partial<ModelResponse> = {}): ModelResponse {
  return {
    id: "model-1",
    provider_id: "provider-1",
    model_identifier: "vendor/alpha",
    display_name: "Alpha",
    context_window: 100000,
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

const ALPHA_PREVIEW: ModelRefreshPreview = {
  provider_id: "provider-1",
  models: [
    {
      model_id: "model-1",
      model_identifier: "vendor/alpha",
      display_name: "Alpha",
      status: "changes",
      fields: [
        { field: "context_window", current: 100000, provider: 200000, source: "provider" },
        { field: "max_output_tokens", current: null, provider: 64000, source: "provider" },
        {
          field: "cost_per_1k_input_tokens",
          current: null,
          provider: "0.003",
          source: "provider",
        },
      ],
    },
  ],
};

function routeFetch(opts: {
  models: ModelResponse[];
  preview?: ModelRefreshPreview;
  result?: ModelRefreshResult;
  discovery?: unknown;
}) {
  fetchStub.mockImplementation((url: string, init?: RequestInit) => {
    const u = String(url);
    if (u.endsWith("/api/admin/providers/kinds")) {
      return Promise.resolve(jsonResponse(PROVIDER_KINDS_FIXTURE));
    }
    if (u.endsWith("/models/refresh-preview")) {
      return Promise.resolve(jsonResponse(opts.preview ?? ALPHA_PREVIEW));
    }
    if (u.endsWith("/models/refresh") && init?.method === "POST") {
      return Promise.resolve(
        jsonResponse(opts.result ?? { provider_id: "provider-1", models: [] })
      );
    }
    if (u.endsWith("/discover-models")) {
      return Promise.resolve(jsonResponse(opts.discovery ?? { models: [] }));
    }
    if (/\/api\/admin\/providers\/[^/?]+\/models/.test(u)) {
      return Promise.resolve(jsonResponse(opts.models));
    }
    if (u.includes("/api/admin/providers")) {
      return Promise.resolve(jsonResponse([makeProvider()]));
    }
    return Promise.resolve(jsonResponse({}));
  });
}

function callsTo(suffix: string): [string, RequestInit][] {
  return fetchStub.mock.calls.filter((c) => String(c[0]).endsWith(suffix)) as [
    string,
    RequestInit,
  ][];
}

function renderPage() {
  localStorage.setItem("collhive_token", "test-token");
  return render(
    <AuthProvider>
      <ProvidersPage />
    </AuthProvider>
  );
}

beforeEach(() => {
  cleanup();
  fetchStub.mockReset();
  localStorage.clear();
});

describe("Providers page — Refresh from provider", () => {
  it("shows the diff first, writes nothing until Apply, and sends only the ticked fields", async () => {
    routeFetch({
      models: [makeModel()],
      result: {
        provider_id: "provider-1",
        models: [
          {
            model_id: "model-1",
            model_identifier: "vendor/alpha",
            status: "applied",
            applied_fields: ["context_window", "cost_per_1k_input_tokens"],
          },
        ],
      },
    });
    renderPage();
    await screen.findByText("Alpha");

    await userEvent.click(screen.getByRole("button", { name: /Actions for Alpha/i }));
    await userEvent.click(await screen.findByRole("menuitem", { name: "Refresh from provider" }));

    // The diff: field, current, provider value.
    const panel = await screen.findByRole("region", { name: /Refresh from provider/i });
    expect(await within(panel).findByText("Context window")).toBeTruthy();
    expect(within(panel).getByText("100000")).toBeTruthy();
    expect(within(panel).getByText("200000")).toBeTruthy();
    expect(within(panel).getByText("0.003")).toBeTruthy();
    // Nothing is written yet.
    expect(callsTo("/models/refresh")).toHaveLength(0);
    expect(callsTo("/models/refresh-preview")).toHaveLength(1);
    expect(JSON.parse(String(callsTo("/models/refresh-preview")[0][1].body))).toEqual({
      model_ids: ["model-1"],
    });

    // Untick Max output tokens, apply.
    await userEvent.click(
      within(panel).getByRole("checkbox", { name: /Max output tokens to vendor\/alpha/ })
    );
    await userEvent.click(within(panel).getByRole("button", { name: "Apply 2 changes" }));

    await waitFor(() => expect(callsTo("/models/refresh")).toHaveLength(1));
    expect(JSON.parse(String(callsTo("/models/refresh")[0][1].body))).toEqual({
      models: [
        {
          model_id: "model-1",
          fields: [
            { field: "context_window", value: 200000 },
            { field: "cost_per_1k_input_tokens", value: "0.003" },
          ],
        },
      ],
    });
    // Apply re-seeds the band, which stays open; the panel closes.
    await waitFor(() =>
      expect(screen.queryByRole("region", { name: /Refresh from provider/i })).toBeNull()
    );
    expect(screen.getByRole("region", { name: "Inline editor" })).toBeTruthy();
  });

  it("'Refresh all models' previews every model of the provider and reports one the provider no longer lists", async () => {
    routeFetch({
      models: [
        makeModel(),
        makeModel({ id: "model-2", model_identifier: "vendor/gone", display_name: "Gone" }),
      ],
      preview: {
        provider_id: "provider-1",
        models: [
          ALPHA_PREVIEW.models[0],
          {
            model_id: "model-2",
            model_identifier: "vendor/gone",
            display_name: "Gone",
            status: "not_found",
            message: "Not found at the provider — left unchanged.",
            fields: [],
          },
        ],
      },
    });
    renderPage();
    await screen.findByText("Alpha");

    await userEvent.click(screen.getByRole("button", { name: "Refresh all models" }));
    const panel = await screen.findByRole("region", { name: /Refresh all models/i });
    expect(await within(panel).findByText(/Not found at the provider/)).toBeTruthy();
    expect(JSON.parse(String(callsTo("/models/refresh-preview")[0][1].body))).toEqual({
      model_ids: null,
    });
    // Only the changing model has tick boxes; the missing one is left alone.
    expect(within(panel).getAllByRole("checkbox")).toHaveLength(3);
  });

  it("offers Apply only while something is ticked", async () => {
    routeFetch({ models: [makeModel()] });
    renderPage();
    await screen.findByText("Alpha");
    await userEvent.click(screen.getByRole("button", { name: /Actions for Alpha/i }));
    await userEvent.click(await screen.findByRole("menuitem", { name: "Refresh from provider" }));
    const panel = await screen.findByRole("region", { name: /Refresh from provider/i });
    for (const box of await within(panel).findAllByRole("checkbox")) await userEvent.click(box);
    const apply = within(panel).getByRole("button", { name: "Apply" }) as HTMLButtonElement;
    expect(apply.disabled).toBe(true);
  });

  it("is also on the model's edit band, and disabled while that form has unsaved edits", async () => {
    routeFetch({ models: [makeModel()] });
    renderPage();
    await screen.findByText("Alpha");
    await userEvent.click(screen.getByRole("button", { name: /Actions for Alpha/i }));
    await userEvent.click(await screen.findByRole("menuitem", { name: "Edit" }));

    const button = (await screen.findByRole("button", {
      name: "Refresh from provider",
    })) as HTMLButtonElement;
    expect(button.disabled).toBe(false);

    await userEvent.type(screen.getByDisplayValue("Alpha"), " 2");
    expect(button.disabled).toBe(true);
    expect(screen.getAllByText(/Save or cancel your edits/).length).toBeGreaterThan(0);
  });
});

describe("Providers page — Add model pre-fills the reported limits", () => {
  it("fills context window, max output and costs from the picked model and keeps them editable", async () => {
    routeFetch({
      models: [],
      discovery: {
        models: [
          {
            id: "vendor/alpha",
            display_name: null,
            already_added: false,
            context_window: 200000,
            max_output_tokens: 64000,
            cost_per_1k_input_tokens: "0.003",
            cost_per_1k_output_tokens: "0.015",
            known_fields: [],
          },
        ],
      },
    });
    renderPage();
    await screen.findAllByText("OpenRouter");
    await userEvent.click(screen.getByRole("button", { name: "Add model" }));
    await userEvent.click(await screen.findByRole("button", { name: "Discover" }));
    await userEvent.click(await screen.findByRole("button", { name: /vendor\/alpha/ }));

    expect((screen.getByLabelText("Context Window (optional)") as HTMLInputElement).value).toBe(
      "200000"
    );
    expect((screen.getByLabelText(/Max output tokens/) as HTMLInputElement).value).toBe("64000");
    expect((screen.getByLabelText("Cost / 1k input ($)") as HTMLInputElement).value).toBe("0.003");
    expect((screen.getByLabelText("Cost / 1k output ($)") as HTMLInputElement).value).toBe("0.015");
    expect(screen.getByRole("status").textContent).toMatch(/Filled from the provider/);

    // Still editable.
    const ctx = screen.getByLabelText("Context Window (optional)");
    await userEvent.clear(ctx);
    await userEvent.type(ctx, "128000");
    expect((ctx as HTMLInputElement).value).toBe("128000");
  });

  it("for Ollama makes the one limits call for the picked model and says when it fails", async () => {
    fetchStub.mockImplementation((url: string) => {
      const u = String(url);
      if (u.endsWith("/api/admin/providers/kinds"))
        return Promise.resolve(jsonResponse(PROVIDER_KINDS_FIXTURE));
      if (u.endsWith("/discover-models"))
        return Promise.resolve(
          jsonResponse({ models: [{ id: "llama3:8b", already_added: false }] })
        );
      if (u.endsWith("/model-limits"))
        return Promise.resolve(
          jsonResponse({
            id: "llama3:8b",
            already_added: false,
            context_window: null,
            limits_error: "Ollama did not answer within 10 s",
          })
        );
      if (/\/api\/admin\/providers\/[^/?]+\/models/.test(u))
        return Promise.resolve(jsonResponse([]));
      return Promise.resolve(
        jsonResponse([makeProvider({ kind: "ollama", name: "Local Ollama" })])
      );
    });
    renderPage();
    await screen.findAllByText("Local Ollama");
    await userEvent.click(screen.getByRole("button", { name: "Add model" }));
    await userEvent.click(await screen.findByRole("button", { name: "Discover" }));
    await userEvent.click(await screen.findByRole("button", { name: /llama3:8b/ }));

    expect(callsTo("/model-limits")).toHaveLength(1);
    expect(JSON.parse(String(callsTo("/model-limits")[0][1].body))).toEqual({
      model_identifier: "llama3:8b",
    });
    expect(await screen.findByRole("status")).toHaveTextContent(
      /Ollama did not answer within 10 s/
    );
    expect((screen.getByLabelText("Model Identifier") as HTMLInputElement).value).toBe("llama3:8b");
  });
});

describe("Providers page — refresh preview rows and failures", () => {
  it("starts known-table rows UNticked and applies only what is ticked", async () => {
    routeFetch({
      models: [makeModel()],
      preview: {
        provider_id: "provider-1",
        models: [
          {
            model_id: "model-1",
            model_identifier: "vendor/alpha",
            display_name: "Alpha",
            status: "changes",
            fields: [
              { field: "context_window", current: 100000, provider: 200000, source: "provider" },
              {
                field: "max_output_tokens",
                current: null,
                provider: 16384,
                source: "known_models",
              },
            ],
          },
        ],
      },
    });
    renderPage();
    await screen.findByText("Alpha");
    await userEvent.click(screen.getByRole("button", { name: /Actions for Alpha/i }));
    await userEvent.click(await screen.findByRole("menuitem", { name: "Refresh from provider" }));
    const panel = await screen.findByRole("region", { name: /Refresh from provider/i });

    const known = (await within(panel).findByRole("checkbox", {
      name: /Max output tokens to vendor\/alpha/,
    })) as HTMLInputElement;
    expect(known.checked).toBe(false);
    expect(within(panel).getByText("known value")).toBeTruthy();

    await userEvent.click(within(panel).getByRole("button", { name: "Apply 1 change" }));
    await waitFor(() => expect(callsTo("/models/refresh")).toHaveLength(1));
    expect(JSON.parse(String(callsTo("/models/refresh")[0][1].body))).toEqual({
      models: [{ model_id: "model-1", fields: [{ field: "context_window", value: 200000 }] }],
    });
  });

  it("offers Retry when the preview fails", async () => {
    let previews = 0;
    fetchStub.mockImplementation((url: string) => {
      const u = String(url);
      if (u.endsWith("/api/admin/providers/kinds"))
        return Promise.resolve(jsonResponse(PROVIDER_KINDS_FIXTURE));
      if (u.endsWith("/models/refresh-preview")) {
        previews += 1;
        return Promise.resolve(
          previews === 1 ? jsonResponse({ detail: "boom" }, 502) : jsonResponse(ALPHA_PREVIEW)
        );
      }
      if (/\/api\/admin\/providers\/[^/?]+\/models/.test(u))
        return Promise.resolve(jsonResponse([makeModel()]));
      return Promise.resolve(jsonResponse([makeProvider()]));
    });
    renderPage();
    await screen.findByText("Alpha");
    await userEvent.click(screen.getByRole("button", { name: /Actions for Alpha/i }));
    await userEvent.click(await screen.findByRole("menuitem", { name: "Refresh from provider" }));
    const panel = await screen.findByRole("region", { name: /Refresh from provider/i });
    await userEvent.click(await within(panel).findByRole("button", { name: "Retry" }));
    expect(await within(panel).findByText("Context window")).toBeTruthy();
  });

  it("shows a model it could not check as not checked, not as not found", async () => {
    routeFetch({
      models: [makeModel()],
      preview: {
        provider_id: "provider-1",
        models: [
          {
            model_id: "model-1",
            model_identifier: "vendor/alpha",
            display_name: "Alpha",
            status: "not_checked",
            message: "Not checked: the provider's model list was too long to read in full",
            fields: [],
          },
        ],
      },
    });
    renderPage();
    await screen.findByText("Alpha");
    await userEvent.click(screen.getByRole("button", { name: /Actions for Alpha/i }));
    await userEvent.click(await screen.findByRole("menuitem", { name: "Refresh from provider" }));
    const panel = await screen.findByRole("region", { name: /Refresh from provider/i });
    expect(await within(panel).findByText(/Not checked/)).toBeTruthy();
    expect(within(panel).queryByText(/Not found at the provider/)).toBeNull();
  });

  it("an edit-band refresh is not reverted by the next Save", async () => {
    const model = makeModel();
    fetchStub.mockImplementation((url: string, init?: RequestInit) => {
      const u = String(url);
      if (u.endsWith("/api/admin/providers/kinds"))
        return Promise.resolve(jsonResponse(PROVIDER_KINDS_FIXTURE));
      if (u.endsWith("/models/refresh-preview"))
        return Promise.resolve(jsonResponse(ALPHA_PREVIEW));
      if (u.endsWith("/models/refresh") && init?.method === "POST") {
        model.context_window = 200000; // the server now holds the refreshed value
        return Promise.resolve(
          jsonResponse({
            provider_id: "provider-1",
            models: [
              {
                model_id: "model-1",
                model_identifier: "vendor/alpha",
                status: "applied",
                applied_fields: ["context_window"],
              },
            ],
          })
        );
      }
      if (u.endsWith("/models/model-1") && init?.method === "PATCH") {
        return Promise.resolve(jsonResponse({ ...model, ...JSON.parse(String(init.body)) }));
      }
      if (/\/api\/admin\/providers\/[^/?]+\/models/.test(u))
        return Promise.resolve(jsonResponse([model]));
      return Promise.resolve(jsonResponse([makeProvider()]));
    });
    renderPage();
    await screen.findByText("Alpha");
    await userEvent.click(screen.getByRole("button", { name: /Actions for Alpha/i }));
    await userEvent.click(await screen.findByRole("menuitem", { name: "Edit" }));
    await userEvent.click(await screen.findByRole("button", { name: "Refresh from provider" }));
    const panel = await screen.findByRole("region", { name: /Refresh from provider/i });
    await userEvent.click(await within(panel).findByRole("button", { name: /^Apply \d+ change/ }));
    await waitFor(() =>
      expect(screen.queryByRole("region", { name: /Refresh from provider/i })).toBeNull()
    );

    // The band shows the refreshed value ...
    await waitFor(() =>
      expect((screen.getByLabelText("Context Window (optional)") as HTMLInputElement).value).toBe(
        "200000"
      )
    );
    // ... and the next Save carries it, instead of reverting to the old one.
    const name = screen.getByDisplayValue("Alpha");
    await userEvent.clear(name);
    await userEvent.type(name, "Alpha 2");
    await userEvent.click(
      within(screen.getByRole("region", { name: "Inline editor" })).getByRole("button", {
        name: "Save",
      })
    );
    await waitFor(() =>
      expect(callsTo("/models/model-1").some((c) => c[1]?.method === "PATCH")).toBe(true)
    );
    const patch = callsTo("/models/model-1").find((c) => c[1]?.method === "PATCH");
    expect(JSON.parse(String(patch?.[1].body)).context_window).toBe(200000);
  });

  it("links the disabled Refresh button to the reason it is disabled", async () => {
    routeFetch({ models: [makeModel()] });
    renderPage();
    await screen.findByText("Alpha");
    await userEvent.click(screen.getByRole("button", { name: /Actions for Alpha/i }));
    await userEvent.click(await screen.findByRole("menuitem", { name: "Edit" }));
    await userEvent.type(screen.getByDisplayValue("Alpha"), " 2");
    const button = screen.getByRole("button", { name: "Refresh from provider" });
    const reasonId = button.getAttribute("aria-describedby");
    expect(reasonId).toBeTruthy();
    expect(document.getElementById(String(reasonId))?.textContent).toMatch(/Save or cancel/);
  });
});

describe("Providers page — Add model pick", () => {
  function ollamaRoute(limits: Promise<Response>) {
    fetchStub.mockImplementation((url: string) => {
      const u = String(url);
      if (u.endsWith("/api/admin/providers/kinds"))
        return Promise.resolve(jsonResponse(PROVIDER_KINDS_FIXTURE));
      if (u.endsWith("/discover-models"))
        return Promise.resolve(
          jsonResponse({ models: [{ id: "llama3:8b", already_added: false }] })
        );
      if (u.endsWith("/model-limits")) return limits;
      if (/\/api\/admin\/providers\/[^/?]+\/models/.test(u))
        return Promise.resolve(jsonResponse([]));
      return Promise.resolve(
        jsonResponse([makeProvider({ kind: "ollama", name: "Local Ollama" })])
      );
    });
  }

  it("keeps what was typed during the Ollama lookup and shows it is busy", async () => {
    let resolveLimits: (r: Response) => void = () => {};
    ollamaRoute(new Promise<Response>((r) => (resolveLimits = r)));
    renderPage();
    await screen.findAllByText("Local Ollama");
    await userEvent.click(screen.getByRole("button", { name: "Add model" }));
    await userEvent.click(await screen.findByRole("button", { name: "Discover" }));
    await userEvent.click(await screen.findByRole("button", { name: /llama3:8b/ }));

    expect(await screen.findByText(/Reading this model's limits/)).toBeTruthy();
    await userEvent.type(screen.getByLabelText("Display Name"), "My Llama");

    resolveLimits(jsonResponse({ id: "llama3:8b", already_added: false, context_window: 8192 }));
    await waitFor(() =>
      expect((screen.getByLabelText("Context Window (optional)") as HTMLInputElement).value).toBe(
        "8192"
      )
    );
    expect((screen.getByLabelText("Display Name") as HTMLInputElement).value).toBe("My Llama");
    expect(screen.queryByText(/Reading this model's limits/)).toBeNull();
  });

  it("says which fields came from the provider and which from the known-models table", async () => {
    routeFetch({
      models: [],
      discovery: {
        models: [
          {
            id: "gpt-4o",
            already_added: false,
            context_window: 128000,
            max_output_tokens: 16384,
            cost_per_1k_input_tokens: "0.0025",
            cost_per_1k_output_tokens: "0.01",
            known_fields: [
              "max_output_tokens",
              "cost_per_1k_input_tokens",
              "cost_per_1k_output_tokens",
            ],
          },
        ],
      },
    });
    renderPage();
    await screen.findAllByText("OpenRouter");
    await userEvent.click(screen.getByRole("button", { name: "Add model" }));
    await userEvent.click(await screen.findByRole("button", { name: "Discover" }));
    await userEvent.click(await screen.findByRole("button", { name: /gpt-4o/ }));
    expect(screen.getByRole("status").textContent).toBe(
      "Filled from the provider: Context window; from CollHive's known-models table: Max output tokens, Cost / 1k input, Cost / 1k output. Check them before saving."
    );
  });
});

describe("Providers page — unsaved edits block every refresh entry point", () => {
  const REASON = /Save or cancel your edits before refreshing/;

  it("disables 'Refresh all models' and every row's 'Refresh from provider' while the band is dirty", async () => {
    routeFetch({
      models: [
        makeModel(),
        makeModel({ id: "model-2", model_identifier: "vendor/beta", display_name: "Beta" }),
      ],
    });
    renderPage();
    await screen.findByText("Alpha");
    await userEvent.click(screen.getByRole("button", { name: /Actions for Alpha/i }));
    await userEvent.click(await screen.findByRole("menuitem", { name: "Edit" }));
    await userEvent.type(screen.getByDisplayValue("Alpha"), " 2");

    const all = screen.getByRole("button", { name: "Refresh all models" }) as HTMLButtonElement;
    expect(all.disabled).toBe(true);
    const reasonId = all.getAttribute("aria-describedby");
    expect(reasonId).toBeTruthy();
    expect(document.getElementById(String(reasonId))?.textContent).toMatch(REASON);

    // Another row's menu item (the dirty draft belongs to Alpha).
    await userEvent.click(screen.getByRole("button", { name: /Actions for Beta/i }));
    const item = await screen.findByRole("menuitem", { name: "Refresh from provider" });
    expect(item.getAttribute("aria-disabled")).toBe("true");
    await userEvent.click(item);
    expect(callsTo("/models/refresh-preview")).toHaveLength(0);
    expect(screen.queryByRole("region", { name: /Refresh/i })).toBeNull();
  });

  it("enables them again once the band is clean", async () => {
    routeFetch({ models: [makeModel()] });
    renderPage();
    await screen.findByText("Alpha");
    await userEvent.click(screen.getByRole("button", { name: /Actions for Alpha/i }));
    await userEvent.click(await screen.findByRole("menuitem", { name: "Edit" }));
    expect(
      (screen.getByRole("button", { name: "Refresh all models" }) as HTMLButtonElement).disabled
    ).toBe(false);
  });
});

describe("Providers page — one model's refresh opens inside its edit band", () => {
  async function openRowRefresh(name = "Alpha") {
    await userEvent.click(screen.getByRole("button", { name: new RegExp(`Actions for ${name}`) }));
    await userEvent.click(await screen.findByRole("menuitem", { name: "Refresh from provider" }));
  }

  it("the row menu opens that model's band with the panel above the tab strip, on General", async () => {
    routeFetch({ models: [makeModel()] });
    renderPage();
    await screen.findByText("Alpha");
    await openRowRefresh();

    const band = await screen.findByRole("region", { name: "Inline editor" });
    const panel = await within(band).findByRole("region", { name: /Refresh from provider/i });
    const tabs = within(band).getByRole("tablist");
    expect(panel.compareDocumentPosition(tabs) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(within(band).getByRole("tab", { name: "General" })).toHaveAttribute(
      "aria-selected",
      "true"
    );
    expect(callsTo("/models/refresh-preview")).toHaveLength(1);
    // Nothing is shown above the table: that spot is for "Refresh all models".
    expect(screen.getAllByRole("region", { name: /Refresh from provider/i })).toHaveLength(1);
  });

  it("the band's own button opens the same panel; closing the panel leaves the band open", async () => {
    routeFetch({ models: [makeModel()] });
    renderPage();
    await screen.findByText("Alpha");
    await userEvent.click(screen.getByRole("button", { name: /Actions for Alpha/i }));
    await userEvent.click(await screen.findByRole("menuitem", { name: "Edit" }));
    await userEvent.click(await screen.findByRole("button", { name: "Refresh from provider" }));

    const panel = await screen.findByRole("region", { name: /Refresh from provider/i });
    expect(screen.getByRole("region", { name: "Inline editor" }).contains(panel)).toBe(true);
    await userEvent.click(within(panel).getByRole("button", { name: "Close" }));
    expect(screen.queryByRole("region", { name: /Refresh from provider/i })).toBeNull();
    expect(screen.getByRole("region", { name: "Inline editor" })).toBeTruthy();
  });

  it("Apply re-seeds the band from the saved row, keeps it open and closes the panel", async () => {
    const model = makeModel();
    fetchStub.mockImplementation((url: string, init?: RequestInit) => {
      const u = String(url);
      if (u.endsWith("/api/admin/providers/kinds"))
        return Promise.resolve(jsonResponse(PROVIDER_KINDS_FIXTURE));
      if (u.endsWith("/models/refresh-preview"))
        return Promise.resolve(jsonResponse(ALPHA_PREVIEW));
      if (u.endsWith("/models/refresh") && init?.method === "POST") {
        model.context_window = 200000;
        return Promise.resolve(
          jsonResponse({
            provider_id: "provider-1",
            models: [
              {
                model_id: "model-1",
                model_identifier: "vendor/alpha",
                status: "applied",
                applied_fields: ["context_window"],
              },
            ],
          })
        );
      }
      if (/\/api\/admin\/providers\/[^/?]+\/models/.test(u))
        return Promise.resolve(jsonResponse([model]));
      return Promise.resolve(jsonResponse([makeProvider()]));
    });
    renderPage();
    await screen.findByText("Alpha");
    await openRowRefresh();
    const panel = await screen.findByRole("region", { name: /Refresh from provider/i });
    await userEvent.click(await within(panel).findByRole("button", { name: /^Apply \d+ change/ }));

    await waitFor(() =>
      expect(screen.queryByRole("region", { name: /Refresh from provider/i })).toBeNull()
    );
    const band = screen.getByRole("region", { name: "Inline editor" });
    await userEvent.click(within(band).getByRole("tab", { name: /^Limits/ }));
    expect((screen.getByLabelText("Context Window (optional)") as HTMLInputElement).value).toBe(
      "200000"
    );
    // The re-seeded band is clean: its own Refresh button is enabled again.
    await userEvent.click(within(band).getByRole("tab", { name: "General" }));
    expect(
      (within(band).getByRole("button", { name: "Refresh from provider" }) as HTMLButtonElement)
        .disabled
    ).toBe(false);
  });

  it("keeps the panel (and its message) when the server refused a model", async () => {
    routeFetch({
      models: [makeModel()],
      result: {
        provider_id: "provider-1",
        models: [
          {
            model_id: "model-1",
            model_identifier: "vendor/alpha",
            status: "refused",
            message: "The provider's value changed.",
          },
        ],
      },
    });
    renderPage();
    await screen.findByText("Alpha");
    await openRowRefresh();
    const panel = await screen.findByRole("region", { name: /Refresh from provider/i });
    await userEvent.click(await within(panel).findByRole("button", { name: /^Apply \d+ change/ }));
    expect(await within(panel).findByText(/The provider's value changed/)).toBeTruthy();
    expect(screen.getByRole("region", { name: "Inline editor" })).toBeTruthy();
  });

  it("'Refresh all models' stays above the table, outside any band", async () => {
    routeFetch({ models: [makeModel()] });
    renderPage();
    await screen.findByText("Alpha");
    await userEvent.click(screen.getByRole("button", { name: "Refresh all models" }));
    const panel = await screen.findByRole("region", { name: /Refresh all models/i });
    expect(screen.queryByRole("region", { name: "Inline editor" })).toBeNull();
    expect(panel).toBeTruthy();
  });

  it("another model's Edit closes the first band and its panel", async () => {
    routeFetch({
      models: [
        makeModel(),
        makeModel({ id: "model-2", model_identifier: "vendor/beta", display_name: "Beta" }),
      ],
    });
    renderPage();
    await screen.findByText("Alpha");
    await openRowRefresh("Alpha");
    await screen.findByRole("region", { name: /Refresh from provider/i });
    await userEvent.click(screen.getByRole("button", { name: /Actions for Beta/i }));
    await userEvent.click(await screen.findByRole("menuitem", { name: "Edit" }));
    expect(screen.queryByRole("region", { name: /Refresh from provider/i })).toBeNull();
    expect(screen.getAllByRole("region", { name: "Inline editor" })).toHaveLength(1);
    expect(screen.getByDisplayValue("Beta")).toBeTruthy();
  });
});

describe("Providers page — refresh draft guards", () => {
  const REASON = /Save or cancel your edits before refreshing/;

  it("a dirty Add-model draft blocks a row's Refresh, and the draft survives", async () => {
    routeFetch({ models: [makeModel()] });
    renderPage();
    await screen.findByText("Alpha");
    await userEvent.click(screen.getByRole("button", { name: "Add model" }));
    await userEvent.type(await screen.findByLabelText("Model Identifier"), "gpt-9");

    await userEvent.click(screen.getByRole("button", { name: /Actions for Alpha/i }));
    const item = await screen.findByRole("menuitem", { name: "Refresh from provider" });
    expect(item.getAttribute("aria-disabled")).toBe("true");
    expect(item.textContent + (item.getAttribute("title") ?? "")).toBeTruthy();
    await userEvent.click(item);
    expect(callsTo("/models/refresh-preview")).toHaveLength(0);
    expect((screen.getByLabelText("Model Identifier") as HTMLInputElement).value).toBe("gpt-9");
    expect(
      (screen.getByRole("button", { name: "Refresh all models" }) as HTMLButtonElement).disabled
    ).toBe(true);
    expect(document.body.textContent).toMatch(REASON);
  });

  it("Apply is disabled with its reason while the band has edits typed after the panel opened", async () => {
    routeFetch({ models: [makeModel()] });
    renderPage();
    await screen.findByText("Alpha");
    await userEvent.click(screen.getByRole("button", { name: /Actions for Alpha/i }));
    await userEvent.click(await screen.findByRole("menuitem", { name: "Refresh from provider" }));
    const panel = await screen.findByRole("region", { name: /Refresh from provider/i });
    const apply = await within(panel).findByRole("button", { name: /^Apply \d+ change/ });
    expect((apply as HTMLButtonElement).disabled).toBe(false);

    const name = screen.getByLabelText("Display Name");
    await userEvent.type(name, " 2");
    expect((apply as HTMLButtonElement).disabled).toBe(true);
    expect(apply).toHaveAccessibleDescription("Save or cancel your edits before applying.");
    await userEvent.type(name, "{Backspace}{Backspace}");
    expect((apply as HTMLButtonElement).disabled).toBe(false);
  });

  it("Tab from the panel's last control reaches the tab strip; Escape closes only the panel", async () => {
    routeFetch({ models: [makeModel()] });
    renderPage();
    await screen.findByText("Alpha");
    await userEvent.click(screen.getByRole("button", { name: /Actions for Alpha/i }));
    await userEvent.click(await screen.findByRole("menuitem", { name: "Refresh from provider" }));
    const panel = await screen.findByRole("region", { name: /Refresh from provider/i });
    const apply = await within(panel).findByRole("button", { name: /^Apply \d+ change/ });
    apply.focus();
    await userEvent.tab();
    expect(screen.getByRole("tab", { name: "General" })).toHaveFocus();

    apply.focus();
    await userEvent.keyboard("{Escape}");
    expect(screen.queryByRole("region", { name: /Refresh from provider/i })).toBeNull();
    expect(screen.getByRole("region", { name: "Inline editor" })).toBeTruthy();
  });

  it("a band opens with focus on its first editable field", async () => {
    routeFetch({ models: [makeModel()] });
    renderPage();
    await screen.findByText("Alpha");
    await userEvent.click(screen.getByRole("button", { name: "Add model" }));
    await waitFor(() => expect(screen.getByLabelText("Model Identifier")).toHaveFocus());
    await userEvent.click(screen.getByRole("button", { name: "Cancel" }));
    await userEvent.click(screen.getByRole("button", { name: /Actions for Alpha/i }));
    await userEvent.click(await screen.findByRole("menuitem", { name: "Edit" }));
    await waitFor(() => expect(screen.getByLabelText("Display Name")).toHaveFocus());
  });
});
