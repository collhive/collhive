/**
 * The page-wide shared model list (`lib/
 * sharedResource.ts`): one fetch for every ModelSelect; stale-while-
 * revalidate — a picker mounting with none mounted revalidates in the
 * background, a failed load is retried on the next mount, and an explicit
 * invalidation or an Admin Assistant navigation makes every mounted picker
 * refetch, keeping its current list on screen.
 *
 * External seams mocked: fetch, next/navigation. Everything else is real.
 */
import { act, cleanup, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { ModelSelect } from "@/app/admin/_components/ModelSelect";
import { AGENT_NAVIGATE_EVENT } from "@/lib/agentEvents";
import { AuthProvider } from "@/lib/auth";
import { invalidateAllModels } from "./useAllModels";

const fetchStub = vi.hoisted(() => {
  const stub = vi.fn();
  vi.stubGlobal("fetch", stub);
  return stub;
});

vi.mock("next/navigation", () => {
  const router = { push: vi.fn() };
  return { useRouter: () => router, usePathname: () => "/admin/models" };
});

process.env.NEXT_PUBLIC_API_URL = "http://localhost:8000";

let models: { id: string; display_name: string; enabled: boolean }[] = [];

function json(data: unknown) {
  return new Response(JSON.stringify(data), {
    status: 200,
    headers: { "Content-Type": "application/json" },
  });
}

beforeEach(() => {
  cleanup();
  models = [{ id: "m1", display_name: "Large", enabled: true }];
  fetchStub.mockReset();
  fetchStub.mockImplementation(async (url: string) => {
    const path = new URL(url).pathname;
    if (path === "/api/admin/providers") return json([{ id: "p1", name: "Mistral" }]);
    if (path === "/api/admin/providers/p1/models") return json(models);
    return json({});
  });
  localStorage.setItem("collhive_token", "test-token");
});

const providerGets = () =>
  fetchStub.mock.calls.filter((c) => String(c[0]).endsWith("/api/admin/providers")).length;

function renderPickers(n: number) {
  render(
    <AuthProvider>
      {Array.from({ length: n }, (_, i) => `m-${i}`).map((id, i) => (
        <ModelSelect key={id} id={id} label={`Model ${i + 1}`} value="" onChange={vi.fn()} />
      ))}
    </AuthProvider>
  );
}

function optionTexts(label: string): string[] {
  const select = screen.getByRole("combobox", { name: label }) as HTMLSelectElement;
  return Array.from(select.options).map((o) => o.textContent ?? "");
}

describe("useAllModels — one shared list", () => {
  it("ten pickers, one load", async () => {
    renderPickers(10);
    await screen.findByRole("combobox", { name: "Model 10" });
    expect(providerGets()).toBe(1);
    expect(optionTexts("Model 10")).toEqual(["— none —", "Mistral / Large"]);
  });

  it("an invalidation refetches once for every mounted picker, with no spinner in between", async () => {
    renderPickers(3);
    await screen.findByRole("combobox", { name: "Model 3" });
    models = [...models, { id: "m2", display_name: "Small", enabled: true }];
    act(() => invalidateAllModels());
    // Still a select (the old list stays up while the new one loads).
    expect(screen.getByRole("combobox", { name: "Model 1" })).toBeInTheDocument();
    await waitFor(() =>
      expect(optionTexts("Model 1")).toEqual(["— none —", "Mistral / Large", "Mistral / Small"])
    );
    expect(optionTexts("Model 3")).toContain("Mistral / Small");
    expect(providerGets()).toBe(2);
  });

  it("an Admin Assistant navigation invalidates it while pickers are mounted", async () => {
    renderPickers(1);
    await screen.findByRole("combobox", { name: "Model 1" });
    models = [{ id: "m1", display_name: "Large v2", enabled: true }];
    act(() => {
      window.dispatchEvent(
        new CustomEvent(AGENT_NAVIGATE_EVENT, { detail: { route: "/admin/providers" } })
      );
    });
    await waitFor(() => expect(optionTexts("Model 1")).toContain("Mistral / Large v2"));
  });

  // Stale-while-revalidate: each test below is a mutation
  // check for `subscribe`'s 0 -> 1 revalidation or for "a failed load is
  // never fresh".
  it("remounting a picker after a backend change shows the new list", async () => {
    renderPickers(2);
    await screen.findByRole("combobox", { name: "Model 2" });
    cleanup();
    models = [...models, { id: "m2", display_name: "Small", enabled: true }];
    renderPickers(2);
    // The cached list renders at once (no spinner) …
    expect(optionTexts("Model 1")).toEqual(["— none —", "Mistral / Large"]);
    // … and the background revalidation brings the change, in one load.
    await waitFor(() => expect(optionTexts("Model 1")).toContain("Mistral / Small"));
    expect(providerGets()).toBe(2);
  });

  it("a first load that fails (503) is retried on the next mount", async () => {
    fetchStub.mockImplementation(async (url: string) =>
      new URL(url).pathname === "/api/admin/providers"
        ? new Response(JSON.stringify({ detail: "down" }), { status: 503 })
        : json({})
    );
    renderPickers(1);
    await screen.findByRole("combobox", { name: "Model 1" });
    expect(optionTexts("Model 1")).toEqual(["— none —"]);
    cleanup();
    fetchStub.mockImplementation(async (url: string) => {
      const path = new URL(url).pathname;
      if (path === "/api/admin/providers") return json([{ id: "p1", name: "Mistral" }]);
      if (path === "/api/admin/providers/p1/models") return json(models);
      return json({});
    });
    renderPickers(1);
    await waitFor(() => expect(optionTexts("Model 1")).toContain("Mistral / Large"));
  });

  it("an Admin Assistant model write (no navigation) shows on the next picker mount", async () => {
    renderPickers(1);
    await screen.findByRole("combobox", { name: "Model 1" });
    cleanup();
    // e.g. the assistant's update_model renamed it — its tool does not
    // navigate, so no AGENT_NAVIGATE_EVENT fires.
    models = [{ id: "m1", display_name: "Large (renamed)", enabled: true }];
    renderPickers(1);
    await waitFor(() => expect(optionTexts("Model 1")).toContain("Mistral / Large (renamed)"));
  });

  it("a failed load is retried by the next picker's mount even while another stays mounted", async () => {
    const providers503 = async (url: string) =>
      new URL(url).pathname === "/api/admin/providers"
        ? new Response(JSON.stringify({ detail: "down" }), { status: 503 })
        : json({});
    fetchStub.mockImplementation(providers503);
    const { rerender } = render(
      <AuthProvider>
        <ModelSelect id="a" label="First" value="" onChange={vi.fn()} />
      </AuthProvider>
    );
    await screen.findByRole("combobox", { name: "First" });
    await waitFor(() => expect(providerGets()).toBe(1));
    fetchStub.mockImplementation(async (url: string) => {
      const path = new URL(url).pathname;
      if (path === "/api/admin/providers") return json([{ id: "p1", name: "Mistral" }]);
      if (path === "/api/admin/providers/p1/models") return json(models);
      return json({});
    });
    // "First" stays mounted (no 0 -> 1 revalidation); "Second" mounting
    // must still retry, because the failed load was never fresh.
    rerender(
      <AuthProvider>
        <ModelSelect id="a" label="First" value="" onChange={vi.fn()} />
        <ModelSelect id="b" label="Second" value="" onChange={vi.fn()} />
      </AuthProvider>
    );
    await waitFor(() => expect(optionTexts("First")).toContain("Mistral / Large"));
    expect(optionTexts("Second")).toContain("Mistral / Large");
  });
});
