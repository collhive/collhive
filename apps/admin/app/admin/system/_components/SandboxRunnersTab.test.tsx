/**
 * Sociable tests for Admin -> System -> Sandbox runners.
 *
 * Cluster: SandboxRunnersTab -> SandboxRunnerPanel / SandboxRunnerDeleteConfirm / DataTable /
 * RowMenu / InlinePanel / Input / Btn / Pill -> lib/sandboxRunners -> useClient (real) -> the
 * api-client -> fetch (seam). External seams mocked: fetch.
 *
 * Behaviour verified:
 *   1. The list: name with Default pill, address, Enabled/Disabled, health, in-use links, Token set.
 *   2. The implicit dev runner is read-only, with "Add a runner to replace it."
 *   3. Add: create, token on its own route, then a check whose result shows; saved even when the
 *      runner is unreachable; a refusal lands on its field.
 *   4. Edit: only changed fields are sent; the CA clears with null; Replace and Clear token.
 *   5. Check now, Make default, Enable / Disable.
 *   6. The default cannot be disabled or deleted while another runner exists.
 *   7. Delete is confirmed in place; a runner in use names its records; the force confirm shows
 *      only when the server says can_force.
 */
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AuthProvider } from "@/lib/auth";
import { SandboxRunnersTab } from "./SandboxRunnersTab";

const fetchStub = vi.hoisted(() => {
  const stub = vi.fn();
  vi.stubGlobal("fetch", stub);
  return stub;
});
vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: vi.fn() }),
  usePathname: () => "/admin/system",
}));
process.env.NEXT_PUBLIC_API_URL = "http://localhost:8000";

const API = "/api/admin/system/sandbox-runners";

