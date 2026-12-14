/**
 * Sociable tests for ProviderNewPageInner — the route-page replacement for
 * `AddProviderModal`, with the provider kind.
 *
 * External seams mocked: fetch, next/navigation.
 */

import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ReactNode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AuthProvider } from "@/lib/auth";
import { PROVIDER_KINDS_FIXTURE } from "../_components/providerKinds.fixture";
import { ProviderNewPageInner } from "./ProviderNewPageInner";

const fetchStub = vi.hoisted(() => {
  const stub = vi.fn();
  vi.stubGlobal("fetch", stub);
  return stub;
});

const routerPush = vi.hoisted(() => vi.fn());
vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: routerPush }),
}));

process.env.NEXT_PUBLIC_API_URL = "http://localhost:8000";

function jsonResponse(data: unknown, status = 200): Response {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

/** GET …/kinds answers the fixture; POST …/providers answers 201 (or `postResponse`). */
function routeFetch(postResponse?: () => Response) {
  fetchStub.mockImplementation((url: string, init?: RequestInit) => {
    if (typeof url === "string" && url.endsWith("/api/admin/providers/kinds")) {
      return Promise.resolve(jsonResponse(PROVIDER_KINDS_FIXTURE));
    }
    if (
      typeof url === "string" &&
      url.endsWith("/api/admin/providers") &&
      init?.method === "POST"
    ) {
      return Promise.resolve(
        postResponse ? postResponse() : jsonResponse({ id: "p1", name: "x" }, 201)
      );
    }
    return Promise.resolve(jsonResponse([]));
  });
}

/** The bodies POSTed — the page also GETs the provider kinds on mount. */
function posts(): Record<string, unknown>[] {
  return fetchStub.mock.calls
    .filter(([, init]) => (init as RequestInit | undefined)?.method === "POST")
    .map(([, init]) => JSON.parse(String((init as RequestInit).body)));
}

function Wrapper({ children }: { children: ReactNode }) {
  return <AuthProvider>{children}</AuthProvider>;
}

function renderPage() {
  localStorage.setItem("collhive_token", "test-token");
  return render(
    <Wrapper>
      <ProviderNewPageInner />
    </Wrapper>
  );
}

const kindSelect = () => screen.getByLabelText("Kind") as HTMLSelectElement;
const baseUrl = () => screen.getByLabelText("Base URL") as HTMLInputElement;

/** Wait until GET …/kinds has resolved and the select carries its labels. */
async function kindsLoaded() {
  await waitFor(() => expect(kindSelect().options.length).toBe(PROVIDER_KINDS_FIXTURE.length));
}

beforeEach(() => {
  cleanup();
  fetchStub.mockReset();
  routerPush.mockReset();
  localStorage.clear();
  routeFetch();
});

describe("ProviderNewPageInner", () => {
  it("shows an inline error and does not submit when required fields are missing", async () => {
    renderPage();
    await kindsLoaded();
    await userEvent.click(screen.getByRole("button", { name: "Add Provider" }));
    expect(await screen.findByText(/Name and API key are required/i)).toBeTruthy();
    expect(posts()).toHaveLength(0);
  });

  it("submits the kind with the form and navigates to /admin/providers on success", async () => {
    renderPage();
    await kindsLoaded();

    await userEvent.type(screen.getByLabelText("Name"), "Anthropic");
    await userEvent.type(screen.getByLabelText("API Key"), "sk-ant-test");
    await userEvent.click(screen.getByRole("button", { name: "Add Provider" }));

    await vi.waitFor(() => expect(routerPush).toHaveBeenCalledWith("/admin/providers"));
    expect(posts()).toEqual([
      {
        name: "Anthropic",
        kind: "anthropic",
        base_url: "https://api.anthropic.com",
        api_key: "sk-ant-test",
      },
    ]);
  });

  it("Cancel navigates back to /admin/providers without submitting", async () => {
    renderPage();
    await userEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(routerPush).toHaveBeenCalledWith("/admin/providers");
    expect(posts()).toHaveLength(0);
  });
});

describe("ProviderNewPageInner — the Kind select", () => {
  it("comes first, labelled from GET /api/admin/providers/kinds", async () => {
    renderPage();
    await kindsLoaded();
    expect(Array.from(kindSelect().options).map((o) => o.textContent)).toEqual(
      PROVIDER_KINDS_FIXTURE.map((k) => k.label)
    );
    const fields = Array.from(document.querySelectorAll("input, select")).map((el) => el.id);
    expect(fields[0]).toBe("form-provider-kind");
  });

  it("is pre-selected from the typed name by the migration's rule, until the admin picks one", async () => {
    renderPage();
    await kindsLoaded();
    const name = screen.getByLabelText("Name");
    expect(kindSelect().value).toBe("openai_compatible");
    await userEvent.type(name, "Gemini");
    expect(kindSelect().value).toBe("google");
    await userEvent.clear(name);
    await userEvent.type(name, "anthropic");
    expect(kindSelect().value).toBe("anthropic");
    await userEvent.type(name, " (prod)");
    expect(kindSelect().value).toBe("openai_compatible");

    // Once picked, the name no longer moves it.
    await userEvent.selectOptions(kindSelect(), "groq");
    await userEvent.clear(name);
    await userEvent.type(name, "anthropic");
    expect(kindSelect().value).toBe("groq");
  });

  it("prefills Base URL with the kind's default while empty, and replaces only its own prefill", async () => {
    renderPage();
    await kindsLoaded();
    // openai_compatible has no default: empty, and its help says it is required.
    expect(baseUrl().value).toBe("");
    expect(screen.getByText(/Required — this kind has no default/)).toBeTruthy();

    await userEvent.selectOptions(kindSelect(), "anthropic");
    expect(baseUrl().value).toBe("https://api.anthropic.com");
    expect(screen.getByText(/Host only, as in the default/)).toBeTruthy();

    // An untouched prefill follows the next kind; a kind with no default clears it.
    await userEvent.selectOptions(kindSelect(), "groq");
    expect(baseUrl().value).toBe("https://api.groq.com");
    await userEvent.selectOptions(kindSelect(), "ollama");
    expect(baseUrl().value).toBe("");
  });

  it("never overwrites a Base URL the admin typed", async () => {
    renderPage();
    await kindsLoaded();
    await userEvent.type(baseUrl(), "https://my-proxy.example/v1");
    await userEvent.selectOptions(kindSelect(), "anthropic");
    expect(baseUrl().value).toBe("https://my-proxy.example/v1");

    // An edited prefill is typed text too.
    await userEvent.clear(baseUrl());
    await userEvent.selectOptions(kindSelect(), "google");
    expect(baseUrl().value).toBe("https://generativelanguage.googleapis.com");
    await userEvent.type(baseUrl(), "/x");
    await userEvent.selectOptions(kindSelect(), "anthropic");
    expect(baseUrl().value).toBe("https://generativelanguage.googleapis.com/x");
  });

  it("refuses a blank Base URL for a kind that requires one, with no request", async () => {
    renderPage();
    await kindsLoaded();
    await userEvent.selectOptions(kindSelect(), "ollama");
    await userEvent.type(screen.getByLabelText("Name"), "local");
    await userEvent.type(screen.getByLabelText("API Key"), "k");
    await userEvent.click(screen.getByRole("button", { name: "Add Provider" }));
    expect(await screen.findByText("Base URL is required for Ollama.")).toBeTruthy();
    expect(posts()).toHaveLength(0);
  });

  it("shows Org ID only for a kind it applies to, and never sends it otherwise", async () => {
    renderPage();
    await kindsLoaded();
    expect(screen.queryByLabelText("Org ID (optional)")).toBeNull();
    await userEvent.selectOptions(kindSelect(), "openai");
    await userEvent.type(screen.getByLabelText("Org ID (optional)"), "org-1");
    // Switching away hides it, and the typed value is not sent.
    await userEvent.selectOptions(kindSelect(), "anthropic");
    expect(screen.queryByLabelText("Org ID (optional)")).toBeNull();
    await userEvent.type(screen.getByLabelText("Name"), "A");
    await userEvent.type(screen.getByLabelText("API Key"), "k");
    await userEvent.click(screen.getByRole("button", { name: "Add Provider" }));
    await waitFor(() => expect(posts()).toHaveLength(1));
    expect(posts()[0]).not.toHaveProperty("org_id");
    expect(posts()[0].kind).toBe("anthropic");
  });

  it("puts the Model Discovery URL behind Advanced, with the kind's default as placeholder", async () => {
    renderPage();
    await kindsLoaded();
    expect(screen.queryByLabelText("Model Discovery URL (optional)")).toBeNull();
    const advanced = screen.getByRole("button", { name: "Advanced" });
    expect(advanced.getAttribute("aria-expanded")).toBe("false");
    await userEvent.click(advanced);
    expect(advanced.getAttribute("aria-expanded")).toBe("true");
    const discovery = () =>
      screen.getByLabelText("Model Discovery URL (optional)") as HTMLInputElement;
    // No Base URL typed yet: no placeholder.
    expect(discovery().placeholder).toBe("");

    await userEvent.selectOptions(kindSelect(), "google");
    expect(discovery().placeholder).toBe("https://generativelanguage.googleapis.com/v1beta/models");
    await userEvent.selectOptions(kindSelect(), "groq");
    expect(discovery().placeholder).toBe("https://api.groq.com/openai/v1/models");
    await userEvent.clear(baseUrl());
    await userEvent.type(baseUrl(), "http://vllm:8000/v1/");
    await userEvent.selectOptions(kindSelect(), "openai_compatible");
    expect(discovery().placeholder).toBe("http://vllm:8000/v1/models");

    await userEvent.selectOptions(kindSelect(), "huggingface");
    expect(discovery().placeholder).toBe("");
    expect(screen.getByText(/Hugging Face has no default model list/)).toBeTruthy();
  });

  it("shows the backend's 422 inline", async () => {
    routeFetch(() => jsonResponse({ detail: "base_url is required for kind 'vllm'" }, 422));
    renderPage();
    await kindsLoaded();
    await userEvent.selectOptions(kindSelect(), "anthropic");
    await userEvent.type(screen.getByLabelText("Name"), "A");
    await userEvent.type(screen.getByLabelText("API Key"), "k");
    await userEvent.click(screen.getByRole("button", { name: "Add Provider" }));
    expect(await screen.findByText(/base_url is required for kind 'vllm'/)).toBeTruthy();
    expect(routerPush).not.toHaveBeenCalled();
  });
});

// ── the eye toggle is a real, pre-existing
// product behaviour (from the retired AddProviderModal) — must not be
// silently dropped by the route migration.

describe("ProviderNewPageInner — API key visibility toggle (restored)", () => {
  it("toggles the API key field between password and text", async () => {
    renderPage();
    const keyInput = document.getElementById("form-provider-api-key") as HTMLInputElement;
    expect(keyInput).toHaveAttribute("type", "password");

    await userEvent.click(screen.getByRole("button", { name: "Show API key" }));
    expect(keyInput).toHaveAttribute("type", "text");

    await userEvent.click(screen.getByRole("button", { name: "Hide API key" }));
    expect(keyInput).toHaveAttribute("type", "password");
  });
});
