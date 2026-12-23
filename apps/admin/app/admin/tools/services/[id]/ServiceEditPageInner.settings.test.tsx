/**
 * Sociable tests for the Packages, Network, Auth and Settings tabs of
 * `/admin/tools/services/[id]`.
 *
 * Cluster: ServiceEditPageInner -> ServicePackagesTab / ServiceNetworkTab /
 * ServiceAuthTab / ServiceSettingsTab (+ the environments' package editors,
 * TabSaveRow, DeleteServiceModal) -> useClient (real) -> fetch (seam).
 * External seams mocked: fetch, next/navigation.
 *
 * Behaviour verified:
 *   1. Packages: PATCH carries only the changed fields; a change to the image
 *      says a build and a new version are queued and links to Status.
 *   2. Network: one entry per line is sent; a 422 `network_allowlist[i]` is
 *      shown under the textarea naming the textarea's line.
 *   3. Auth: the mode's own fields; the OAuth client secret is write-only (a
 *      stored one is only "A secret is set", blank keeps it, the typed value
 *      is gone after saving); changing the mode warns that employees'
 *      credentials are removed.
 *   4. Settings: ranges are checked before a request; only changed values are
 *      sent; Delete is a plain confirm that returns to the list.
 *   5. A tab with unsaved edits carries a mark and keeps them across tabs.
 */
import { render, screen, waitFor, within } from "@testing-library/react";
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

describe("Packages tab", () => {
  it("sends only what changed and says a build and a new version are queued", async () => {
    routeFetch(fetchStub, {
      [`GET ${SVC}`]: () => service(),
      [`PATCH ${SVC}`]: ({ body }) =>
        service({ packages: body.packages, image_status: "building" }),
      [`GET ${BASE}/containers`]: () => [],
    });
    const user = userEvent.setup();
    renderPage("packages");
    await screen.findByLabelText("Base image");
    expect(screen.getByLabelText("Base image")).toHaveValue("debian:trixie-slim");
    expect(screen.getByRole("button", { name: "Save packages" })).toBeDisabled();

    await user.click(screen.getByRole("button", { name: "Add package" }));
    await user.type(screen.getByLabelText("Package 1"), "curl");
    expect(screen.getByRole("tab", { name: /Packages/ })).toHaveTextContent("unsaved changes");
    await user.click(screen.getByRole("button", { name: "Save packages" }));

    expect(await screen.findByTestId("service-tab-note")).toHaveTextContent(
      "A new image is being built and a new version is queued."
    );
    expect(calls(fetchStub, "PATCH")[0].body).toEqual({ packages: ["curl"] });

    await user.click(screen.getByRole("button", { name: "See the Status tab" }));
    expect(nav.get().get("tab")).toBe("status");
  });

  it("shows the pip list for Python and the npm list for Node.js", async () => {
    routeFetch(fetchStub, {
      [`GET ${SVC}`]: () => service({ runtime: "node", npm_packages: ["lodash"] }),
      [`PATCH ${SVC}`]: ({ body }) => service({ runtime: "node", npm_packages: body.npm_packages }),
    });
    const user = userEvent.setup();
    renderPage("packages");
    expect(await screen.findByLabelText("npm package 1")).toHaveValue("lodash");
    expect(screen.queryByLabelText(/^pip package/)).not.toBeInTheDocument();
    await user.type(screen.getByLabelText("npm package 1"), "@4.17.21");
    await user.click(screen.getByRole("button", { name: "Save packages" }));
    await waitFor(() => expect(calls(fetchStub, "PATCH")).toHaveLength(1));
    expect(calls(fetchStub, "PATCH")[0].body).toEqual({ npm_packages: ["lodash@4.17.21"] });
  });

  it("shows a refusal under the package it names", async () => {
    routeFetch(fetchStub, {
      [`GET ${SVC}`]: () => service({ packages: ["curl"] }),
      [`PATCH ${SVC}`]: () =>
        jsonResponse(
          {
            detail: {
              code: "package_name_invalid",
              field: "packages[0]",
              message: "Bad Debian package name.",
            },
          },
          422
        ),
    });
    const user = userEvent.setup();
    renderPage("packages");
    await user.type(await screen.findByLabelText("Package 1"), "X");
    await user.click(screen.getByRole("button", { name: "Save packages" }));
    expect(await screen.findByText("Bad Debian package name.")).toBeInTheDocument();
  });
});

