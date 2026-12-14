/**
 * Sociable tests for a service's network access: the Network tab's radio
 * group, the credential guard's disabled states (Any public website off while the service
 * has a secret or an auth mode; the Auth and Secrets controls off on a public-web service).
 *
 * Cluster: ServiceEditPageInner -> ServiceNetworkTab / ServiceAuthTab / ServiceSecretsTab
 * (+ AddServiceSecret, TabSaveRow) -> useClient (real) -> fetch (seam).
 * External seams mocked: fetch, next/navigation.
 */
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeAll, beforeEach, describe, expect, it, vi } from "vitest";
import { AuthProvider } from "@/lib/auth";
import {
  BASE,
  calls,
  installReplaceState,
  jsonResponse,
  nav,
  routeFetch,
  service,
} from "../testSupport";
import { ServiceEditPageInner } from "./ServiceEditPageInner";

const fetchStub = vi.hoisted(() => {
  const stub = vi.fn();
  vi.stubGlobal("fetch", stub);
  return stub;
});
const routerPush = vi.hoisted(() => vi.fn());
vi.mock("next/navigation", async () => {
  const support = await import("../testSupport");
  return support.navigationMock("/admin/tools/services/svc-1", routerPush);
});

process.env.NEXT_PUBLIC_API_URL = "http://localhost:8000";

const SVC = `${BASE}/svc-1`;

function renderPage(tab: string) {
  localStorage.setItem("collhive_token", "test-token");
  nav.set(`tab=${tab}`);
  return render(
    <AuthProvider>
      <ServiceEditPageInner serviceId="svc-1" />
    </AuthProvider>
  );
}

beforeAll(() => installReplaceState());
beforeEach(() => {
  fetchStub.mockReset();
  routerPush.mockReset();
  localStorage.clear();
});

const WEB_TEXT =
  "This service can reach any public website on ports 80 and 443. It cannot have secrets or employee credentials.";

