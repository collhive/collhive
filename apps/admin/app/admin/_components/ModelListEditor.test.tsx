/**
 * ModelListEditor — one model setting's ONE
 * ordered list: add a model, add a chain, switch a row's kind, reorder
 * (buttons and keyboard), remove, the first row captioned "First choice" and
 * the others "Then", a chain allowed as the first choice, the "skipped at
 * runtime" flags (disabled model, disabled provider, a chain with skipped
 * members, an empty chain), a repeated entry, and the long-list hint.
 *
 * External seams mocked: fetch (the providers/models and chains lists) and
 * next/navigation. Everything else is real: AuthProvider, the api-client,
 * the shared picker store, ModelSelect, ChainSelect, OrderedListEditor,
 * SegmentedControl — under a stateful harness, the way ModelSetting uses it.
 */
import type { ModelChainResponse, ModelListEntry } from "@collhive/types";
import { cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useState } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AuthProvider } from "@/lib/auth";
import { ModelListEditor } from "./ModelListEditor";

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

function chain(id: string, name: string, usable: boolean[]): ModelChainResponse {
  return {
    id,
    name,
    created_at: "2026-10-07T00:00:00Z",
    updated_at: "2026-10-07T00:00:00Z",
    members: usable.map((u, i) => ({
      model_id: `${id}-m${i}`,
      position: i,
      display_name: `M${i}`,
      provider_id: "p1",
      provider_name: "Mistral",
      usable: u,
      unusable_reason: u ? null : "model_disabled",
    })),
  };
}

const PROVIDERS = [
  { id: "p1", name: "Mistral", enabled: true },
  { id: "p2", name: "Off", enabled: false },
];
const MODELS: Record<string, { id: string; display_name: string; enabled: boolean }[]> = {
  p1: [
    { id: "m1", display_name: "Large", enabled: true },
    { id: "m2", display_name: "Small", enabled: true },
    { id: "m3", display_name: "Old", enabled: false },
  ],
  p2: [{ id: "m4", display_name: "Tiny", enabled: true }],
};
const OVERLAP = chain("c4", "Overlap", [true, true]);
// Its members are models the tests also list directly (and the primary).
OVERLAP.members[0].model_id = "m1";
OVERLAP.members[1].model_id = "m2";
const CHAINS = [
  chain("c1", "EU only", [true, true]),
  chain("c2", "Flaky", [true, false]),
  chain("c3", "Empty", []),
  OVERLAP,
];

function json(data: unknown) {
  return new Response(JSON.stringify(data), {
    status: 200,
    headers: { "Content-Type": "application/json" },
  });
}

beforeEach(() => {
  cleanup();
  fetchStub.mockReset();
  fetchStub.mockImplementation(async (url: string) => {
    const path = new URL(url).pathname;
    if (path === "/api/admin/providers") return json(PROVIDERS);
    const models = path.match(/^\/api\/admin\/providers\/([^/]+)\/models$/);
    if (models) return json(MODELS[models[1]] ?? []);
    if (path === "/api/admin/model-chains") return json(CHAINS);
    return json({});
  });
  localStorage.setItem("collhive_token", "test-token");
});

let changes: ModelListEntry[][] = [];

function Harness({ initial }: { initial: ModelListEntry[] }) {
  const [entries, setEntries] = useState(initial);
  return (
    <ModelListEditor
      id="test"
      label="Test list"
      entries={entries}
      onChange={(next) => {
        changes.push(next);
        setEntries(next);
      }}
    />
  );
}

async function renderEditor(initial: ModelListEntry[] = []) {
  changes = [];
  render(
    <AuthProvider>
      <Harness initial={initial} />
    </AuthProvider>
  );
  // Both shared lists loaded (the chain list feeds names, flags and counts).
  await waitFor(() => {
    expect(fetchStub.mock.calls.some((c) => String(c[0]).endsWith("/model-chains"))).toBe(true);
    expect(screen.queryByText(/Loading (models|chains)/)).toBeNull();
  });
}

const last = () => changes[changes.length - 1];
const rows = () => within(screen.getByRole("list", { name: "Test list" })).getAllByRole("listitem");
const optionValues = (select: HTMLElement) =>
  Array.from((select as HTMLSelectElement).options).map((o) => o.value);