describe("Network tab", () => {
  it("explains the entries and sends one per non-blank line", async () => {
    routeFetch(fetchStub, {
      [`GET ${SVC}`]: () =>
        service({ network_access: "allowlist", network_allowlist: ["api.example.com"] }),
      [`PATCH ${SVC}`]: ({ body }) =>
        service({ network_access: "allowlist", network_allowlist: body.network_allowlist }),
    });
    const user = userEvent.setup();
    renderPage("network");
    const box = await screen.findByLabelText("Network allowlist");
    expect(box).toHaveValue("api.example.com");
    expect(
      screen.getByText(/Where the service may connect: host \(ports 80 and 443, public addresses\)/)
    ).toBeInTheDocument();

    await user.click(box);
    await user.keyboard("{Control>}{End}{/Control}{Enter}{Enter}10.0.0.5:8443{Enter}");
    await user.click(screen.getByRole("button", { name: "Save network access" }));
    expect(await screen.findByTestId("service-tab-note")).toHaveTextContent(
      "Saved. It applies from the next call; no new version was created."
    );
    expect(calls(fetchStub, "PATCH")[0].body).toEqual({
      network_access: "allowlist",
      network_allowlist: ["api.example.com", "10.0.0.5:8443"],
    });
  });

  it("names the textarea line the server refused", async () => {
    routeFetch(fetchStub, {
      [`GET ${SVC}`]: () => service(),
      [`PATCH ${SVC}`]: () =>
        jsonResponse(
          {
            detail: {
              code: "network_allowlist_invalid",
              field: "network_allowlist[1]",
              message: "'not a host' is not a host name.",
            },
          },
          422
        ),
    });
    const user = userEvent.setup();
    renderPage("network");
    const box = await screen.findByLabelText("Network allowlist");
    await user.type(box, "a.example.com{Enter}{Enter}not a host");
    await user.click(screen.getByRole("button", { name: "Save network access" }));
    expect(await screen.findByText("Line 3: 'not a host' is not a host name.")).toBeInTheDocument();
    expect(box).toHaveAttribute("aria-invalid", "true");
    // Editing clears it.
    await user.type(box, "x");
    expect(screen.queryByText(/Line 3:/)).not.toBeInTheDocument();
  });
});