describe("Network tab", () => {
  it("offers the three choices with their helper texts, the stored one selected", async () => {
    routeFetch(fetchStub, { [`GET ${SVC}`]: () => service() });
    renderPage("network");
    const none = await screen.findByRole("radio", { name: "No network" });
    expect(screen.getByRole("radiogroup", { name: "Network access" })).toBeInTheDocument();
    expect(none).toBeChecked();
    expect(screen.getByRole("radio", { name: "Listed hosts" })).not.toBeChecked();
    expect(screen.getByRole("radio", { name: "Any public website" })).not.toBeChecked();
    expect(screen.getByText("This service cannot connect anywhere.")).toBeInTheDocument();
    expect(screen.getByText(WEB_TEXT)).toBeInTheDocument();
    expect(screen.getByLabelText("Network allowlist")).toBeInTheDocument();
  });

  it("saves Any public website as an access with an empty allowlist", async () => {
    routeFetch(fetchStub, {
      [`GET ${SVC}`]: () => service(),
      [`PATCH ${SVC}`]: ({ body }) =>
        service({ network_access: body.network_access, network_allowlist: body.network_allowlist }),
    });
    const user = userEvent.setup();
    renderPage("network");
    await user.click(await screen.findByRole("radio", { name: "Any public website" }));
    await user.click(screen.getByRole("button", { name: "Save network access" }));
    expect(await screen.findByTestId("service-tab-note")).toHaveTextContent("Saved.");
    expect(calls(fetchStub, "PATCH")[0].body).toEqual({
      network_access: "public_web",
      network_allowlist: [],
    });
    expect(screen.getByRole("radio", { name: "Any public website" })).toBeChecked();
  });

  it("says to add a host, or choose No network, when Listed hosts has none", async () => {
    routeFetch(fetchStub, { [`GET ${SVC}`]: () => service() });
    const user = userEvent.setup();
    renderPage("network");
    await user.click(await screen.findByRole("radio", { name: "Listed hosts" }));
    await user.click(screen.getByRole("button", { name: "Save network access" }));
    expect(
      await screen.findByText("Add at least one host, or choose No network.")
    ).toBeInTheDocument();
    expect(calls(fetchStub, "PATCH")).toHaveLength(0);
  });

  it("sends No network with an empty allowlist when the hosts are dropped", async () => {
    routeFetch(fetchStub, {
      [`GET ${SVC}`]: () =>
        service({ network_access: "allowlist", network_allowlist: ["api.example.com"] }),
      [`PATCH ${SVC}`]: () => service(),
    });
    const user = userEvent.setup();
    renderPage("network");
    await user.click(await screen.findByRole("radio", { name: "No network" }));
    await user.click(screen.getByRole("button", { name: "Save network access" }));
    expect(await screen.findByTestId("service-tab-note")).toBeInTheDocument();
    expect(calls(fetchStub, "PATCH")[0].body).toEqual({
      network_access: "none",
      network_allowlist: [],
    });
  });

  it.each([
    ["a secret", { has_secrets: true }],
    ["an auth mode", { auth_type: "static_api_key" }],
  ])("turns Any public website off, with the reason, while the service has %s", async (_n, over) => {
    routeFetch(fetchStub, { [`GET ${SVC}`]: () => service(over) });
    renderPage("network");
    const web = await screen.findByRole("radio", { name: "Any public website" });
    expect(web).toBeDisabled();
    expect(screen.getByText(/Remove its secrets and set Auth to None first\./)).toBeInTheDocument();
    expect(screen.getByRole("radio", { name: "Listed hosts" })).toBeEnabled();
  });

  it("shows a server refusal of the guard under the tab", async () => {
    routeFetch(fetchStub, {
      [`GET ${SVC}`]: () => service(),
      [`PATCH ${SVC}`]: () =>
        jsonResponse(
          {
            detail: {
              code: "public_web_with_credential",
              field: "network_access",
              message: "A service that reaches any public website cannot have a credential.",
            },
          },
          422
        ),
    });
    const user = userEvent.setup();
    renderPage("network");
    await user.click(await screen.findByRole("radio", { name: "Any public website" }));
    await user.click(screen.getByRole("button", { name: "Save network access" }));
    expect(await screen.findByTestId("service-tab-error")).toHaveTextContent(
      "cannot have a credential"
    );
  });
});

describe("a service set to Any public website", () => {
  it("disables the Auth tab's mode with the reason", async () => {
    routeFetch(fetchStub, { [`GET ${SVC}`]: () => service({ network_access: "public_web" }) });
    renderPage("auth");
    const mode = await screen.findByLabelText("Authentication", { selector: "select" });
    expect(mode).toBeDisabled();
    expect(
      screen.getByText(
        "This service can reach any public website, so it cannot have employee credentials. Change Network first."
      )
    ).toBeInTheDocument();
  });

  it("disables adding and replacing secrets with the reason", async () => {
    routeFetch(fetchStub, {
      [`GET ${SVC}`]: () => service({ network_access: "public_web" }),
      [`GET ${SVC}/secrets`]: () => ({
        secrets: [],
        referenced: ["API_KEY"],
        missing: ["API_KEY"],
      }),
    });
    renderPage("secrets");
    expect(
      await screen.findByText(
        "This service can reach any public website, so it cannot have secrets. Change Network first."
      )
    ).toBeInTheDocument();
    expect(await screen.findByRole("button", { name: "Set value for API_KEY" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Add secret" })).toBeDisabled();
    expect(screen.getByLabelText("Secret name")).toBeDisabled();
    expect(screen.getByLabelText("Secret value")).toBeDisabled();
  });

  it("leaves them enabled on a service that is not", async () => {
    routeFetch(fetchStub, {
      [`GET ${SVC}`]: () => service(),
      [`GET ${SVC}/secrets`]: () => ({ secrets: [], referenced: [], missing: [] }),
    });
    renderPage("secrets");
    expect(await screen.findByRole("button", { name: "Add secret" })).toBeEnabled();
    expect(screen.queryByTestId("service-secrets-public-web")).not.toBeInTheDocument();
  });
});