describe("ModelListEditor", () => {
  it("starts empty and says what that means", async () => {
    await renderEditor();
    expect(screen.getByText("No models — the setting is not set.")).toBeInTheDocument();
  });

  it("captions the first row 'First choice' and the others 'Then'", async () => {
    await renderEditor([{ model_id: "m1" }, { chain_id: "c1" }, { model_id: "m2" }]);
    expect(screen.getByTestId("test-entry-caption-0")).toHaveTextContent("First choice");
    expect(screen.getByTestId("test-entry-caption-1")).toHaveTextContent("Then");
    expect(screen.getByTestId("test-entry-caption-2")).toHaveTextContent("Then");
  });

  it("adds a model: a blank Model row, flagged until a model is chosen", async () => {
    const user = userEvent.setup();
    await renderEditor();
    await user.click(screen.getByRole("button", { name: "Add model or chain" }));
    expect(last()).toEqual([{ model_id: "" }]);
    expect(screen.getByRole("radio", { name: "Model" })).toHaveAttribute("aria-checked", "true");
    expect(screen.getByTestId("test-entry-flag-0")).toHaveTextContent(
      "Choose a model — an empty row is not saved."
    );

    await user.selectOptions(screen.getByLabelText("Entry 1 model"), "m2");
    expect(last()).toEqual([{ model_id: "m2" }]);
    expect(screen.queryByTestId("test-entry-flag-0")).toBeNull();
  });

  it("adds a chain: switch the new row to Chain, then pick one", async () => {
    const user = userEvent.setup();
    await renderEditor([{ model_id: "m1" }]);
    await user.click(screen.getByRole("button", { name: "Add model or chain" }));
    const second = rows()[1];
    await user.click(within(second).getByRole("radio", { name: "Chain" }));
    expect(last()).toEqual([{ model_id: "m1" }, { chain_id: "" }]);
    await user.selectOptions(screen.getByLabelText("Entry 2 chain"), "c1");
    expect(last()).toEqual([{ model_id: "m1" }, { chain_id: "c1" }]);
  });

  it("a chain can be the FIRST choice: the first row switches to Chain and picks one", async () => {
    const user = userEvent.setup();
    await renderEditor([{ model_id: "m1" }, { model_id: "m2" }]);
    await user.click(within(rows()[0]).getByRole("radio", { name: "Chain" }));
    expect(last()).toEqual([{ chain_id: "" }, { model_id: "m2" }]);
    await user.selectOptions(screen.getByLabelText("Entry 1 chain"), "c1");
    expect(last()).toEqual([{ chain_id: "c1" }, { model_id: "m2" }]);
    expect(screen.getByTestId("test-entry-caption-0")).toHaveTextContent("First choice");
  });

  it("switching a row's kind empties that row and keeps the others", async () => {
    const user = userEvent.setup();
    await renderEditor([{ chain_id: "c1" }, { model_id: "m2" }]);
    await user.click(within(rows()[1]).getByRole("radio", { name: "Chain" }));
    expect(last()).toEqual([{ chain_id: "c1" }, { chain_id: "" }]);
    expect(screen.getByLabelText("Entry 2 chain")).toBeInTheDocument();
    await user.click(within(rows()[1]).getByRole("radio", { name: "Model" }));
    expect(last()).toEqual([{ chain_id: "c1" }, { model_id: "" }]);
  });

  it("editing a model row keeps every chain entry, in place", async () => {
    const user = userEvent.setup();
    await renderEditor([{ chain_id: "c1" }, { model_id: "m1" }, { chain_id: "c2" }]);
    await user.selectOptions(screen.getByLabelText("Entry 2 model"), "m2");
    expect(last()).toEqual([{ chain_id: "c1" }, { model_id: "m2" }, { chain_id: "c2" }]);
  });

  it("reorders with the buttons and from the keyboard, focus following the entry", async () => {
    const user = userEvent.setup();
    await renderEditor([{ model_id: "m2" }, { chain_id: "c1" }]);
    await user.click(screen.getByRole("button", { name: "Move Mistral / Small down" }));
    expect(last()).toEqual([{ chain_id: "c1" }, { model_id: "m2" }]);
    expect(screen.getByRole("button", { name: "Move Mistral / Small up" })).toHaveFocus();
    // The chain is now the first choice.
    expect(screen.getByTestId("test-entry-caption-0")).toHaveTextContent("First choice");

    // Keyboard only: Enter on the focused Move up puts it back first.
    await user.keyboard("{Enter}");
    expect(last()).toEqual([{ model_id: "m2" }, { chain_id: "c1" }]);
    expect(screen.getByText("Mistral / Small moved to position 1 of 2")).toBeInTheDocument();
  });

  it("removes an entry", async () => {
    const user = userEvent.setup();
    await renderEditor([{ model_id: "m2" }, { chain_id: "c1" }]);
    await user.click(screen.getByRole("button", { name: "Remove EU only" }));
    expect(last()).toEqual([{ model_id: "m2" }]);
    expect(rows()).toHaveLength(1);
  });

  it("flags what is skipped at runtime: disabled model, disabled provider, a chain's skipped members, an empty chain", async () => {
    await renderEditor([
      { model_id: "m3" },
      { model_id: "m4" },
      { chain_id: "c2" },
      { chain_id: "c3" },
      { chain_id: "c1" },
      { model_id: "m1" },
    ]);
    expect(screen.getByTestId("test-entry-flag-0")).toHaveTextContent(
      "Model disabled — skipped at runtime."
    );
    expect(screen.getByTestId("test-entry-flag-1")).toHaveTextContent(
      "Provider disabled — skipped at runtime."
    );
    expect(screen.getByTestId("test-entry-flag-2")).toHaveTextContent(
      "1 of 2 models in this chain skipped at runtime"
    );
    expect(screen.getByTestId("test-entry-flag-3")).toHaveTextContent(
      "Empty chain — it adds no models."
    );
    // A usable chain and a usable model carry no flag.
    expect(screen.queryByTestId("test-entry-flag-4")).toBeNull();
    expect(screen.queryByTestId("test-entry-flag-5")).toBeNull();
  });

  it("hints at a long list from five models to try, a chain counting its members", async () => {
    await renderEditor([{ model_id: "m1" }, { chain_id: "c1" }, { model_id: "m4" }]);
    expect(screen.queryByTestId("test-long-list-hint")).toBeNull();
    cleanup();
    await renderEditor([
      { model_id: "m1" },
      { chain_id: "c1" },
      { model_id: "m4" },
      { model_id: "m3" },
    ]);
    expect(screen.getByTestId("test-long-list-hint")).toHaveTextContent(
      "5 models — a full outage could take a while: each is tried, with its own retries, before the call fails."
    );
  });

  it("flags an entry listed twice, and never offers a model or chain the list already holds", async () => {
    const user = userEvent.setup();
    await renderEditor([{ model_id: "m2" }, { model_id: "m2" }]);
    expect(screen.getByTestId("test-entry-flag-1")).toHaveTextContent(
      "Listed twice — keep it once."
    );
    expect(screen.queryByTestId("test-entry-flag-0")).toBeNull();
    cleanup();

    await renderEditor([{ model_id: "m2" }]);
    await user.click(screen.getByRole("button", { name: "Add model or chain" }));
    // Not the model row 1 already holds.
    expect(optionValues(screen.getByLabelText("Entry 2 model"))).toEqual(["", "m1", "m3", "m4"]);
    cleanup();

    await renderEditor([{ chain_id: "c1" }]);
    await user.click(screen.getByRole("button", { name: "Add model or chain" }));
    await user.click(within(rows()[1]).getByRole("radio", { name: "Chain" }));
    expect(optionValues(screen.getByLabelText("Entry 2 chain"))).toEqual(["", "c2", "c3", "c4"]);
  });

  it("counts the long list as the engine walks it — each model once", async () => {
    // m2 + Overlap (m1, m2) + m3 + m4: five entries' worth, but only m2, m1,
    // m3 and m4 would be tried — four models, no hint.
    await renderEditor([
      { model_id: "m2" },
      { chain_id: "c4" },
      { model_id: "m3" },
      { model_id: "m4" },
    ]);
    expect(screen.queryByTestId("test-long-list-hint")).toBeNull();
  });

  it("links each row's flag to that row's kind toggle and picker (aria-describedby)", async () => {
    await renderEditor([{ model_id: "m3" }, { model_id: "m1" }, { chain_id: "c2" }]);
    const flag0 = screen.getByTestId("test-entry-flag-0");
    const flag2 = screen.getByTestId("test-entry-flag-2");
    expect(flag0.id).toBeTruthy();
    // The caption and the flag are both named.
    expect(screen.getByLabelText("Entry 1 model")).toHaveAttribute(
      "aria-describedby",
      expect.stringContaining(flag0.id)
    );
    expect(screen.getByRole("radiogroup", { name: "Entry 1 kind" })).toHaveAttribute(
      "aria-describedby",
      expect.stringContaining(flag0.id)
    );
    expect(screen.getByLabelText("Entry 3 chain")).toHaveAccessibleDescription(
      expect.stringContaining(flag2.textContent?.trim() ?? "")
    );
    // A row with no flag describes only its caption.
    expect(screen.getByLabelText("Entry 2 model")).toHaveAccessibleDescription("Then");
  });
});
