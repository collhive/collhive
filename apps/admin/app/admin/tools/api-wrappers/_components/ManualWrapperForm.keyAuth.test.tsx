/**
 * Sociable tests for API key authentication on the manual wrapper form: the form offers
 * "API key" (shared or per employee) next to OAuth and none, the shared key field is
 * write-only, the key is sent only when typed, a wrapper with no key is named, and the
 * server's refusal of a template with no place for the key is shown.
 *
 * Cluster: ManualWrapperForm → WrapperKeyAuthFields → useClient (real) → fetch (seam).
 */
import type { WrapperResponse } from "@collhive/types";
import { render, screen, waitFor } from "@testing-library/react";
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

const KEY_WRAPPER = {
  id: "wrapper-1",
  mcp_server_id: "server-1",
  display_name: "Acme API",
  transport: "http",
  base_config: { base_url: "https://acme.example/v1" },
  token_injection: { type: "header", name: "X-Api-Key", value_template: "{token}" },
  auth_type: "static_api_key",
  credential_scope: "shared",
  has_static_api_key: false,
  needs_key: true,
  operations: [],
  enabled: true,
  created_at: "2026-01-01T00:00:00Z",
  updated_at: "2026-01-01T00:00:00Z",
} as WrapperResponse;

function Wrapper({ children }: { children: ReactNode }) {
  return <AuthProvider>{children}</AuthProvider>;
}

function renderForm(initial?: WrapperResponse, onSaved = vi.fn()) {
  localStorage.setItem("collhive_token", "test-token");
  return render(
    <Wrapper>
      <ManualWrapperForm initial={initial} onSaved={onSaved} onCancel={vi.fn()} />
    </Wrapper>
  );
}

function sentBody(): Record<string, unknown> {
  const call = fetchStub.mock.calls.find(
    ([, init]) => init && ["POST", "PATCH"].includes((init as RequestInit).method ?? "")
  );
  expect(call).toBeDefined();
  return JSON.parse(String((call?.[1] as RequestInit).body));
}

beforeEach(() => {
  fetchStub.mockReset();
  localStorage.clear();
});

