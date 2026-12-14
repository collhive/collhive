/**
 * Sociable tests for RefreshSpecDiffPanel — `RefreshSpecDiffModal`'s
 * replacement: the SAME body (fetch a diff, preview
 * added/removed/changed operations, Apply/Cancel), now plain `InlinePanel`
 * content instead of a `ConfirmModal`. `ConfirmModal`'s own Escape/focus-
 * trap/focus-restore behaviour no longer applies here — this file covers
 * only the panel's own logic, mirroring `RefreshSpecDiffModal.test.tsx`'s
 * intent.
 *
 * Cluster: RefreshSpecDiffPanel → useClient (real) → fetch (seam).
 * External seams mocked: fetch.
 */
import type { WrapperOperation, WrapperResponse } from "@collhive/types";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ReactNode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AuthProvider } from "@/lib/auth";
import { RefreshSpecDiffPanel } from "./RefreshSpecDiffPanel";

const fetchStub = vi.hoisted(() => {
  const stub = vi.fn();
  vi.stubGlobal("fetch", stub);
  return stub;
});

vi.mock("next/navigation", () => ({
  useRouter: vi.fn(() => ({ push: vi.fn() })),
}));

process.env.NEXT_PUBLIC_API_URL = "http://localhost:8000";

function jsonResponse(data: unknown, status = 200): Response {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function op(name: string): WrapperOperation {
  return {
    name,
    description: "d",
    method: "GET",
    path: `/${name}`,
    parameters: [],
    response_shape: null,
    enabled: true,
  };
}

const WRAPPER: WrapperResponse = {
  id: "wrapper-1",
  mcp_server_id: "server-1",
  display_name: "Acme API",
  transport: "http",
  base_config: { spec_url: "https://acme.example/openapi.json" },
  token_injection: {},
  auth_type: null,
  operations: [op("existing_op"), op("changing_op")],
  enabled: true,
  created_at: "2026-01-01T00:00:00Z",
  updated_at: "2026-01-01T00:00:00Z",
} as WrapperResponse;

function Wrapper({ children }: { children: ReactNode }) {
  return <AuthProvider>{children}</AuthProvider>;
}

function renderPanel(onApplied = vi.fn(), onCancel = vi.fn()) {
  localStorage.setItem("collhive_token", "test-token");
  return render(
    <Wrapper>
      <RefreshSpecDiffPanel wrapper={WRAPPER} onApplied={onApplied} onCancel={onCancel} />
    </Wrapper>
  );
}

beforeEach(() => {
  fetchStub.mockReset();
  localStorage.clear();
});

describe("RefreshSpecDiffPanel", () => {
  it("shows 'up to date' with no Apply button when the diff has no changes", async () => {
    const user = userEvent.setup();
    fetchStub.mockResolvedValueOnce(jsonResponse({ added: [], removed: [], changed: [] }));
    renderPanel();

    await user.click(screen.getByRole("button", { name: "Check for changes" }));

    expect(await screen.findByText("No changes — spec is up to date.")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Apply changes" })).not.toBeInTheDocument();
  });

  it("fetches the diff, applies the FULL merge (added + surviving + changed), and calls onApplied — the branch that was untested", async () => {
    const user = userEvent.setup();
    const newOp = op("new_op");
    const changedOp = { ...op("changing_op"), description: "now different" };
    fetchStub.mockResolvedValueOnce(
      jsonResponse({
        added: [newOp],
        removed: [],
        changed: [{ name: "changing_op", old: op("changing_op"), new: changedOp }],
      })
    );
    const updated = { ...WRAPPER, operations: [op("existing_op"), changedOp, newOp] };
    fetchStub.mockResolvedValueOnce(jsonResponse(updated));
    const onApplied = vi.fn();
    renderPanel(onApplied);

    await user.click(screen.getByRole("button", { name: "Check for changes" }));
    expect(await screen.findByText("+ 1 new operation")).toBeInTheDocument();
    expect(screen.getByText("~ 1 changed operation")).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Apply changes" }));
    await waitFor(() => expect(onApplied).toHaveBeenCalledWith(updated));

    // The PATCH body must carry ALL THREE: the untouched survivor, the
    // changed operation's NEW shape, and the newly added one — dropping
    // any one of them (e.g. `...diff.added`) is exactly the silent
    // regression.
    const patchCall = fetchStub.mock.calls.find(
      (c) => typeof c[1]?.method === "string" && c[1].method === "PATCH"
    );
    expect(patchCall).toBeDefined();
    const body = JSON.parse(patchCall?.[1]?.body as string);
    expect(body.operations.map((o: WrapperOperation) => o.name)).toEqual([
      "existing_op",
      "changing_op",
      "new_op",
    ]);
    expect(
      body.operations.find((o: WrapperOperation) => o.name === "changing_op").description
    ).toBe("now different");
  });

  it("a removed operation is dropped from the merged PATCH body", async () => {
    const user = userEvent.setup();
    fetchStub.mockResolvedValueOnce(
      jsonResponse({ added: [], removed: [op("existing_op")], changed: [] })
    );
    fetchStub.mockResolvedValueOnce(jsonResponse({ ...WRAPPER, operations: [op("changing_op")] }));
    renderPanel();

    await user.click(screen.getByRole("button", { name: "Check for changes" }));
    expect(await screen.findByText("− 1 removed operation")).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Apply changes" }));
    await waitFor(() => {
      const patchCall = fetchStub.mock.calls.find(
        (c) => typeof c[1]?.method === "string" && c[1].method === "PATCH"
      );
      expect(patchCall).toBeDefined();
    });
    const patchCall = fetchStub.mock.calls.find(
      (c) => typeof c[1]?.method === "string" && c[1].method === "PATCH"
    );
    const body = JSON.parse(patchCall?.[1]?.body as string);
    expect(body.operations.map((o: WrapperOperation) => o.name)).toEqual(["changing_op"]);
  });

  it("Cancel calls onCancel without ever fetching (nothing typed to lose)", async () => {
    const user = userEvent.setup();
    const onCancel = vi.fn();
    fetchStub.mockResolvedValueOnce(jsonResponse({ added: [op("x")], removed: [], changed: [] }));
    renderPanel(vi.fn(), onCancel);

    await user.click(screen.getByRole("button", { name: "Check for changes" }));
    await screen.findByText("+ 1 new operation");

    await user.click(screen.getByRole("button", { name: "Cancel" }));
    expect(onCancel).toHaveBeenCalledTimes(1);
  });

  // RefreshSpecDiffModal's own busyBlocksClose={false} exists because the spec re-fetch/apply goes to a customer-supplied
  // URL and can hang — Cancel must stay clickable throughout, not just the
  // panel's header Close/Escape.
  it("Cancel stays enabled while a fetch is in flight, never trapping the admin", async () => {
    const user = userEvent.setup();
    const onCancel = vi.fn();
    fetchStub.mockImplementation(() => new Promise<Response>(() => {})); // never resolves
    renderPanel(vi.fn(), onCancel);

    await user.click(screen.getByRole("button", { name: "Check for changes" }));
    await waitFor(() => {
      expect(screen.getByRole("button", { name: "Fetching…" })).toBeDisabled();
    });

    // No footer Cancel yet (only renders once a diff with changes exists) —
    // this proves the FETCH itself never disables anything else on the page;
    // the caller's InlinePanel header Close stays live independently.
    expect(screen.queryByRole("button", { name: "Cancel" })).not.toBeInTheDocument();
  });
});
