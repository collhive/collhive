/**
 * Sociable tests for ManualWrapperForm's `onDirtyChange` reporting — a comparison-against-`initial`
 * derivation, mirroring NativeEditPanel/PersonaEditForm, replacing an
 * earlier `onChangeCapture` heuristic that never fired for "Add
 * operation" (a button click, not a form-field `change` event) — a
 * fresh blank operation could be added and the caller's own
 * `InlinePanel dirty={}` gate would still think nothing had changed.
 *
 * Cluster: ManualWrapperForm → useClient (real) → fetch (seam).
 * External seams mocked: fetch, next/navigation.
 */
import type { WrapperResponse } from "@collhive/types";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ReactNode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AuthProvider } from "@/lib/auth";
import { ManualWrapperForm } from "./ManualWrapperForm";

const fetchStub = vi.hoisted(() => {
  const stub = vi.fn();
  vi.stubGlobal("fetch", stub);
  return stub;
});

vi.mock("next/navigation", () => ({
  useRouter: vi.fn(() => ({ push: vi.fn() })),
}));

process.env.NEXT_PUBLIC_API_URL = "http://localhost:8000";

const WRAPPER: WrapperResponse = {
  id: "wrapper-1",
  mcp_server_id: "server-1",
  display_name: "Acme API",
  transport: "http",
  base_config: { base_url: "https://acme.example/v1" },
  token_injection: { type: "header", name: "Authorization", value_template: "Bearer {token}" },
  auth_type: "none",
  operations: [
    {
      name: "existing_op",
      description: "d",
      method: "GET",
      path: "/existing",
      parameters: [],
      response_shape: null,
      enabled: true,
    },
  ],
  enabled: true,
  created_at: "2026-01-01T00:00:00Z",
  updated_at: "2026-01-01T00:00:00Z",
} as WrapperResponse;

function Wrapper({ children }: { children: ReactNode }) {
  return <AuthProvider>{children}</AuthProvider>;
}

function renderForm(onDirtyChange = vi.fn()) {
  localStorage.setItem("collhive_token", "test-token");
  return render(
    <Wrapper>
      <ManualWrapperForm
        initial={WRAPPER}
        onSaved={vi.fn()}
        onCancel={vi.fn()}
        onDirtyChange={onDirtyChange}
      />
    </Wrapper>
  );
}

beforeEach(() => {
  fetchStub.mockReset();
  localStorage.clear();
});

describe("ManualWrapperForm — onDirtyChange", () => {
  it("reports NOT dirty on mount, with nothing changed", () => {
    const onDirtyChange = vi.fn();
    renderForm(onDirtyChange);
    expect(onDirtyChange).toHaveBeenCalledWith(false);
    expect(onDirtyChange).not.toHaveBeenCalledWith(true);
  });

  it("typing in the display name reports dirty", async () => {
    const user = userEvent.setup();
    const onDirtyChange = vi.fn();
    renderForm(onDirtyChange);

    await user.type(screen.getByDisplayValue("Acme API"), "!");

    expect(onDirtyChange).toHaveBeenLastCalledWith(true);
  });

  it("'Add operation' reports dirty — the dirty signal comes from a click, not a field onChange", async () => {
    const user = userEvent.setup();
    const onDirtyChange = vi.fn();
    renderForm(onDirtyChange);

    expect(onDirtyChange).toHaveBeenLastCalledWith(false);

    await user.click(screen.getByRole("button", { name: /Add operation/i }));

    expect(onDirtyChange).toHaveBeenLastCalledWith(true);
  });

  it("removing the newly-added operation again returns to NOT dirty (comparison-based, not a one-way flag)", async () => {
    const user = userEvent.setup();
    const onDirtyChange = vi.fn();
    renderForm(onDirtyChange);

    await user.click(screen.getByRole("button", { name: /Add operation/i }));
    expect(onDirtyChange).toHaveBeenLastCalledWith(true);

    // Two operations now exist (the fixture's + the one just added) — delete
    // the newly-added one specifically (it's appended last).
    const deleteButtons = screen.getAllByRole("button", { name: "Delete operation" });
    await user.click(deleteButtons[deleteButtons.length - 1]);
    expect(onDirtyChange).toHaveBeenLastCalledWith(false);
  });
});
