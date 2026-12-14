/**
 * Sociable tests for Admin → Providers → Chains:
 * list with unusable-member flags, inline create, rename, member edits on
 * the shared OrderedListEditor + ModelSelect, and the delete refusal shown
 * inline on the card.
 *
 * External seams mocked: fetch (a small URL/method-routed fake backend),
 * next/navigation. Everything else is real: AuthProvider, useClient, the
 * api-client, ModelSelect/useAllModels, OrderedListEditor, ConfirmModal.
 */
import type { ModelChainResponse } from "@collhive/types";
import { act, cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AGENT_NAVIGATE_EVENT } from "@/lib/agentEvents";
import { AuthProvider } from "@/lib/auth";
import { ChainsPageInner } from "./ChainsPageInner";

const fetchStub = vi.hoisted(() => {
  const stub = vi.fn();
  vi.stubGlobal("fetch", stub);
  return stub;
});

vi.mock("next/navigation", () => {
  const router = { push: vi.fn() };
  return { useRouter: () => router, usePathname: () => "/admin/providers/chains" };
});

process.env.NEXT_PUBLIC_API_URL = "http://localhost:8000";

const PROVIDER = { id: "p1", name: "Mistral", enabled: true };
const MODELS = [
  { id: "m1", provider_id: "p1", display_name: "Large", enabled: true },
  { id: "m2", provider_id: "p1", display_name: "Small", enabled: true },
  { id: "m3", provider_id: "p1", display_name: "Tiny", enabled: false },
];

function member(modelId: string, position: number) {
  const m = MODELS.find((x) => x.id === modelId);
  const usable = m?.enabled ?? false;
  return {
    model_id: modelId,
    position,
    display_name: m?.display_name ?? modelId,
    provider_id: "p1",
    provider_name: "Mistral",
    usable,
    unusable_reason: usable ? null : ("model_disabled" as const),
  };
}

function chain(id: string, name: string, modelIds: string[]): ModelChainResponse {
  return {
    id,
    name,
    created_at: "2026-10-06T00:00:00Z",
    updated_at: "2026-10-06T00:00:00Z",
    members: modelIds.map(member),
  };
}

type Call = { method: string; url: string; body: unknown };
let calls: Call[] = [];
let chains: ModelChainResponse[] = [];
let deleteRefusal: unknown = null;

