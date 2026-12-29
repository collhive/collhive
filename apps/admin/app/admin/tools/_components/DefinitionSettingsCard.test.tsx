/**
 * The Settings card of a workspace or a service: one control per declared type, the state text
 * (default / changed), "Needs setup", the write-only secret field (Set / Replace / Clear), the
 * daemon note, a reset notice, and a PATCH that carries only what was edited.
 *
 * Cluster: DefinitionSettingsCard -> DefinitionSettingField / DefinitionSecretField ->
 * useClient (real) -> fetch (seam).
 */
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AdminAuthWrapper, jsonResponse } from "@/test-support/adminModalTest";
import { DefinitionSettingsCard } from "./DefinitionSettingsCard";

const fetchStub = vi.hoisted(() => {
  const stub = vi.fn();
  vi.stubGlobal("fetch", stub);
  return stub;
});

vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: vi.fn() }),
  usePathname: () => "/admin/tools/environments/env-1",
}));

process.env.NEXT_PUBLIC_API_URL = "http://localhost:8000";

const URL_BASE = "http://localhost:8000/api/admin/tools/environments/env-1/settings";

type Decl = Record<string, unknown>;

function view(declaration: Decl, extra: Record<string, unknown> = {}) {
  return { declaration, value: declaration.default, changed: false, needs_setup: false, ...extra };
}

const DECLARATIONS = [
  view({ name: "VERBOSE", label: "Verbose", type: "boolean", default: false }),
  view({ name: "RETRIES", label: "Retries", type: "integer", default: 3, min: 1, max: 10 }),
  view({ name: "RATIO", label: "Ratio", type: "number", default: 0.5, min: 0, max: 1 }),
  view({ name: "MODE", label: "Mode", type: "choice", default: "fast", choices: ["fast", "slow"] }),
  view(
    { name: "REGION", label: "Region", type: "text", default: "", max_length: 20, required: true },
    { needs_setup: true }
  ),
  view({
    name: "HOSTS",
    label: "Hosts",
    type: "list",
    default: ["a"],
    max_items: 3,
    max_length: 10,
  }),
  view(
    { name: "API_KEY", label: "API key", type: "secret", required: true },
    { value: null, is_set: false, needs_setup: true }
  ),
];

function respond(body: Record<string, unknown>) {
  fetchStub.mockImplementation(async (url: string, init?: RequestInit) => {
    const method = init?.method ?? "GET";
    if (method === "GET" && url === URL_BASE) return jsonResponse(body);
    if (method === "PATCH" && url === URL_BASE) return jsonResponse({ ...body });
    if (method === "PUT" && url.startsWith(`${URL_BASE}/secrets/`)) {
      return jsonResponse({ name: "API_KEY", updated_at: new Date().toISOString() });
    }
    if (method === "DELETE" && url.startsWith(`${URL_BASE}/secrets/`)) {
      return new Response(null, { status: 204 });
    }
    return jsonResponse({ detail: "unexpected" }, 404);
  });
}

function world(extra: Record<string, unknown> = {}) {
  return {
    kind: "environment",
    settings: DECLARATIONS,
    needs_setup: ["REGION", "API_KEY"],
    notices: [],
    undeclared_secrets: [],
    has_daemons: false,
    takes_secrets: true,
    ...extra,
  };
}

function renderCard() {
  return render(
    <AdminAuthWrapper>
      <DefinitionSettingsCard kind="environments" recordId="env-1" />
    </AdminAuthWrapper>
  );
}

function sent(method: string): RequestInit[] {
  return fetchStub.mock.calls
    .filter(([, init]) => (init as RequestInit | undefined)?.method === method)
    .map(([, init]) => init as RequestInit);
}

