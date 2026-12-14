/**
 * ChainSelect — the ModelSelect-shaped chain picker
 * BackupListEditor uses.
 *
 * External seam mocked: fetch (GET /api/admin/model-chains). Everything
 * else is real: AuthProvider, useClient, the api-client, useAllChains.
 */
import type { ModelChainResponse } from "@collhive/types";
import { cleanup, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AuthProvider } from "@/lib/auth";
import { ChainSelect } from "./ChainSelect";

const fetchStub = vi.hoisted(() => {
  const stub = vi.fn();
  vi.stubGlobal("fetch", stub);
  return stub;
});

vi.mock("next/navigation", () => {
  const router = { push: vi.fn() };
  return { useRouter: () => router, usePathname: () => "/admin" };
});

process.env.NEXT_PUBLIC_API_URL = "http://localhost:8000";

function chain(id: string, name: string, usable: boolean[]): ModelChainResponse {
  return {
    id,
    name,
    created_at: "2026-10-06T00:00:00Z",
    updated_at: "2026-10-06T00:00:00Z",
    members: usable.map((u, i) => ({
      model_id: `${id}-m${i}`,
      position: i,
      display_name: `M${i}`,
      provider_id: "p",
      provider_name: "P",
      usable: u,
      unusable_reason: u ? null : "model_disabled",
    })),
  };
}

const CHAINS = [
  chain("c1", "EU only", [true, true]),
  chain("c2", "Flaky", [true, false]),
  chain("c3", "Empty", []),
];

beforeEach(() => {
  cleanup();
  fetchStub.mockReset();
  fetchStub.mockImplementation((url: string) =>
    Promise.resolve(
      new Response(JSON.stringify(url.endsWith("/api/admin/model-chains") ? CHAINS : {}), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      })
    )
  );
  localStorage.setItem("collhive_token", "test-token");
});

function renderSelect(props: Partial<React.ComponentProps<typeof ChainSelect>> = {}) {
  const onChange = vi.fn();
  render(
    <AuthProvider>
      <ChainSelect id="backup-chain" label="Chain" value="" onChange={onChange} {...props} />
    </AuthProvider>
  );
  return onChange;
}

describe("ChainSelect", () => {
  it("lists every chain with its size and skipped members, under its label", async () => {
    renderSelect();
    const select = await screen.findByRole("combobox", { name: "Chain" });
    const labels = Array.from((select as HTMLSelectElement).options).map((o) => o.textContent);
    expect(labels).toEqual([
      "— none —",
      "EU only (2 models)",
      "Flaky (2 models, 1 skipped)",
      "Empty (empty)",
    ]);
  });

  it("calls onChange with the chosen chain's id and never auto-picks one", async () => {
    const onChange = renderSelect({ nullable: false });
    const select = await screen.findByRole("combobox", { name: "Chain" });
    expect(onChange).not.toHaveBeenCalled();
    expect((select as HTMLSelectElement).options[0].textContent).toBe("Choose a chain…");
    await userEvent.selectOptions(select, "c2");
    expect(onChange).toHaveBeenCalledWith("c2");
  });

  it("leaves out excluded chains, except the current value", async () => {
    renderSelect({ value: "c1", excludeIds: ["c1", "c3"] });
    const select = await screen.findByRole("combobox", { name: "Chain" });
    const ids = Array.from((select as HTMLSelectElement).options).map((o) => o.value);
    expect(ids).toEqual(["", "c1", "c2"]);
  });

  it("every ChainSelect on the page shares one fetch", async () => {
    render(
      <AuthProvider>
        <ChainSelect id="a" label="First" value="" onChange={vi.fn()} />
        <ChainSelect id="b" label="Second" value="" onChange={vi.fn()} />
        <ChainSelect id="c" label="Third" value="" onChange={vi.fn()} />
      </AuthProvider>
    );
    await screen.findByRole("combobox", { name: "Third" });
    const gets = fetchStub.mock.calls.filter((c) =>
      String(c[0]).endsWith("/api/admin/model-chains")
    );
    expect(gets).toHaveLength(1);
  });
});