function json(data: unknown, status = 200) {
  return new Response(status === 204 ? null : JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

beforeEach(() => {
  cleanup();
  calls = [];
  deleteRefusal = null;
  chains = [chain("c1", "EU only", ["m1", "m3"])];
  fetchStub.mockReset();
  fetchStub.mockImplementation(async (url: string, init?: RequestInit) => {
    const method = (init?.method ?? "GET").toUpperCase();
    const body = init?.body ? JSON.parse(init.body as string) : undefined;
    calls.push({ method, url, body });
    const path = new URL(url).pathname;
    if (path === "/api/admin/providers") return json([PROVIDER]);
    if (path === "/api/admin/providers/p1/models") return json(MODELS);
    if (path === "/api/admin/model-chains" && method === "GET") return json(chains);
    if (path === "/api/admin/model-chains" && method === "POST") {
      const created = chain(`c${chains.length + 1}`, body.name, body.model_ids);
      chains = [...chains, created];
      return json(created, 201);
    }
    const one = path.match(/^\/api\/admin\/model-chains\/([^/]+)(\/members)?$/);
    if (one) {
      const current = chains.find((c) => c.id === one[1]);
      if (!current) return json({ detail: "Model chain not found" }, 404);
      if (method === "PATCH") {
        if (body.name.toLowerCase() === "taken") {
          return json({ detail: "A model chain named 'Taken' already exists" }, 409);
        }
        const updated = { ...current, name: body.name };
        chains = chains.map((c) => (c.id === current.id ? updated : c));
        return json(updated);
      }
      if (method === "PUT") {
        const updated = chain(current.id, current.name, body.model_ids);
        chains = chains.map((c) => (c.id === current.id ? updated : c));
        return json(updated);
      }
      if (method === "DELETE") {
        if (deleteRefusal) return json({ detail: deleteRefusal }, 409);
        chains = chains.filter((c) => c.id !== current.id);
        return json(null, 204);
      }
    }
    return json({});
  });
  localStorage.setItem("collhive_token", "test-token");
});

function renderPage() {
  return render(
    <AuthProvider>
      <ChainsPageInner />
    </AuthProvider>
  );
}

const writes = () => calls.filter((c) => c.method !== "GET");

describe("Chains tab — list", () => {
  it("lists each chain's members in order and flags an unusable one", async () => {
    renderPage();
    const card = await screen.findByRole("region", { name: "Chain EU only" });
    const items = within(within(card).getByRole("list", { name: "EU only models" })).getAllByRole(
      "listitem"
    );
    expect(items.map((li) => li.textContent?.replace(/\s+/g, " ").trim())).toEqual([
      "1Mistral / Large",
      "2Mistral / Tiny model disabled — skipped",
    ]);
    expect(within(card).getByText(/2 models · 1 skipped/)).toBeInTheDocument();
  });

  it("says when a chain has no models left", async () => {
    chains = [chain("c1", "Hollow", [])];
    renderPage();
    expect(await screen.findByText(/No models — its models were deleted/)).toBeInTheDocument();
  });
});

describe("Chains tab — agent navigation refresh", () => {
  it("reloads the chains when the assistant navigates to this route", async () => {
    renderPage();
    await screen.findByRole("region", { name: "Chain EU only" });
    // The Admin Assistant created a chain server-side.
    chains = [...chains, chain("c2", "Made by the assistant", ["m2"])];
    act(() => {
      window.dispatchEvent(
        new CustomEvent(AGENT_NAVIGATE_EVENT, { detail: { route: "/admin/providers/chains" } })
      );
    });
    expect(await screen.findByRole("region", { name: "Chain Made by the assistant" })).toBeTruthy();
  });

  it("ignores a navigation to a different route", async () => {
    renderPage();
    await screen.findByRole("region", { name: "Chain EU only" });
    const before = calls.filter((c) => c.url.endsWith("/api/admin/model-chains")).length;
    act(() => {
      window.dispatchEvent(
        new CustomEvent(AGENT_NAVIGATE_EVENT, { detail: { route: "/admin/providers" } })
      );
    });
    await new Promise((r) => setTimeout(r, 20));
    expect(calls.filter((c) => c.url.endsWith("/api/admin/model-chains")).length).toBe(before);
  });
});

describe("Chains tab — create", () => {
  it("creates a chain inline with its models in the chosen order", async () => {
    renderPage();
    await screen.findByRole("region", { name: "Chain EU only" });
    await userEvent.click(screen.getByRole("button", { name: "New chain" }));
    const panel = screen.getByRole("region", { name: "New chain" });
    // No dialog: the editor is inline.
    expect(screen.queryByRole("dialog")).toBeNull();

    await userEvent.type(within(panel).getByLabelText("Name"), "US first");
    const first = await within(panel).findByRole("combobox", { name: "Model 1" });
    await userEvent.selectOptions(first, "m1");
    await userEvent.click(within(panel).getByRole("button", { name: "Add model" }));
    const second = await within(panel).findByRole("combobox", { name: "Model 2" });
    await userEvent.selectOptions(second, "m2");
    // Put Small first.
    await userEvent.click(within(panel).getByRole("button", { name: "Move Mistral / Small up" }));
    await userEvent.click(within(panel).getByRole("button", { name: "Create chain" }));

    await screen.findByRole("region", { name: "Chain US first" });
    expect(writes()).toEqual([
      {
        method: "POST",
        url: "http://localhost:8000/api/admin/model-chains",
        body: { name: "US first", model_ids: ["m2", "m1"] },
      },
    ]);
    expect(screen.queryByRole("region", { name: "New chain" })).toBeNull();
  });

  it("refuses to save a blank row, and never offers a model the chain already holds", async () => {
    renderPage();
    await screen.findByRole("region", { name: "Chain EU only" });
    await userEvent.click(screen.getByRole("button", { name: "New chain" }));
    const panel = screen.getByRole("region", { name: "New chain" });
    await userEvent.type(within(panel).getByLabelText("Name"), "Dup");
    expect(within(panel).getByRole("alert").textContent).toBe("Choose a model in every row.");
    await userEvent.selectOptions(
      await within(panel).findByRole("combobox", { name: "Model 1" }),
      "m1"
    );
    await userEvent.click(within(panel).getByRole("button", { name: "Add model" }));
    const second = (await within(panel).findByRole("combobox", {
      name: "Model 2",
    })) as HTMLSelectElement;
    // Row 2 does not offer row 1's model.
    expect(Array.from(second.options).map((o) => o.value)).not.toContain("m1");
    expect(within(panel).getByRole("alert").textContent).toBe("Choose a model in every row.");
    expect(within(panel).getByRole("button", { name: "Create chain" })).toBeDisabled();
    expect(writes()).toEqual([]);
  });
});

describe("Chains tab — edit", () => {
  it("renames and reorders in one save: PATCH the name, PUT the new order", async () => {
    renderPage();
    const card = await screen.findByRole("region", { name: "Chain EU only" });
    await userEvent.click(within(card).getByRole("button", { name: "Edit EU only" }));
    const panel = screen.getByRole("region", { name: "Edit EU only" });
    const name = within(panel).getByLabelText("Name");
    await userEvent.clear(name);
    await userEvent.type(name, "Europe");
    await within(panel).findByRole("combobox", { name: "Model 1" });
    await userEvent.click(within(panel).getByRole("button", { name: "Move Mistral / Tiny up" }));
    await userEvent.click(within(panel).getByRole("button", { name: "Save" }));

    await screen.findByRole("region", { name: "Chain Europe" });
    expect(writes().map((c) => [c.method, c.url, c.body])).toEqual([
      ["PATCH", "http://localhost:8000/api/admin/model-chains/c1", { name: "Europe" }],
      [
        "PUT",
        "http://localhost:8000/api/admin/model-chains/c1/members",
        { model_ids: ["m3", "m1"] },
      ],
    ]);
  });

  it("a members-only edit sends only the PUT; removing a model drops it", async () => {
    renderPage();
    const card = await screen.findByRole("region", { name: "Chain EU only" });
    await userEvent.click(within(card).getByRole("button", { name: "Edit EU only" }));
    const panel = screen.getByRole("region", { name: "Edit EU only" });
    await within(panel).findByRole("combobox", { name: "Model 1" });
    await userEvent.click(within(panel).getByRole("button", { name: "Remove Mistral / Tiny" }));
    // The last model cannot be removed (a chain keeps at least one).
    expect(within(panel).getByRole("button", { name: "Remove Mistral / Large" })).toBeDisabled();
    await userEvent.click(within(panel).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(screen.queryByRole("region", { name: "Edit EU only" })).toBeNull());
    expect(writes().map((c) => [c.method, c.body])).toEqual([["PUT", { model_ids: ["m1"] }]]);
  });

  it("a taken name is shown inline in the editor, which stays open", async () => {
    renderPage();
    const card = await screen.findByRole("region", { name: "Chain EU only" });
    await userEvent.click(within(card).getByRole("button", { name: "Edit EU only" }));
    const panel = screen.getByRole("region", { name: "Edit EU only" });
    const name = within(panel).getByLabelText("Name");
    await userEvent.clear(name);
    await userEvent.type(name, "Taken");
    await userEvent.click(within(panel).getByRole("button", { name: "Save" }));
    expect(await within(panel).findByRole("alert")).toHaveTextContent("already exists");
    expect(screen.getByRole("region", { name: "Edit EU only" })).toBeInTheDocument();
  });
});

describe("Chains tab — delete", () => {
  it("a confirmed delete removes the card", async () => {
    renderPage();
    const card = await screen.findByRole("region", { name: "Chain EU only" });
    await userEvent.click(within(card).getByRole("button", { name: "Delete EU only" }));
    const dialog = await screen.findByRole("dialog");
    await userEvent.click(within(dialog).getByRole("button", { name: "Delete" }));
    await waitFor(() => expect(screen.queryByRole("region", { name: "Chain EU only" })).toBeNull());
    expect(writes().map((c) => c.method)).toEqual(["DELETE"]);
  });

  it("an in-use refusal closes the dialog and lists the users inline on the card", async () => {
    deleteRefusal = {
      usages: [
        { kind: "persona", id: "p9", name: "Finance" },
        { kind: "system", id: null, name: "Supervisor" },
      ],
    };
    renderPage();
    const card = await screen.findByRole("region", { name: "Chain EU only" });
    await userEvent.click(within(card).getByRole("button", { name: "Delete EU only" }));
    await userEvent.click(
      within(await screen.findByRole("dialog")).getByRole("button", { name: "Delete" })
    );

    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    const alert = within(card).getByRole("alert");
    expect(alert).toHaveTextContent("Can’t delete — this chain is still used by:");
    expect(
      within(alert)
        .getAllByRole("listitem")
        .map((li) => li.textContent)
    ).toEqual(["Persona: Finance", "Model setting: Supervisor"]);
    expect(screen.getByRole("region", { name: "Chain EU only" })).toBeInTheDocument();
    await userEvent.click(within(alert).getByRole("button", { name: "Dismiss" }));
    expect(within(card).queryByRole("alert")).toBeNull();
  });
});

describe("Chains tab — one shared model list, and focus on Add", () => {
  const modelListGets = () =>
    calls.filter(
      (c) =>
        c.method === "GET" &&
        (c.url.endsWith("/api/admin/providers") || c.url.endsWith("/api/admin/providers/p1/models"))
    ).length;

  it("loads the model list once per page load, however many pickers are open", async () => {
    renderPage();
    const card = await screen.findByRole("region", { name: "Chain EU only" });
    await userEvent.click(within(card).getByRole("button", { name: "Edit EU only" }));
    const panel = screen.getByRole("region", { name: "Edit EU only" });
    await within(panel).findByRole("combobox", { name: "Model 2" });
    for (let i = 0; i < 3; i++) {
      await userEvent.click(within(panel).getByRole("button", { name: "Add model" }));
    }
    expect(within(panel).getAllByRole("combobox")).toHaveLength(5);
    // One GET of the providers and one of their models — not one per picker.
    expect(modelListGets()).toBe(2);
  });

  it("Add model puts focus in the new row's model picker", async () => {
    renderPage();
    await screen.findByRole("region", { name: "Chain EU only" });
    await userEvent.click(screen.getByRole("button", { name: "New chain" }));
    const panel = screen.getByRole("region", { name: "New chain" });
    await within(panel).findByRole("combobox", { name: "Model 1" });
    await userEvent.click(within(panel).getByRole("button", { name: "Add model" }));
    const second = await within(panel).findByRole("combobox", { name: "Model 2" });
    await waitFor(() => expect(document.activeElement).toBe(second));
  });
});

describe("Chains tab — unsaved edits are never silently discarded", () => {
  it("opening another editor while one is dirty is refused inline; a clean one switches", async () => {
    chains = [chain("c1", "EU only", ["m1", "m3"]), chain("c2", "US", ["m2"])];
    renderPage();
    const eu = await screen.findByRole("region", { name: "Chain EU only" });
    await userEvent.click(within(eu).getByRole("button", { name: "Edit EU only" }));
    const panel = screen.getByRole("region", { name: "Edit EU only" });
    const name = within(panel).getByLabelText("Name");
    await userEvent.type(name, " (draft)");

    const us = screen.getByRole("region", { name: "Chain US" });
    await userEvent.click(within(us).getByRole("button", { name: "Edit US" }));
    expect(screen.queryByRole("region", { name: "Edit US" })).toBeNull();
    expect(within(panel).getByRole("alert")).toHaveTextContent(
      "Save or cancel your changes first."
    );
    expect(within(panel).getByLabelText("Name")).toHaveValue("EU only (draft)");

    await userEvent.click(screen.getByRole("button", { name: "New chain" }));
    expect(screen.queryByRole("region", { name: "New chain" })).toBeNull();

    // Cancel, then the other editor opens normally.
    await userEvent.click(within(panel).getByRole("button", { name: "Cancel" }));
    await userEvent.click(within(us).getByRole("button", { name: "Edit US" }));
    expect(screen.getByRole("region", { name: "Edit US" })).toBeInTheDocument();
    // Clean editor: switching away is allowed without a notice.
    await userEvent.click(screen.getByRole("button", { name: "New chain" }));
    expect(screen.getByRole("region", { name: "New chain" })).toBeInTheDocument();
    expect(screen.queryByRole("region", { name: "Edit US" })).toBeNull();
    expect(writes()).toEqual([]);
  });
});