describe("DefinitionSettingsCard", () => {
  beforeEach(() => {
    fetchStub.mockReset();
  });

  it("shows nothing when the definition declares no settings", async () => {
    respond(world({ settings: [], needs_setup: [], takes_secrets: false }));
    const { container } = renderCard();
    await waitFor(() => expect(fetchStub).toHaveBeenCalled());
    expect(container).toBeEmptyDOMElement();
  });

  it("draws one control per type with the default, and says what needs setup", async () => {
    respond(world());
    renderCard();
    expect(await screen.findByLabelText("Verbose")).toBeInTheDocument();
    expect(screen.getByLabelText("Retries")).toHaveAttribute("min", "1");
    expect(screen.getByLabelText("Retries")).toHaveAttribute("max", "10");
    expect(screen.getByLabelText("Mode")).toBeInTheDocument();
    expect(screen.getByLabelText(/Region/)).toBeInTheDocument();
    expect(screen.getByLabelText(/Hosts/)).toHaveValue("a");
    expect(screen.getAllByText("Needs setup").length).toBeGreaterThan(0);
    expect(screen.getByText(/Default: 3\./)).toBeInTheDocument();
    expect(screen.getByText(/no command tool/)).toBeInTheDocument();
  });

  it("sends only what was edited, and never a secret", async () => {
    const user = userEvent.setup();
    respond(world());
    renderCard();
    const retries = await screen.findByLabelText("Retries");
    await user.clear(retries);
    await user.type(retries, "5");
    await user.click(screen.getByRole("button", { name: "Save settings" }));
    await waitFor(() => expect(sent("PATCH")).toHaveLength(1));
    expect(JSON.parse(String(sent("PATCH")[0].body))).toEqual({ values: { RETRIES: 5 } });
  });

  it("refuses a value outside its limits before sending", async () => {
    const user = userEvent.setup();
    respond(world());
    renderCard();
    const retries = await screen.findByLabelText("Retries");
    await user.clear(retries);
    await user.type(retries, "99");
    expect(screen.getByText("Retries must be at most 10.")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Save settings" })).toBeDisabled();
  });

  it("sends a list as its items", async () => {
    const user = userEvent.setup();
    respond(world());
    renderCard();
    const hosts = await screen.findByLabelText(/Hosts/);
    await user.clear(hosts);
    await user.type(hosts, "x{enter}y");
    await user.click(screen.getByRole("button", { name: "Save settings" }));
    await waitFor(() => expect(sent("PATCH")).toHaveLength(1));
    expect(JSON.parse(String(sent("PATCH")[0].body))).toEqual({ values: { HOSTS: ["x", "y"] } });
  });

  it("sets a secret write-only and empties the field", async () => {
    const user = userEvent.setup();
    respond(world());
    renderCard();
    await user.click(await screen.findByRole("button", { name: "Set value" }));
    const field = screen.getByLabelText("New value for API key");
    expect(field).toHaveAttribute("type", "password");
    await user.type(field, "hunter2-value");
    await user.click(screen.getByRole("button", { name: "Save value" }));
    await waitFor(() => expect(sent("PUT")).toHaveLength(1));
    expect(JSON.parse(String(sent("PUT")[0].body))).toEqual({ value: "hunter2-value" });
    expect(screen.queryByDisplayValue("hunter2-value")).not.toBeInTheDocument();
  });

  it("clears a secret that is set", async () => {
    const user = userEvent.setup();
    const secret = view(
      { name: "API_KEY", label: "API key", type: "secret", required: true },
      { value: null, is_set: true }
    );
    respond(world({ settings: [secret], needs_setup: [] }));
    renderCard();
    expect(await screen.findByText("Set")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Clear" }));
    await waitFor(() => expect(sent("DELETE")).toHaveLength(1));
  });

  it("says daemons read their values when they start", async () => {
    respond(world({ has_daemons: true }));
    renderCard();
    expect(await screen.findByText(/read their values when they start/)).toBeInTheDocument();
  });

  it("says a service's daemons pick up a change when the container next starts", async () => {
    fetchStub.mockImplementation(async (url: string) => {
      if (url === "http://localhost:8000/api/admin/tools/services/svc-1/settings") {
        return jsonResponse(world({ kind: "service", has_daemons: true, takes_secrets: false }));
      }
      return jsonResponse({ detail: "unexpected" }, 404);
    });
    render(
      <AdminAuthWrapper>
        <DefinitionSettingsCard kind="services" recordId="svc-1" />
      </AdminAuthWrapper>
    );
    expect(await screen.findByText(/container next starts/)).toBeInTheDocument();
    expect(screen.queryByText(/after a Stop/)).not.toBeInTheDocument();
  });

  it("shows the settings only the draft declares in their own group, settable before publishing", async () => {
    respond(
      world({
        kind: "service",
        settings: [DECLARATIONS[0]],
        draft_settings: [
          view({ name: "ENDPOINT", label: "Endpoint", type: "text", default: "", max_length: 40 }),
        ],
        needs_setup: [],
      })
    );
    renderCard();
    expect(await screen.findByText("Declared by the draft")).toBeInTheDocument();
    expect(screen.getByText(/ignore these until the draft is published/)).toBeInTheDocument();
    expect(screen.getByLabelText(/Endpoint/)).toBeInTheDocument();
    expect(screen.getByLabelText(/Verbose/)).toBeInTheDocument();
  });

  it("says a workspace's background processes read their values in the next session", async () => {
    respond(world({ has_daemons: true }));
    renderCard();
    expect(
      await screen.findByText(/in the next session; a Stop does not re-read them/)
    ).toBeInTheDocument();
  });

  it("flags a setting an update reset, once", async () => {
    const user = userEvent.setup();
    respond(
      world({
        notices: [
          {
            name: "RETRIES",
            reason: "Retries must be at most 10.",
            created_at: "2026-12-29T00:00:00Z",
          },
        ],
      })
    );
    renderCard();
    expect(await screen.findByText(/RETRIES was reset after the update/)).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Dismiss" }));
    await waitFor(() => expect(sent("PATCH")).toHaveLength(1));
    expect(JSON.parse(String(sent("PATCH")[0].body))).toEqual({ dismiss_notices: ["RETRIES"] });
  });
});