describe("Auth tab", () => {
  it("offers the credential scheme and a header name only when they apply", async () => {
    routeFetch(fetchStub, {
      [`GET ${SVC}`]: () => service(),
      [`PATCH ${SVC}`]: () =>
        service({
          auth_type: "static_api_key",
          credential_scheme: "header",
          credential_header: "X-Api-Key",
        }),
    });
    const user = userEvent.setup();
    renderPage("auth");
    const mode = await screen.findByLabelText("Authentication");
    expect(mode).toHaveValue("none");
    expect(screen.queryByLabelText("Credential")).not.toBeInTheDocument();

    await user.selectOptions(mode, "static_api_key");
    await user.selectOptions(screen.getByLabelText("Credential"), "header");
    await user.type(screen.getByLabelText("Header name"), "X-Api-Key");
    await user.click(screen.getByRole("button", { name: "Save authentication" }));
    await waitFor(() => expect(calls(fetchStub, "PATCH")).toHaveLength(1));
    expect(calls(fetchStub, "PATCH")[0].body).toEqual({
      auth_type: "static_api_key",
      credential_scope: "per_user",
      credential_scheme: "header",
      credential_header: "X-Api-Key",
    });
    expect(await screen.findByTestId("service-tab-note")).toHaveTextContent("Saved.");
  });

  it("warns that changing the mode removes the credentials employees stored", async () => {
    routeFetch(fetchStub, {
      [`GET ${SVC}`]: () => service({ auth_type: "static_api_key" }),
    });
    const user = userEvent.setup();
    renderPage("auth");
    const mode = await screen.findByLabelText("Authentication");
    expect(
      screen.getByText(/Changing the mode or the OAuth settings removes the credentials employees/)
    ).toBeInTheDocument();
    expect(screen.queryByTestId("service-auth-removes-warning")).not.toBeInTheDocument();
    await user.selectOptions(mode, "none");
    expect(screen.getByTestId("service-auth-removes-warning")).toHaveTextContent(
      "Saving this removes the credentials employees stored."
    );
  });

  it("keeps the OAuth client secret write-only", async () => {
    routeFetch(fetchStub, {
      [`GET ${SVC}`]: () => service(),
      [`PATCH ${SVC}`]: () =>
        service({
          auth_type: "oauth",
          oauth_authorize_url: "https://idp.example.com/authorize",
          oauth_token_url: "https://idp.example.com/token",
          oauth_client_id: "cid",
          oauth_scopes: ["read", "write"],
          has_oauth_client_secret: true,
        }),
    });
    const user = userEvent.setup();
    renderPage("auth");
    await user.selectOptions(await screen.findByLabelText("Authentication"), "oauth");
    // Everything is required; nothing is sent until it is there.
    await user.click(screen.getByRole("button", { name: "Save authentication" }));
    expect(await screen.findByText("Enter the authorize URL.")).toBeInTheDocument();
    expect(screen.getByText("Enter the client secret.")).toBeInTheDocument();
    expect(calls(fetchStub, "PATCH")).toEqual([]);

    await user.type(screen.getByLabelText("Authorize URL"), "https://idp.example.com/authorize");
    await user.type(screen.getByLabelText("Token URL"), "https://idp.example.com/token");
    await user.type(screen.getByLabelText("Client ID"), "cid");
    await user.type(screen.getByLabelText("Client secret"), "s3cret-value");
    await user.type(screen.getByLabelText("Scopes"), "read{Enter}write");
    await user.click(screen.getByRole("button", { name: "Save authentication" }));

    await waitFor(() => expect(calls(fetchStub, "PATCH")).toHaveLength(1));
    expect(calls(fetchStub, "PATCH")[0].body).toEqual({
      auth_type: "oauth",
      oauth_authorize_url: "https://idp.example.com/authorize",
      oauth_token_url: "https://idp.example.com/token",
      oauth_client_id: "cid",
      oauth_scopes: ["read", "write"],
      oauth_client_secret: "s3cret-value",
    });
    // After saving, the secret is only "set": the field is empty and the value is nowhere.
    expect(await screen.findByText(/A secret is set\./)).toBeInTheDocument();
    expect(screen.getByLabelText("Client secret")).toHaveValue("");
    expect(document.body.innerHTML).not.toContain("s3cret-value");
  });

  it("shows a refusal under the field it names", async () => {
    routeFetch(fetchStub, {
      [`GET ${SVC}`]: () => service({ auth_type: "oauth", has_oauth_client_secret: true }),
      [`PATCH ${SVC}`]: () =>
        jsonResponse(
          {
            detail: {
              code: "oauth_https_required",
              field: "oauth_token_url",
              message: "The token URL must use https.",
            },
          },
          422
        ),
    });
    const user = userEvent.setup();
    renderPage("auth");
    await user.type(await screen.findByLabelText("Authorize URL"), "https://a/authorize");
    await user.type(screen.getByLabelText("Token URL"), "http://a/token");
    await user.type(screen.getByLabelText("Client ID"), "cid");
    await user.click(screen.getByRole("button", { name: "Save authentication" }));
    expect(await screen.findByText("The token URL must use https.")).toBeInTheDocument();
  });
});