describe("ManualWrapperForm — API key authentication", () => {
  it("offers API key next to OAuth and none, with a write-only key field for a shared key", async () => {
    const user = userEvent.setup();
    renderForm();

    const auth = screen.getByRole("combobox", { name: /auth type/i });
    expect(Array.from((auth as HTMLSelectElement).options).map((o) => [o.value, o.text])).toEqual([
      ["none", "No auth"],
      ["oauth", "OAuth 2.0"],
      ["static_api_key", "API key"],
    ]);
    expect(screen.queryByPlaceholderText("Paste API key")).toBeNull();

    await user.selectOptions(auth, "static_api_key");

    const key = screen.getByPlaceholderText("Paste API key");
    expect(key).toHaveAttribute("type", "password");
    const scope = screen.getByRole("combobox", { name: /whose key/i });
    expect(Array.from((scope as HTMLSelectElement).options).map((o) => o.value)).toEqual([
      "shared",
      "per_user",
    ]);

    // Per employee: nobody types a shared key.
    await user.selectOptions(scope, "per_user");
    expect(screen.queryByPlaceholderText("Paste API key")).toBeNull();
    expect(screen.getByText(/each employee is asked for their own key/i)).toBeInTheDocument();
  });

  it("creates a wrapper with a typed shared key and the scope", async () => {
    const user = userEvent.setup();
    const onSaved = vi.fn();
    fetchStub.mockResolvedValue(
      new Response(JSON.stringify({ ...KEY_WRAPPER, has_static_api_key: true }), { status: 201 })
    );
    renderForm(undefined, onSaved);

    await user.type(screen.getByPlaceholderText("Google Workspace CLI"), "Acme");
    await user.type(
      screen.getByPlaceholderText("https://api.example.com/v1"),
      "https://acme.example"
    );
    await user.selectOptions(
      screen.getByRole("combobox", { name: /auth type/i }),
      "static_api_key"
    );
    await user.type(screen.getByPlaceholderText("Paste API key"), "sk-typed-123");
    await user.click(screen.getByRole("button", { name: "Create wrapper" }));

    await waitFor(() => expect(onSaved).toHaveBeenCalled());
    const body = sentBody();
    expect(body).toMatchObject({
      auth_type: "static_api_key",
      credential_scope: "shared",
      static_api_key: "sk-typed-123",
    });
  });

  it("sends no key for a per-employee wrapper", async () => {
    const user = userEvent.setup();
    fetchStub.mockResolvedValue(new Response(JSON.stringify(KEY_WRAPPER), { status: 201 }));
    renderForm();

    await user.type(screen.getByPlaceholderText("Google Workspace CLI"), "Acme");
    await user.type(
      screen.getByPlaceholderText("https://api.example.com/v1"),
      "https://acme.example"
    );
    await user.selectOptions(
      screen.getByRole("combobox", { name: /auth type/i }),
      "static_api_key"
    );
    await user.type(screen.getByPlaceholderText("Paste API key"), "sk-typed-123");
    await user.selectOptions(screen.getByRole("combobox", { name: /whose key/i }), "per_user");
    await user.click(screen.getByRole("button", { name: "Create wrapper" }));

    await waitFor(() => expect(fetchStub).toHaveBeenCalled());
    const body = sentBody();
    expect(body.credential_scope).toBe("per_user");
    expect(body).not.toHaveProperty("static_api_key");
  });

  it("names a wrapper that has key auth and no key, and clears the note once a key is typed", async () => {
    const user = userEvent.setup();
    renderForm(KEY_WRAPPER);

    expect(screen.getByTestId("wrapper-needs-key")).toHaveTextContent(/needs a key/i);

    await user.type(screen.getByPlaceholderText("Paste API key"), "sk-now");
    expect(screen.queryByTestId("wrapper-needs-key")).toBeNull();
  });

  it("shows a stored key as masked dots with Change, and never sends it back", async () => {
    const user = userEvent.setup();
    fetchStub.mockResolvedValue(new Response(JSON.stringify(KEY_WRAPPER), { status: 200 }));
    renderForm({ ...KEY_WRAPPER, has_static_api_key: true, needs_key: false });

    expect(screen.queryByTestId("wrapper-needs-key")).toBeNull();
    expect(screen.getByText("••••••••••••")).toBeInTheDocument();
    expect(screen.queryByPlaceholderText("Paste API key")).toBeNull();

    await user.click(screen.getByRole("button", { name: "Change" }));
    expect(screen.getByPlaceholderText("Paste API key")).toHaveValue("");

    await user.click(screen.getByRole("button", { name: "Save changes" }));
    await waitFor(() => expect(fetchStub).toHaveBeenCalled());
    expect(sentBody()).not.toHaveProperty("static_api_key");
  });

  it("shows the server's refusal when the template has no place for the key", async () => {
    const user = userEvent.setup();
    const message =
      "The header value template has no {token} placeholder, so the key would never be sent.";
    fetchStub.mockResolvedValue(
      new Response(
        JSON.stringify({
          detail: { code: "wrapper_key_no_place", field: "token_injection", message },
        }),
        { status: 422 }
      )
    );
    renderForm(KEY_WRAPPER);

    await user.click(screen.getByRole("button", { name: "Save changes" }));

    expect(await screen.findByText(message)).toBeInTheDocument();
  });

  it("shows the needs-a-key note as a plain note, not an alert", () => {
    renderForm(KEY_WRAPPER);
    expect(screen.getByTestId("wrapper-needs-key")).toBeInTheDocument();
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("flags a key wrapper whose template has no place for the key", () => {
    renderForm({
      ...KEY_WRAPPER,
      has_static_api_key: true,
      needs_key: false,
      key_no_place: true,
      token_injection: {},
    });
    expect(screen.getByTestId("wrapper-key-no-place")).toHaveTextContent(/no place for it/i);
  });

  it("warns before saving a change that removes the keys employees saved", async () => {
    const user = userEvent.setup();
    renderForm({
      ...KEY_WRAPPER,
      credential_scope: "per_user",
      needs_key: false,
    });

    // Unchanged: no warning.
    expect(screen.queryByTestId("wrapper-credentials-removed")).toBeNull();

    // Back to a shared key: employees' own keys go.
    await user.selectOptions(screen.getByRole("combobox", { name: /whose key/i }), "shared");
    expect(screen.getByTestId("wrapper-credentials-removed")).toHaveTextContent(
      /removes the keys employees have saved/i
    );

    // Back to the stored value: the warning goes again.
    await user.selectOptions(screen.getByRole("combobox", { name: /whose key/i }), "per_user");
    expect(screen.queryByTestId("wrapper-credentials-removed")).toBeNull();

    // Another auth type: warned too.
    await user.selectOptions(screen.getByRole("combobox", { name: /auth type/i }), "none");
    expect(screen.getByTestId("wrapper-credentials-removed")).toBeInTheDocument();
  });

  it("does not warn when a wrapper with no saved employee credentials changes auth", async () => {
    const user = userEvent.setup();
    renderForm(KEY_WRAPPER);
    await user.selectOptions(screen.getByRole("combobox", { name: /auth type/i }), "none");
    expect(screen.queryByTestId("wrapper-credentials-removed")).toBeNull();
  });
});