function json(data: unknown, status = 200): Response {
  return new Response(status === 204 ? null : JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function runner(over: Record<string, unknown> = {}) {
  return {
    id: "r1",
    display_name: "Berlin",
    base_url: "https://berlin.test:8100",
    has_token: true,
    tls_ca: null,
    enabled: true,
    is_default: true,
    checked_at: new Date().toISOString(),
    check_ok: true,
    check_error: null,
    reported_runner_id: "default",
    default_cpus: 1,
    default_memory_mib: 2048,
    default_work_mib: 1024,
    max_cpus: 1,
    max_memory_mib: 2048,
    max_work_mib: 1024,
    host_cpus: null,
    host_memory_mib: null,
    in_use: { environments: 3, services: 2, live_sessions: 0, live_containers: 0 },
    created_at: "2026-11-04T08:00:00Z",
    updated_at: "2026-11-04T08:00:00Z",
    ...over,
  };
}

const second = () =>
  runner({
    id: "r2",
    display_name: "Paris",
    base_url: "https://paris.test:8100",
    has_token: false,
    is_default: false,
    check_ok: false,
    check_error: "Connection refused",
    in_use: { environments: 0, services: 0, live_sessions: 0, live_containers: 0 },
  });

type Handler = (init: RequestInit, url: string) => Response | Promise<Response>;
let routes: Record<string, Handler>;

function calls(method: string, suffix = ""): { url: string; body: unknown }[] {
  return fetchStub.mock.calls
    .filter(
      ([url, init]) => (init?.method ?? "GET") === method && String(url).includes(API + suffix)
    )
    .map(([url, init]) => ({
      url: String(url),
      body: init?.body ? JSON.parse(init.body as string) : undefined,
    }));
}

beforeEach(() => {
  fetchStub.mockReset();
  routes = {};
  fetchStub.mockImplementation(async (url: string, init: RequestInit = {}) => {
    const key = `${init.method ?? "GET"} ${String(url).replace("http://localhost:8000", "").split("?")[0]}`;
    const handler = routes[key];
    if (!handler) throw new Error(`unrouted ${key}`);
    return handler(init, String(url));
  });
});

function listRoute(runners: unknown[], implicit: unknown = null) {
  routes[`GET ${API}`] = () => json({ runners, implicit_default: implicit });
}

function renderTab(openRunnerId: string | null = null) {
  localStorage.setItem("collhive_token", "test-token");
  return render(
    <AuthProvider>
      <SandboxRunnersTab openRunnerId={openRunnerId} />
    </AuthProvider>
  );
}

async function pickAction(name: string, action: string) {
  await userEvent.click(await screen.findByRole("button", { name: `Actions for ${name}` }));
  await userEvent.click(screen.getByRole("menuitem", { name: action }));
}

describe("Sandbox runners tab", () => {
  it("lists each runner with its state, health, use and token mark", async () => {
    listRoute([runner(), second()]);
    renderTab();
    const berlin = (await screen.findByText("Berlin")).closest("tr") as HTMLElement;
    expect(within(berlin).getByText("Default")).toBeInTheDocument();
    expect(within(berlin).getByText("https://berlin.test:8100")).toBeInTheDocument();
    expect(within(berlin).getByText("Enabled")).toBeInTheDocument();
    expect(within(berlin).getByText(/^OK · checked/)).toBeInTheDocument();
    expect(within(berlin).getByText("Token set")).toBeInTheDocument();
    const envLink = within(berlin).getByRole("link", { name: "3 environments" });
    expect(envLink).toHaveAttribute("href", "/admin/tools/environments?runner=r1");
    expect(within(berlin).getByRole("link", { name: "2 services" })).toHaveAttribute(
      "href",
      "/admin/tools/services?runner=r1"
    );
    const paris = screen.getByText("Paris").closest("tr") as HTMLElement;
    expect(within(paris).getByText("Connection refused")).toBeInTheDocument();
    expect(within(paris).queryByText("Token set")).toBeNull();
    expect(within(paris).getByText("Not in use")).toBeInTheDocument();
  });

  it("opens the edit panel of the runner the address names, once the list is in", async () => {
    listRoute([runner(), second()]);
    renderTab("r2");
    expect(await screen.findByText("Edit Paris")).toBeInTheDocument();
    expect(screen.queryByText("Edit Berlin")).toBeNull();
  });

  it("drops &runner= from the address when the deep-linked panel is closed", async () => {
    window.history.replaceState(null, "", "/admin/system?tab=sandbox-runners&runner=r2");
    listRoute([runner(), second()]);
    renderTab("r2");
    await screen.findByText("Edit Paris");
    await userEvent.click(screen.getByRole("button", { name: "Close" }));
    expect(screen.queryByText("Edit Paris")).toBeNull();
    expect(window.location.search).toBe("?tab=sandbox-runners");
  });

  it("shows just the list when the address names no runner", async () => {
    listRoute([runner(), second()]);
    renderTab("gone");
    await screen.findByText("Berlin");
    expect(screen.queryByText(/^Edit /)).toBeNull();
    expect(screen.queryByText("Add a sandbox runner")).toBeNull();
  });

  it("shows the implicit dev runner read-only", async () => {
    listRoute([], { display_name: "Development (in-process)", base_url: "http://127.0.0.1:8100" });
    renderTab();
    const box = await screen.findByTestId("implicit-sandbox-runner");
    expect(box).toHaveTextContent("Development (in-process)");
    expect(box).toHaveTextContent("Add a runner to replace it.");
    expect(within(box).queryByRole("button")).toBeNull();
  });

  it("adds a runner, sets its token, then checks it and shows the result even when unreachable", async () => {
    listRoute([]);
    routes[`POST ${API}`] = () => json(runner({ has_token: false, tls_ca: "PEM" }), 201);
    routes[`PUT ${API}/r1/token`] = () => json(runner({ tls_ca: "PEM" }));
    routes[`POST ${API}/r1/check`] = () =>
      json(runner({ check_ok: false, check_error: "Connection refused" }));
    renderTab();
    await userEvent.click(await screen.findByRole("button", { name: "Add runner" }));
    await userEvent.type(screen.getByLabelText("Display name"), "Berlin");
    await userEvent.type(screen.getByLabelText("Address"), "https://berlin.test:8100");
    await userEvent.type(screen.getByLabelText("Access token"), "s3cret");
    await userEvent.type(screen.getByLabelText("TLS certificate authority"), "PEM");
    await userEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(calls("POST", "/r1/check")).toHaveLength(1));
    expect(calls("POST")[0].body).toEqual({
      display_name: "Berlin",
      base_url: "https://berlin.test:8100",
      tls_ca: "PEM",
    });
    expect(calls("PUT", "/r1/token")[0].body).toEqual({ token: "s3cret" });
    expect(await screen.findByTestId("runner-check-result")).toHaveTextContent(
      /Saved\. The runner did not pass its check: Connection refused/
    );
    expect(screen.queryByDisplayValue("s3cret")).toBeNull();
  });

  it("shows a passing check on save", async () => {
    listRoute([]);
    routes[`POST ${API}`] = () => json(runner({ has_token: false }), 201);
    routes[`POST ${API}/r1/check`] = () => json(runner());
    renderTab();
    await userEvent.click(await screen.findByRole("button", { name: "Add runner" }));
    await userEvent.type(screen.getByLabelText("Display name"), "Berlin");
    await userEvent.type(screen.getByLabelText("Address"), "https://berlin.test:8100");
    await userEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(await screen.findByTestId("runner-check-result")).toHaveTextContent(
      /Saved\. The runner answered/
    );
    expect(calls("PUT")).toHaveLength(0);
  });

  it("puts a refusal on the field it names and a taken name on the name", async () => {
    listRoute([]);
    routes[`POST ${API}`] = () =>
      json({ detail: { code: "url_invalid", field: "base_url", message: "Use https." } }, 422);
    renderTab();
    await userEvent.click(await screen.findByRole("button", { name: "Add runner" }));
    await userEvent.type(screen.getByLabelText("Display name"), "Berlin");
    await userEvent.type(screen.getByLabelText("Address"), "http://x");
    await userEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(await screen.findByText("Use https.")).toBeInTheDocument();
    routes[`POST ${API}`] = () =>
      json({ detail: { code: "display_name_taken", message: "taken" } }, 409);
    await userEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(await screen.findByText(/already exists/)).toBeInTheDocument();
  });

  it("edits only what changed and never sends the CA unless it changed", async () => {
    listRoute([runner({ tls_ca: "PEM" })]);
    routes[`PATCH ${API}/r1`] = () => json(runner({ display_name: "Berlin 2", tls_ca: "PEM" }));
    routes[`POST ${API}/r1/check`] = () => json(runner());
    renderTab();
    await pickAction("Berlin", "Edit");
    const name = screen.getByLabelText("Display name");
    await userEvent.clear(name);
    await userEvent.type(name, "Berlin 2");
    await userEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(calls("PATCH")).toHaveLength(1));
    expect(calls("PATCH")[0].body).toEqual({ display_name: "Berlin 2" });
  });

  it("clears the CA with null when it is emptied", async () => {
    listRoute([runner({ tls_ca: "PEM" })]);
    routes[`PATCH ${API}/r1`] = () => json(runner());
    routes[`POST ${API}/r1/check`] = () => json(runner());
    renderTab();
    await pickAction("Berlin", "Edit");
    await userEvent.clear(screen.getByLabelText("TLS certificate authority"));
    await userEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(calls("PATCH")).toHaveLength(1));
    expect(calls("PATCH")[0].body).toEqual({ tls_ca: null });
  });

  it("replaces and clears the token without ever showing it", async () => {
    listRoute([runner()]);
    routes[`PUT ${API}/r1/token`] = () => json(runner());
    routes[`DELETE ${API}/r1/token`] = () => json(runner({ has_token: false }));
    routes[`POST ${API}/r1/check`] = () => json(runner());
    renderTab();
    await pickAction("Berlin", "Edit");
    const panel = screen.getByTestId("sandbox-runner-panel");
    expect(within(panel).getByText("Token set")).toBeInTheDocument();
    await userEvent.type(within(panel).getByLabelText("Replace token"), "new-token");
    await userEvent.click(within(panel).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(calls("PUT", "/r1/token")).toHaveLength(1));
    expect(calls("PUT", "/r1/token")[0].body).toEqual({ token: "new-token" });
    await userEvent.click(await within(panel).findByRole("button", { name: "Clear token" }));
    await waitFor(() => expect(calls("DELETE", "/r1/token")).toHaveLength(1));
    expect(await within(panel).findByLabelText("Access token")).toBeInTheDocument();
  });

  it("checks now and shows the new health", async () => {
    listRoute([runner(), second()]);
    routes[`POST ${API}/r2/check`] = () => json({ ...second(), check_ok: true, check_error: null });
    renderTab();
    await pickAction("Paris", "Check now");
    await waitFor(() => expect(calls("POST", "/r2/check")).toHaveLength(1));
    const paris = screen.getByText("Paris").closest("tr") as HTMLElement;
    expect(await within(paris).findByText(/^OK · checked/)).toBeInTheDocument();
  });

  it("makes another runner the default", async () => {
    let moved = false;
    routes[`GET ${API}`] = () =>
      json({
        runners: [runner({ is_default: !moved }), { ...second(), is_default: moved }],
        implicit_default: null,
      });
    routes[`POST ${API}/r2/default`] = () => {
      moved = true;
      return json({ ...second(), is_default: true });
    };
    renderTab();
    await pickAction("Paris", "Make default");
    await waitFor(() => expect(calls("POST", "/r2/default")).toHaveLength(1));
    const paris = screen.getByText("Paris").closest("tr") as HTMLElement;
    expect(await within(paris).findByText("Default")).toBeInTheDocument();
    const berlin = screen.getByText("Berlin").closest("tr") as HTMLElement;
    expect(within(berlin).queryByText("Default")).toBeNull();
  });

  it("disables and enables a runner", async () => {
    listRoute([runner(), second()]);
    routes[`PATCH ${API}/r2`] = () => json({ ...second(), enabled: false });
    renderTab();
    await pickAction("Paris", "Disable");
    await waitFor(() => expect(calls("PATCH", "/r2")[0]?.body).toEqual({ enabled: false }));
    expect(
      await within(screen.getByText("Paris").closest("tr") as HTMLElement).findByText("Disabled")
    ).toBeInTheDocument();
  });

  it("refuses to disable or delete the default while another runner exists", async () => {
    listRoute([runner(), second()]);
    renderTab();
    await userEvent.click(await screen.findByRole("button", { name: "Actions for Berlin" }));
    for (const label of ["Disable", "Delete"]) {
      const item = screen.getByRole("menuitem", { name: label });
      expect(item).toHaveAttribute("aria-disabled", "true");
      expect(item).toHaveAttribute("title", "Make another runner the default first.");
    }
  });

  it("deletes after a confirm in place", async () => {
    listRoute([runner(), second()]);
    routes[`DELETE ${API}/r2`] = () => json(null, 204);
    renderTab();
    await pickAction("Paris", "Delete");
    expect(calls("DELETE")).toHaveLength(0);
    expect(screen.getByTestId("sandbox-runner-delete")).toHaveTextContent("Delete Paris?");
    await userEvent.click(screen.getByRole("button", { name: "Delete" }));
    await waitFor(() => expect(calls("DELETE")).toHaveLength(1));
    expect(calls("DELETE")[0].url).not.toContain("force");
    await waitFor(() => expect(screen.queryByText("Paris")).toBeNull());
  });

  it("names the records that keep a runner in use and offers no force", async () => {
    listRoute([runner(), second()]);
    routes[`DELETE ${API}/r2`] = () =>
      json(
        {
          detail: {
            code: "runner_in_use",
            message:
              "The Paris runner is in use by 1 environment, so it cannot be deleted. Move them to another runner first.",
            records: [{ kind: "environment", id: "e1", display_name: "Python box" }],
            more: 2,
            live_sessions: 0,
            unreleased: 0,
            can_force: false,
          },
        },
        409
      );
    renderTab();
    await pickAction("Paris", "Delete");
    await userEvent.click(screen.getByRole("button", { name: "Delete" }));
    const box = await screen.findByTestId("sandbox-runner-conflict");
    expect(box).toHaveTextContent("Move them to another runner first");
    expect(within(box).getByRole("link", { name: "Python box" })).toHaveAttribute(
      "href",
      "/admin/tools/environments/e1"
    );
    expect(box).toHaveTextContent("and 2 more");
    expect(screen.queryByRole("button", { name: "Delete anyway" })).toBeNull();
  });

  it("offers a force delete only when the server says it can, and confirms it first", async () => {
    listRoute([runner(), second()]);
    let first = true;
    routes[`DELETE ${API}/r2`] = () => {
      if (first) {
        first = false;
        return json(
          {
            detail: {
              code: "runner_in_use",
              message: "The Paris runner is in use by 2 sandboxes, so it cannot be deleted.",
              records: [],
              more: 0,
              live_sessions: 2,
              unreleased: 2,
              can_force: true,
            },
          },
          409
        );
      }
      return json(null, 204);
    };
    renderTab();
    await pickAction("Paris", "Delete");
    await userEvent.click(screen.getByRole("button", { name: "Delete" }));
    await userEvent.click(await screen.findByRole("button", { name: "Delete anyway" }));
    expect(calls("DELETE")).toHaveLength(1);
    expect(screen.getByTestId("sandbox-runner-delete")).toHaveTextContent(
      "Delete \u00abParis\u00bb anyway? CollHive marks the 2 sandboxes and builds recorded on it as ended, asks the runner to remove them if it still answers, then deletes it. Only do this if the runner is gone for good or you accept ending them."
    );
    await userEvent.click(screen.getByRole("button", { name: "End them and delete" }));
    await waitFor(() => expect(calls("DELETE")).toHaveLength(2));
    expect(calls("DELETE")[0].url).not.toContain("force");
    expect(calls("DELETE")[1].url).toContain("force=true");
    await waitFor(() => expect(screen.queryByText("Paris")).toBeNull());
  });

  it("drops the dev runner card once the first runner is added", async () => {
    listRoute([], { display_name: "Development (in-process)", base_url: "http://127.0.0.1:8100" });
    routes[`POST ${API}`] = () => json(runner({ has_token: false }), 201);
    routes[`POST ${API}/r1/check`] = () => json(runner());
    renderTab();
    await screen.findByTestId("implicit-sandbox-runner");
    await userEvent.click(screen.getByRole("button", { name: "Add runner" }));
    await userEvent.type(screen.getByLabelText("Display name"), "Berlin");
    await userEvent.type(screen.getByLabelText("Address"), "https://berlin.test:8100");
    await userEvent.click(screen.getByRole("button", { name: "Save" }));
    await screen.findByTestId("runner-check-result");
    expect(screen.queryByTestId("implicit-sandbox-runner")).toBeNull();
  });

  it("reads the list again after Make default, so the counts are current", async () => {
    let reads = 0;
    routes[`GET ${API}`] = () => {
      reads += 1;
      const moved = reads > 1;
      return json({
        runners: [
          runner({ is_default: !moved }),
          {
            ...second(),
            is_default: moved,
            in_use: {
              environments: moved ? 5 : 0,
              services: 0,
              live_sessions: 0,
              live_containers: 0,
            },
          },
        ],
        implicit_default: null,
      });
    };
    routes[`POST ${API}/r2/default`] = () => json({ ...second(), is_default: true });
    renderTab();
    await pickAction("Paris", "Make default");
    expect(await screen.findByRole("link", { name: "5 environments" })).toBeInTheDocument();
    expect(reads).toBe(2);
  });

  it("reads the list again after the last runner is deleted", async () => {
    let reads = 0;
    routes[`GET ${API}`] = () => {
      reads += 1;
      return json(
        reads === 1
          ? { runners: [runner()], implicit_default: null }
          : {
              runners: [],
              implicit_default: { display_name: "Development (in-process)", base_url: "http://x" },
            }
      );
    };
    routes[`DELETE ${API}/r1`] = () => json(null, 204);
    renderTab();
    await pickAction("Berlin", "Delete");
    await userEvent.click(screen.getByRole("button", { name: "Delete" }));
    expect(await screen.findByTestId("implicit-sandbox-runner")).toBeInTheDocument();
  });

  it("cannot make a disabled runner the default", async () => {
    listRoute([runner(), { ...second(), enabled: false }]);
    renderTab();
    await userEvent.click(await screen.findByRole("button", { name: "Actions for Paris" }));
    const item = screen.getByRole("menuitem", { name: "Make default" });
    expect(item).toHaveAttribute("aria-disabled", "true");
    expect(item).toHaveAttribute("title", "Enable it first.");
  });

  it("shows Checking only for Check now, not for other actions", async () => {
    listRoute([runner(), second()]);
    let release: () => void = () => {};
    routes[`PATCH ${API}/r2`] = () =>
      new Promise<Response>((resolve) => {
        release = () => resolve(json({ ...second(), enabled: false }));
      });
    renderTab();
    await pickAction("Paris", "Disable");
    await waitFor(() => expect(calls("PATCH")).toHaveLength(1));
    expect(screen.queryByText("Checking…")).toBeNull();
    release();
  });

  it("asks the browser not to autofill the token", async () => {
    listRoute([]);
    renderTab();
    await userEvent.click(await screen.findByRole("button", { name: "Add runner" }));
    expect(screen.getByLabelText("Access token")).toHaveAttribute("autocomplete", "new-password");
  });

  it("explains an empty list", async () => {
    listRoute([]);
    renderTab();
    expect(await screen.findByText(/A sandbox runner is a machine that runs/)).toBeInTheDocument();
  });

  describe("sandbox size", () => {
    const big = (over: Record<string, unknown> = {}) =>
      runner({
        default_cpus: 2,
        default_memory_mib: 4096,
        default_work_mib: 1536,
        max_cpus: 4,
        max_memory_mib: 8192,
        max_work_mib: 2048,
        ...over,
      });

    it("shows each runner's size in the list", async () => {
      listRoute([big(), second()]);
      renderTab();
      const berlin = (await screen.findByText("Berlin")).closest("tr") as HTMLElement;
      expect(within(berlin).getByText("2 CPUs · 4 GiB")).toBeInTheDocument();
      expect(within(berlin).getByText("max 4 · 8 GiB")).toBeInTheDocument();
      const paris = screen.getByText("Paris").closest("tr") as HTMLElement;
      expect(within(paris).getByText("1 CPU · 2 GiB")).toBeInTheDocument();
      expect(within(paris).getByText("max 1 · 2 GiB")).toBeInTheDocument();
    });

    it("shows the size table in GiB and sends only the sizes that changed, in MiB", async () => {
      listRoute([big()]);
      routes[`PATCH ${API}/r1`] = () => json(big({ max_cpus: 8, max_work_mib: 4096 }));
      routes[`POST ${API}/r1/check`] = () => json(big());
      renderTab();
      await pickAction("Berlin", "Edit");
      const group = screen.getByTestId("sandbox-runner-size");
      expect(within(group).getByRole("columnheader", { name: "Default" })).toBeInTheDocument();
      expect(within(group).getByRole("columnheader", { name: "Maximum" })).toBeInTheDocument();
      expect(within(group).getByRole("rowheader", { name: /^CPUs/ })).toBeInTheDocument();
      expect(within(group).getByRole("rowheader", { name: /^Memory/ })).toBeInTheDocument();
      expect(within(group).getByRole("rowheader", { name: /^Work space/ })).toBeInTheDocument();
      expect(within(group).getByLabelText("Default memory")).toHaveValue(4);
      expect(within(group).getByLabelText("Default work space")).toHaveValue(1.5);
      expect(within(group).getByLabelText("Maximum memory")).toHaveValue(8);
      expect(within(group).getByLabelText("Default memory")).toHaveAttribute("step", "0.5");
      expect(group).toHaveTextContent("memory-backed");

      const maxCpus = within(group).getByLabelText("Maximum CPUs");
      await userEvent.clear(maxCpus);
      await userEvent.type(maxCpus, "8");
      const maxWork = within(group).getByLabelText("Maximum work space");
      await userEvent.clear(maxWork);
      await userEvent.type(maxWork, "4");
      await userEvent.click(screen.getByRole("button", { name: "Save" }));
      await waitFor(() => expect(calls("PATCH")).toHaveLength(1));
      expect(calls("PATCH")[0].body).toEqual({ max_cpus: 8, max_work_mib: 4096 });
    });

    it("sends no size with a rename", async () => {
      listRoute([big()]);
      routes[`PATCH ${API}/r1`] = () => json(big({ display_name: "Berlin 2" }));
      routes[`POST ${API}/r1/check`] = () => json(big());
      renderTab();
      await pickAction("Berlin", "Edit");
      const name = screen.getByLabelText("Display name");
      await userEvent.clear(name);
      await userEvent.type(name, "Berlin 2");
      await userEvent.click(screen.getByRole("button", { name: "Save" }));
      await waitFor(() => expect(calls("PATCH")).toHaveLength(1));
      expect(calls("PATCH")[0].body).toEqual({ display_name: "Berlin 2" });
    });

    it("sends a new runner's sizes only when they were changed", async () => {
      listRoute([]);
      routes[`POST ${API}`] = () => json(big(), 201);
      routes[`POST ${API}/r1/check`] = () => json(big());
      renderTab();
      await userEvent.click(await screen.findByRole("button", { name: "Add runner" }));
      await userEvent.type(screen.getByLabelText("Display name"), "Berlin");
      await userEvent.type(screen.getByLabelText("Address"), "https://berlin.test:8100");
      const maxMemory = screen.getByLabelText("Maximum memory");
      await userEvent.clear(maxMemory);
      await userEvent.type(maxMemory, "8.5");
      await userEvent.click(screen.getByRole("button", { name: "Save" }));
      await waitFor(() => expect(calls("POST", "/r1/check")).toHaveLength(1));
      expect(calls("POST")[0].body).toEqual({
        display_name: "Berlin",
        base_url: "https://berlin.test:8100",
        max_memory_mib: 8704,
      });
    });

    it("refuses an empty memory before sending", async () => {
      listRoute([big()]);
      renderTab();
      await pickAction("Berlin", "Edit");
      const memory = screen.getByLabelText("Default memory");
      await userEvent.clear(memory);
      await userEvent.click(screen.getByRole("button", { name: "Save" }));
      expect(await screen.findByText("Memory: enter a number of GiB.")).toBeInTheDocument();
      expect(calls("PATCH")).toHaveLength(0);
    });

    it("renames a runner whose stored memory maximum is not a multiple of 512 MiB", async () => {
      const odd = () => big({ max_memory_mib: 3000 });
      listRoute([odd()]);
      routes[`PATCH ${API}/r1`] = () => json(odd());
      routes[`POST ${API}/r1/check`] = () => json(odd());
      renderTab();
      await pickAction("Berlin", "Edit");
      expect(screen.getByLabelText("Maximum memory")).toHaveValue(2.9296875);
      const name = screen.getByLabelText("Display name");
      await userEvent.clear(name);
      await userEvent.type(name, "Berlin 2");
      await userEvent.click(screen.getByRole("button", { name: "Save" }));
      await waitFor(() => expect(calls("PATCH")).toHaveLength(1));
      expect(calls("PATCH")[0].body).toEqual({ display_name: "Berlin 2" });
    });

    it("accepts a typed memory in whole MiB, not only in steps of 0.5", async () => {
      listRoute([big()]);
      routes[`PATCH ${API}/r1`] = () => json(big());
      routes[`POST ${API}/r1/check`] = () => json(big());
      renderTab();
      await pickAction("Berlin", "Edit");
      const memory = screen.getByLabelText("Maximum memory");
      await userEvent.clear(memory);
      await userEvent.type(memory, "2.93");
      await userEvent.click(screen.getByRole("button", { name: "Save" }));
      await waitFor(() => expect(calls("PATCH")).toHaveLength(1));
      expect(calls("PATCH")[0].body).toEqual({ max_memory_mib: 3000 });
    });

    it("shows the value the server stored after a create", async () => {
      listRoute([]);
      routes[`POST ${API}`] = () => json(big({ max_memory_mib: 6144 }), 201);
      routes[`POST ${API}/r1/check`] = () => json(big({ max_memory_mib: 6144 }));
      renderTab();
      await userEvent.click(await screen.findByRole("button", { name: "Add runner" }));
      expect(screen.getByLabelText("Maximum memory")).toHaveValue(2);
      await userEvent.type(screen.getByLabelText("Display name"), "Berlin");
      await userEvent.type(screen.getByLabelText("Address"), "https://berlin.test:8100");
      await userEvent.click(screen.getByRole("button", { name: "Save" }));
      await waitFor(() => expect(screen.getByLabelText("Maximum memory")).toHaveValue(6));
    });

    it("shows the host once checked and warns when a maximum is more than it has", async () => {
      listRoute([big({ host_cpus: 16, host_memory_mib: 65536 })]);
      renderTab();
      await pickAction("Berlin", "Edit");
      expect(screen.getByTestId("sandbox-runner-host")).toHaveTextContent("Host: 16 CPUs · 64 GiB");
      expect(screen.queryByTestId("sandbox-runner-host-warning")).toBeNull();
      const maxCpus = screen.getByLabelText("Maximum CPUs");
      await userEvent.clear(maxCpus);
      await userEvent.type(maxCpus, "32");
      expect(screen.getByTestId("sandbox-runner-host-warning")).toHaveTextContent(
        "Docker refuses a sandbox with more CPUs than the host has."
      );
    });

    it("shows no host line before the runner reports one", async () => {
      listRoute([big()]);
      renderTab();
      await pickAction("Berlin", "Edit");
      expect(screen.queryByTestId("sandbox-runner-host")).toBeNull();
    });

    it("lists the records a lowering would leave too small, as links, and saves nothing", async () => {
      listRoute([big()]);
      routes[`PATCH ${API}/r1`] = () =>
        json(
          {
            detail: {
              code: "runner_too_small_for_records",
              message: "«Berlin» cannot be made that small: records on it need more.",
              records: [
                { kind: "environment", id: "e1", display_name: "Render env" },
                { kind: "service", id: "s1", display_name: "Search" },
              ],
              more: 3,
            },
          },
          409
        );
      renderTab();
      await pickAction("Berlin", "Edit");
      const maxCpus = screen.getByLabelText("Maximum CPUs");
      await userEvent.clear(maxCpus);
      await userEvent.type(maxCpus, "2");
      await userEvent.click(screen.getByRole("button", { name: "Save" }));
      const notice = await screen.findByTestId("sandbox-runner-conflict");
      expect(notice).toHaveTextContent("cannot be made that small");
      expect(within(notice).getByRole("link", { name: "Render env" })).toHaveAttribute(
        "href",
        "/admin/tools/environments/e1"
      );
      expect(within(notice).getByRole("link", { name: "Search" })).toHaveAttribute(
        "href",
        "/admin/tools/services/s1"
      );
      expect(notice).toHaveTextContent("and 3 more");
      expect(calls("POST", "/r1/check")).toHaveLength(0);
      // The refusal is not read as a taken name.
      expect(screen.queryByText(/already exists/)).toBeNull();
    });

    it("puts a refused size under the cell it names", async () => {
      listRoute([big()]);
      routes[`PATCH ${API}/r1`] = () =>
        json(
          {
            detail: {
              code: "default_above_maximum",
              field: "default_cpus",
              message: "The default CPUs (8 CPUs) cannot be above the maximum (4 CPUs).",
            },
          },
          422
        );
      renderTab();
      await pickAction("Berlin", "Edit");
      const cpus = screen.getByLabelText("Default CPUs");
      await userEvent.clear(cpus);
      await userEvent.type(cpus, "8");
      await userEvent.click(screen.getByRole("button", { name: "Save" }));
      expect(await screen.findByText(/cannot be above the maximum \(4 CPUs\)/)).toBeInTheDocument();
      expect(cpus).toHaveAttribute("aria-invalid", "true");
    });
  });
});