describe("Settings tab", () => {
  it("sends only the settings that changed", async () => {
    routeFetch(fetchStub, {
      [`GET ${SVC}`]: () => service(),
      [`PATCH ${SVC}`]: ({ body }) =>
        service({ enabled: body.enabled, call_timeout_seconds: body.call_timeout_seconds }),
    });
    const user = userEvent.setup();
    renderPage("settings");
    expect(await screen.findByLabelText("Name")).toHaveValue("Customer lookup");
    expect(
      screen.getByText(/Switch off to stop employees' calls; Try it still works\./)
    ).toBeInTheDocument();
    await user.click(screen.getByRole("switch", { name: "Enabled" }));
    const timeout = screen.getByLabelText("Call timeout (seconds)");
    await user.clear(timeout);
    await user.type(timeout, "30");
    await user.click(screen.getByRole("button", { name: "Save settings" }));
    expect(await screen.findByTestId("service-tab-note")).toHaveTextContent("Saved.");
    expect(calls(fetchStub, "PATCH")[0].body).toEqual({ enabled: false, call_timeout_seconds: 30 });
    expect(screen.getByText("Disabled")).toBeInTheDocument();
  });

  it("checks the ranges before asking the server", async () => {
    routeFetch(fetchStub, { [`GET ${SVC}`]: () => service() });
    const user = userEvent.setup();
    renderPage("settings");
    const timeout = await screen.findByLabelText("Call timeout (seconds)");
    await user.clear(timeout);
    await user.type(timeout, "601");
    const idle = screen.getByLabelText("Idle timeout (seconds)");
    await user.clear(idle);
    await user.type(idle, "20");
    await user.click(screen.getByRole("button", { name: "Save settings" }));
    expect(
      await screen.findByText("The call timeout (seconds) must be a whole number from 1 to 600.")
    ).toBeInTheDocument();
    expect(
      screen.getByText("The idle timeout (seconds) must be a whole number from 60 to 86400.")
    ).toBeInTheDocument();
    expect(calls(fetchStub, "PATCH")).toEqual([]);
  });

  it("shows what the memory allows and each call's share", async () => {
    routeFetch(fetchStub, { [`GET ${SVC}`]: () => service() });
    renderPage("settings");
    await screen.findByLabelText("Maximum concurrent calls");
    expect(
      screen.getByText(
        "1 to 5 with this memory (each call needs at least 320 MiB). Beyond the limit, calls wait or are refused as busy."
      )
    ).toBeInTheDocument();
    expect(screen.queryByTestId("service-concurrency-warning")).not.toBeInTheDocument();
  });

  it("shows the server's refusal of a count the memory cannot carry under the field", async () => {
    const message =
      "8 concurrent calls with 2048 MiB give each call 236 MiB; the minimum is 320 MiB. Lower concurrent calls to 5 or fewer, or raise memory to 2720 MiB or more.";
    routeFetch(fetchStub, {
      [`GET ${SVC}`]: () => service(),
      [`PATCH ${SVC}`]: () =>
        jsonResponse(
          {
            detail: {
              code: "max_concurrent_calls_too_high",
              field: "max_concurrent_calls",
              message,
            },
          },
          422
        ),
    });
    const user = userEvent.setup();
    renderPage("settings");
    const field = await screen.findByLabelText("Maximum concurrent calls");
    await user.clear(field);
    await user.type(field, "8");
    await user.click(screen.getByRole("button", { name: "Save settings" }));
    expect(await screen.findByText(message)).toBeInTheDocument();
    expect(calls(fetchStub, "PATCH")[0].body).toEqual({ max_concurrent_calls: 8 });
  });

  it("warns about a service saved above the limit and still saves its other settings", async () => {
    routeFetch(fetchStub, {
      [`GET ${SVC}`]: () => service({ max_concurrent_calls: 8 }),
      [`PATCH ${SVC}`]: ({ body }) =>
        service({ max_concurrent_calls: 8, call_timeout_seconds: body.call_timeout_seconds }),
    });
    const user = userEvent.setup();
    renderPage("settings");
    await screen.findByLabelText("Maximum concurrent calls");
    expect(screen.getByTestId("service-concurrency-warning")).toHaveTextContent(
      "This service is set to 8 concurrent calls, but its 2048 MiB of memory carries 5: calls beyond 5 wait for a free slot, and each may use about 377 MiB. Lower the number to 5 or fewer, or raise the memory to 2720 MiB or more."
    );
    const timeout = screen.getByLabelText("Call timeout (seconds)");
    await user.clear(timeout);
    await user.type(timeout, "30");
    await user.click(screen.getByRole("button", { name: "Save settings" }));
    expect(await screen.findByTestId("service-tab-note")).toHaveTextContent("Saved.");
    // The count was not touched, so it is not sent.
    expect(calls(fetchStub, "PATCH")[0].body).toEqual({ call_timeout_seconds: 30 });
  });

  it("shows what the memory buys and follows the typed value", async () => {
    routeFetch(fetchStub, { [`GET ${SVC}`]: () => service() });
    const user = userEvent.setup();
    renderPage("settings");
    const memory = await screen.findByLabelText("Memory (MiB)");
    expect(memory).toHaveValue("2048");
    expect(
      screen.getByText(
        "1024 to 16384. Each call may use about 377 MiB with 5 concurrent calls; up to 5 concurrent calls fit."
      )
    ).toBeInTheDocument();
    await user.clear(memory);
    await user.type(memory, "4096");
    expect(
      screen.getByText(
        "1024 to 16384. Each call may use about 787 MiB with 5 concurrent calls; up to 12 concurrent calls fit."
      )
    ).toBeInTheDocument();
  });

  it("never shows a negative count or share for a memory below the temporary space", async () => {
    routeFetch(fetchStub, { [`GET ${SVC}`]: () => service() });
    const user = userEvent.setup();
    renderPage("settings");
    const memory = await screen.findByLabelText("Memory (MiB)");
    await user.clear(memory);
    await user.type(memory, "100");
    expect(
      screen.getByText(
        "1024 to 16384. Each call may use about 0 MiB with 5 concurrent calls; up to 0 concurrent calls fit."
      )
    ).toBeInTheDocument();
    expect(screen.getByText(/^1 to 0 with this memory/)).toBeInTheDocument();
  });

  it("sends only the memory when only the memory changed", async () => {
    routeFetch(fetchStub, {
      [`GET ${SVC}`]: () => service(),
      [`PATCH ${SVC}`]: ({ body }) => service({ memory_mib: body.memory_mib }),
    });
    const user = userEvent.setup();
    renderPage("settings");
    const memory = await screen.findByLabelText("Memory (MiB)");
    await user.clear(memory);
    await user.type(memory, "4096");
    await user.click(screen.getByRole("button", { name: "Save settings" }));
    expect(await screen.findByTestId("service-tab-note")).toHaveTextContent("Saved.");
    expect(calls(fetchStub, "PATCH")[0].body).toEqual({ memory_mib: 4096 });
  });

  it("shows the threads per call with their helper and sends only them when only they changed", async () => {
    routeFetch(fetchStub, {
      [`GET ${SVC}`]: () => service(),
      [`PATCH ${SVC}`]: ({ body }) => service({ call_nproc: body.call_nproc }),
    });
    const user = userEvent.setup();
    renderPage("settings");
    const threads = await screen.findByLabelText("Threads per call");
    expect(threads).toHaveValue("64");
    expect(
      screen.getByText(
        "64 to 512. How many processes and threads one call may run. Raise it only for software that needs many, such as a headless browser (256). One call can then use more of this service's container, never another service's."
      )
    ).toBeInTheDocument();
    await user.clear(threads);
    await user.type(threads, "256");
    await user.click(screen.getByRole("button", { name: "Save settings" }));
    expect(await screen.findByTestId("service-tab-note")).toHaveTextContent("Saved.");
    expect(calls(fetchStub, "PATCH")[0].body).toEqual({ call_nproc: 256 });
  });

  it("checks the threads per call range before asking the server", async () => {
    routeFetch(fetchStub, { [`GET ${SVC}`]: () => service() });
    const user = userEvent.setup();
    renderPage("settings");
    const threads = await screen.findByLabelText("Threads per call");
    for (const bad of ["63", "513"]) {
      await user.clear(threads);
      await user.type(threads, bad);
      await user.click(screen.getByRole("button", { name: "Save settings" }));
      expect(
        await screen.findByText("The threads per call must be a whole number from 64 to 512.")
      ).toBeInTheDocument();
    }
    expect(calls(fetchStub, "PATCH")).toHaveLength(0);
  });

  it("checks the memory range before asking the server", async () => {
    routeFetch(fetchStub, { [`GET ${SVC}`]: () => service() });
    const user = userEvent.setup();
    renderPage("settings");
    const memory = await screen.findByLabelText("Memory (MiB)");
    await user.clear(memory);
    await user.type(memory, "512");
    await user.click(screen.getByRole("button", { name: "Save settings" }));
    expect(
      await screen.findByText("The memory (MiB) must be a whole number from 1024 to 16384.")
    ).toBeInTheDocument();
    expect(calls(fetchStub, "PATCH")).toEqual([]);
  });

  it("deletes through a plain confirm and goes back to the list", async () => {
    routeFetch(fetchStub, {
      [`GET ${SVC}`]: () => service(),
      [`DELETE ${SVC}`]: () => jsonResponse(null, 204),
    });
    const user = userEvent.setup();
    renderPage("settings");
    await user.click(await screen.findByRole("button", { name: "Delete" }));
    const dialog = await screen.findByRole("dialog");
    expect(within(dialog).queryByRole("textbox")).not.toBeInTheDocument();
    await user.click(within(dialog).getByRole("button", { name: "Delete" }));
    await waitFor(() => expect(routerPush).toHaveBeenCalledWith("/admin/tools/services"));
    expect(calls(fetchStub, "DELETE")).toHaveLength(1);
  });
});

describe("unsaved edits", () => {
  it("mark their tab and survive a switch to another tab", async () => {
    routeFetch(fetchStub, { [`GET ${SVC}`]: () => service() });
    const user = userEvent.setup();
    renderPage("network");
    const box = await screen.findByLabelText("Network allowlist");
    await user.type(box, "a.example.com");
    expect(screen.getByRole("tab", { name: /Network/ })).toHaveTextContent("unsaved changes");
    await user.click(screen.getByRole("tab", { name: "Settings" }));
    await user.click(screen.getByRole("tab", { name: /Network/ }));
    expect(screen.getByLabelText("Network allowlist")).toHaveValue("a.example.com");
  });
});

describe("Runs on", () => {
  const RUNNERS = {
    runners: [
      {
        id: "r1",
        display_name: "Berlin",
        base_url: "https://berlin.test",
        has_token: true,
        enabled: true,
        is_default: true,
        check_ok: true,
        in_use: { environments: 0, services: 1, live_sessions: 0, live_containers: 0 },
        created_at: "2026-11-04T08:00:00Z",
        updated_at: "2026-11-04T08:00:00Z",
      },
      {
        id: "r2",
        display_name: "Paris",
        base_url: "https://paris.test",
        has_token: true,
        enabled: true,
        is_default: false,
        check_ok: true,
        in_use: { environments: 0, services: 0, live_sessions: 0, live_containers: 0 },
        created_at: "2026-11-04T08:00:00Z",
        updated_at: "2026-11-04T08:00:00Z",
      },
    ],
    implicit_default: null,
  };
  const SANDBOX_RUNNERS = "GET /api/admin/system/sandbox-runners";

  it("shows where the service runs, and moves it only after a confirm, sending only runner_id", async () => {
    routeFetch(fetchStub, {
      [`GET ${SVC}`]: () => service(),
      [SANDBOX_RUNNERS]: () => RUNNERS,
      [`PATCH ${SVC}`]: ({ body }) => service({ runner_id: body.runner_id }),
    });
    const user = userEvent.setup();
    renderPage("settings");
    const select = (await screen.findByLabelText("Runs on")) as HTMLSelectElement;
    await screen.findByRole("option", { name: "Paris" });
    expect(select.value).toBe("");
    await user.selectOptions(select, "r2");
    expect(calls(fetchStub, "PATCH")).toHaveLength(0);
    expect(screen.getByTestId("runs-on-confirm")).toHaveTextContent(
      "Move Customer lookup to Paris? Its running sessions end now, and its image is built again on Paris before the next call."
    );
    await user.click(screen.getByRole("button", { name: "Move" }));
    await waitFor(() => expect(calls(fetchStub, "PATCH")).toHaveLength(1));
    expect(calls(fetchStub, "PATCH")[0].body).toEqual({ runner_id: "r2" });
  });

  it("follows the default again with an explicit null", async () => {
    routeFetch(fetchStub, {
      [`GET ${SVC}`]: () => service({ runner_id: "r2" }),
      [SANDBOX_RUNNERS]: () => RUNNERS,
      [`PATCH ${SVC}`]: ({ body }) => service({ runner_id: body.runner_id }),
    });
    const user = userEvent.setup();
    renderPage("settings");
    const select = (await screen.findByLabelText("Runs on")) as HTMLSelectElement;
    await waitFor(() => expect(select.value).toBe("r2"));
    await user.selectOptions(select, "");
    await user.click(screen.getByRole("button", { name: "Move" }));
    await waitFor(() => expect(calls(fetchStub, "PATCH")).toHaveLength(1));
    expect(calls(fetchStub, "PATCH")[0].body).toEqual({ runner_id: null });
  });

  it("never sends runner_id when the other settings are saved", async () => {
    routeFetch(fetchStub, {
      [`GET ${SVC}`]: () => service({ runner_id: "r2" }),
      [SANDBOX_RUNNERS]: () => RUNNERS,
      [`PATCH ${SVC}`]: ({ body }) => service({ runner_id: "r2", enabled: body.enabled }),
    });
    const user = userEvent.setup();
    renderPage("settings");
    await screen.findByLabelText("Runs on");
    await user.click(screen.getByRole("switch", { name: "Enabled" }));
    await user.click(screen.getByRole("button", { name: "Save settings" }));
    await waitFor(() => expect(calls(fetchStub, "PATCH")).toHaveLength(1));
    expect(Object.keys(calls(fetchStub, "PATCH")[0].body)).not.toContain("runner_id");
  });

  it("says kept processes end too for a service that keeps a process per employee", async () => {
    routeFetch(fetchStub, {
      [`GET ${SVC}`]: () =>
        service({ lifecycle: "per_user", lifecycle_options: ["per_call", "per_user"] }),
      [SANDBOX_RUNNERS]: () => RUNNERS,
    });
    const user = userEvent.setup();
    renderPage("settings");
    await screen.findByRole("option", { name: "Paris" });
    await user.selectOptions(screen.getByLabelText("Runs on"), "r2");
    expect(screen.getByTestId("runs-on-confirm")).toHaveTextContent(
      "running sessions and kept processes end now"
    );
  });

  it("flags a runner that is down", async () => {
    routeFetch(fetchStub, {
      [`GET ${SVC}`]: () =>
        service({
          runner: {
            id: "r1",
            display_name: "Berlin",
            is_default: true,
            enabled: true,
            check_ok: false,
            check_error: "Connection refused",
          },
        }),
      [SANDBOX_RUNNERS]: () => RUNNERS,
    });
    renderPage("settings");
    expect(await screen.findByText("Runner unreachable")).toBeInTheDocument();
  });
});

describe("Service CPUs", () => {
  const LOCAL = {
    id: "r1",
    display_name: "Local",
    is_default: true,
    enabled: true,
    check_ok: true,
    default_cpus: 2,
    default_memory_mib: 4096,
    default_work_mib: 1024,
    max_cpus: 4,
    max_memory_mib: 8192,
    max_work_mib: 2048,
  };

  it("shows the CPUs empty beside Memory with the runner's default and the helper, and Memory names the maximum", async () => {
    routeFetch(fetchStub, { [`GET ${SVC}`]: () => service({ runner: LOCAL }) });
    renderPage("settings");
    const cpus = await screen.findByLabelText("CPUs");
    expect(cpus).toHaveValue("");
    expect(cpus).toHaveAttribute("placeholder", "Runner default (2)");
    expect(
      screen.getByText(/^Changes replace the warm container on its next call\./)
    ).toBeInTheDocument();
    expect(screen.getByText(/at most 8 GiB on Local\./)).toBeInTheDocument();
  });

  it("sends only the CPUs when only they changed, and null when cleared", async () => {
    let stored: number | null = null;
    routeFetch(fetchStub, {
      [`GET ${SVC}`]: () => service({ runner: LOCAL, cpus: stored }),
      [`PATCH ${SVC}`]: ({ body }) => {
        stored = body.cpus as number | null;
        return service({ runner: LOCAL, cpus: stored });
      },
    });
    const user = userEvent.setup();
    renderPage("settings");
    const cpus = await screen.findByLabelText("CPUs");
    await user.type(cpus, "4");
    await user.click(screen.getByRole("button", { name: "Save settings" }));
    expect(await screen.findByTestId("service-tab-note")).toHaveTextContent("Saved.");
    expect(calls(fetchStub, "PATCH")[0].body).toEqual({ cpus: 4 });

    await user.clear(screen.getByLabelText("CPUs"));
    await user.click(screen.getByRole("button", { name: "Save settings" }));
    await waitFor(() => expect(calls(fetchStub, "PATCH")).toHaveLength(2));
    expect(calls(fetchStub, "PATCH")[1].body).toEqual({ cpus: null });
  });

  it("an ordinary settings save sends no CPUs", async () => {
    routeFetch(fetchStub, {
      [`GET ${SVC}`]: () => service({ runner: LOCAL, cpus: 3 }),
      [`PATCH ${SVC}`]: ({ body }) =>
        service({ runner: LOCAL, cpus: 3, call_timeout_seconds: body.call_timeout_seconds }),
    });
    const user = userEvent.setup();
    renderPage("settings");
    const timeout = await screen.findByLabelText("Call timeout (seconds)");
    await user.clear(timeout);
    await user.type(timeout, "30");
    await user.click(screen.getByRole("button", { name: "Save settings" }));
    expect(await screen.findByTestId("service-tab-note")).toHaveTextContent("Saved.");
    expect(calls(fetchStub, "PATCH")[0].body).toEqual({ call_timeout_seconds: 30 });
  });

  it("shows a refusal from the runner under the CPUs field", async () => {
    routeFetch(fetchStub, {
      [`GET ${SVC}`]: () => service({ runner: LOCAL }),
      [`PATCH ${SVC}`]: () =>
        jsonResponse(
          {
            detail: {
              code: "size_exceeds_runner",
              field: "cpus",
              message:
                "«Svc» asks for 8 CPUs; the «Local» sandbox runner allows at most 4 CPUs per sandbox. Raise the runner's maximum in System → Sandbox runners, or choose a larger runner.",
              runner_id: "r-big",
            },
          },
          422
        ),
    });
    const user = userEvent.setup();
    renderPage("settings");
    const cpus = await screen.findByLabelText("CPUs");
    await user.type(cpus, "8");
    await user.click(screen.getByRole("button", { name: "Save settings" }));
    expect(
      await screen.findByText(/the «Local» sandbox runner allows at most 4 CPUs per sandbox/)
    ).toBeInTheDocument();
    expect(cpus).toHaveAttribute("aria-invalid", "true");
    expect(screen.getByTestId("sandbox-refusal-link")).toHaveAttribute(
      "href",
      "/admin/system?tab=sandbox-runners&runner=r-big"
    );
  });

  it("refuses CPUs that are not a whole number before sending", async () => {
    routeFetch(fetchStub, { [`GET ${SVC}`]: () => service({ runner: LOCAL }) });
    const user = userEvent.setup();
    renderPage("settings");
    await user.type(await screen.findByLabelText("CPUs"), "1.5");
    await user.click(screen.getByRole("button", { name: "Save settings" }));
    expect(await screen.findByText(/CPUs: enter a whole number/)).toBeInTheDocument();
    expect(calls(fetchStub, "PATCH")).toHaveLength(0);
  });
});
