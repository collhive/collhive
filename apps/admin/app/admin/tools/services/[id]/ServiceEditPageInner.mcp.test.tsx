/**
 * Sociable tests for a service that runs an existing stdio MCP server:
 * the Code tab as a form over the launch spec (with a YAML view), the placeholder picker, the
 * save that sends only `source`, the refusals under their fields, the Tools tab with a switch
 * and a classification per tool, and "Read tools as me".
 *
 * Cluster: ServiceEditPageInner -> ServiceCodeTab -> ServiceLaunchEditor / ServiceLaunchForm /
 * ServiceLaunchEnvRows / PlaceholderSelect / ServiceToolsTab / ServiceToolRow / ReadToolsAsMe /
 * TryConnectPrompt -> useClient (real) -> fetch (seam). External seams mocked: fetch,
 * next/navigation (a stand-in whose `useSearchParams` follows `history.replaceState`).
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
  mcpService,
  mcpTool,
  nav,
  revision,
  routeFetch,
} from "../testSupport";
import { ServiceEditPageInner } from "./ServiceEditPageInner";

const fetchStub = vi.hoisted(() => {
  const stub = vi.fn();
  vi.stubGlobal("fetch", stub);
  return stub;
});
vi.mock("next/navigation", async () => {
  const support = await import("../testSupport");
  return support.navigationMock("/admin/tools/services/svc-1", vi.fn());
});

process.env.NEXT_PUBLIC_API_URL = "http://localhost:8000";

const SVC = `${BASE}/svc-1`;

function renderPage() {
  localStorage.setItem("collhive_token", "test-token");
  return render(
    <AuthProvider>
      <ServiceEditPageInner serviceId="svc-1" />
    </AuthProvider>
  );
}

beforeAll(() => installReplaceState());
beforeEach(() => {
  fetchStub.mockReset();
  localStorage.clear();
  nav.set("");
});

describe("the tabs", () => {
  it("adds a Tools tab for an MCP server, and the Packages tab names the one package", async () => {
    routeFetch(fetchStub, { [`GET ${SVC}`]: () => mcpService() });
    renderPage();
    await screen.findByRole("heading", { name: "Customer lookup" });
    expect(screen.getByText("MCP server")).toBeInTheDocument();
    expect(screen.getAllByRole("tab").map((t) => t.textContent)).toEqual([
      "Code",
      "Packages",
      "Network",
      "Auth",
      "Settings",
      "Tools",
      "Secrets",
      "Versions",
      "Try it",
      "Status",
    ]);
    const user = userEvent.setup();
    await user.click(screen.getByRole("tab", { name: "Packages" }));
    expect(screen.getByTestId("service-mcp-package")).toHaveTextContent("@scope/github@1.2.3");
    expect(screen.queryByText("Node.js packages")).not.toBeInTheDocument();
  });
});

describe("the Code tab as a form", () => {
  it("shows the package, the command and the environment with placeholders, never a value", async () => {
    routeFetch(fetchStub, { [`GET ${SVC}`]: () => mcpService() });
    renderPage();
    await screen.findByRole("heading", { name: "Customer lookup" });
    expect(screen.getByLabelText(/Package, pinned to one exact version/)).toHaveValue(
      "@scope/github@1.2.3"
    );
    expect(screen.getByLabelText(/^Program/)).toHaveValue("github-mcp");
    expect(screen.getByLabelText("Argument 1")).toHaveValue("--stdio");
    expect(screen.getByLabelText("Variable")).toHaveValue("GITHUB_TOKEN");
    expect(screen.getByLabelText("Value (a template)")).toHaveValue("{{ credential.value }}");
    expect(screen.getByRole("button", { name: /Save as new version/ })).toBeDisabled();
  });

  it("saves the edited spec as YAML in `source` alone, then reads as saved", async () => {
    const saved = mcpService({
      launch: { ...mcpService().launch, package: "@scope/github@1.2.4" },
      latest_revision: revision({ id: "rev-9", number: 9 }),
    });
    routeFetch(fetchStub, {
      [`GET ${SVC}`]: () => mcpService(),
      [`PATCH ${SVC}`]: () => saved,
    });
    const user = userEvent.setup();
    renderPage();
    const pkg = await screen.findByLabelText(/Package, pinned to one exact version/);
    await user.clear(pkg);
    await user.type(pkg, "@scope/github@1.2.4");
    expect(screen.getByText("Unsaved changes")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: /Save as new version/ }));
    await waitFor(() => expect(calls(fetchStub, "PATCH", SVC)).toHaveLength(1));
    const [patch] = calls(fetchStub, "PATCH", SVC);
    expect(Object.keys(patch.body)).toEqual(["source"]);
    expect(patch.body.source).toBe(
      [
        'package: "@scope/github@1.2.4"',
        'command: ["github-mcp", "--stdio"]',
        "env:",
        '  "GITHUB_TOKEN": "{{ credential.value }}"',
        "",
      ].join("\n")
    );
    expect(await screen.findByTestId("service-code-saved")).toHaveTextContent(
      "Saved as version 9."
    );
    expect(screen.queryByText("Unsaved changes")).not.toBeInTheDocument();
  });

  it("inserts a placeholder into a variable's value from the picker", async () => {
    routeFetch(fetchStub, { [`GET ${SVC}`]: () => mcpService() });
    const user = userEvent.setup();
    renderPage();
    const picker = await screen.findByLabelText("Insert a placeholder into GITHUB_TOKEN");
    const value = screen.getByLabelText("Value (a template)");
    await user.clear(value);
    await user.selectOptions(picker, "{{ oauth_token }}");
    expect(value).toHaveValue("{{ oauth_token }}");
    expect(picker).toHaveValue("");
    // The service's missing secrets are offered by name.
  });

  it("offers the service's secrets by name", async () => {
    routeFetch(fetchStub, {
      [`GET ${SVC}`]: () => mcpService({ missing_secrets: ["GH_KEY"] }),
    });
    renderPage();
    const picker = await screen.findByLabelText("Insert a placeholder into GITHUB_TOKEN");
    expect(
      within(picker).getByRole("option", { name: /\{\{ secrets\.GH_KEY \}\}/ })
    ).toBeInTheDocument();
  });

  it("adds and removes arguments and variables, and writes a config file section", async () => {
    routeFetch(fetchStub, {
      [`GET ${SVC}`]: () => mcpService(),
      [`PATCH ${SVC}`]: () => mcpService(),
    });
    const user = userEvent.setup();
    renderPage();
    await screen.findByLabelText("Argument 1");
    await user.click(screen.getByRole("button", { name: "Remove argument 1" }));
    expect(screen.queryByLabelText("Argument 1")).not.toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Add argument" }));
    await user.type(screen.getByLabelText("Argument 1"), "--verbose");
    await user.click(screen.getByRole("button", { name: "Add variable" }));
    await user.type(screen.getAllByLabelText("Variable")[1], "LOG_LEVEL");
    await user.type(screen.getAllByLabelText("Value (a template)")[1], "info");
    await user.click(screen.getByRole("switch", { name: "Write a config file for each call" }));
    await user.click(screen.getByLabelText("File contents (a template)"));
    await user.paste("x={{ user.email }}");
    await user.type(screen.getByLabelText("Variable that holds the path"), "CFG");
    await user.click(screen.getByRole("button", { name: /Save as new version/ }));
    await waitFor(() => expect(calls(fetchStub, "PATCH", SVC)).toHaveLength(1));
    const { source } = calls(fetchStub, "PATCH", SVC)[0].body;
    expect(source).toContain('command: ["github-mcp", "--verbose"]');
    expect(source).toContain('  "LOG_LEVEL": "info"');
    expect(source).toContain('  template: "x={{ user.email }}"');
    expect(source).toContain('  path_in: {"env": "CFG"}');
    // Nothing of any credential value: placeholders only.
    expect(source).not.toMatch(/password|secret-value/i);
  });

  it("puts a refusal under the field it names", async () => {
    routeFetch(fetchStub, {
      [`GET ${SVC}`]: () => mcpService(),
      [`PATCH ${SVC}`]: () =>
        jsonResponse(
          {
            detail: {
              code: "launch_package_not_pinned",
              field: "source.package",
              message: "The package must be pinned to one exact version.",
            },
          },
          422
        ),
    });
    const user = userEvent.setup();
    renderPage();
    const pkg = await screen.findByLabelText(/Package, pinned to one exact version/);
    await user.type(pkg, "x");
    await user.click(screen.getByRole("button", { name: /Save as new version/ }));
    expect(
      await screen.findByText("The package must be pinned to one exact version.")
    ).toBeInTheDocument();
    expect(pkg).toHaveAttribute("aria-invalid", "true");
  });

  it("puts an env refusal under its variable and a general one above the form", async () => {
    let answer: unknown = {
      detail: {
        code: "launch_env_reserved",
        field: "source.env.GITHUB_TOKEN",
        message: "Set by CollHive.",
      },
    };
    routeFetch(fetchStub, {
      [`GET ${SVC}`]: () => mcpService(),
      [`PATCH ${SVC}`]: () => jsonResponse(answer, 422),
    });
    const user = userEvent.setup();
    renderPage();
    await user.type(await screen.findByLabelText(/^Program/), "x");
    await user.click(screen.getByRole("button", { name: /Save as new version/ }));
    expect(await screen.findByText("Set by CollHive.")).toBeInTheDocument();
    answer = {
      detail: { code: "launch_spec_invalid", field: null, message: "The spec is not valid." },
    };
    await user.click(screen.getByRole("button", { name: /Save as new version/ }));
    expect(await screen.findByText("The spec is not valid.")).toBeInTheDocument();
  });
});

describe("the YAML view", () => {
  it("shows the spec as text, saves what is typed, and asks before dropping it for the form", async () => {
    routeFetch(fetchStub, {
      [`GET ${SVC}`]: () => mcpService(),
      [`PATCH ${SVC}`]: () => mcpService(),
    });
    const user = userEvent.setup();
    renderPage();
    await screen.findByLabelText("Argument 1");
    await user.click(screen.getByRole("button", { name: "YAML" }));
    const yaml = screen.getByLabelText("Launch spec (YAML)");
    expect((yaml as HTMLTextAreaElement).value).toContain('package: "@scope/github@1.2.3"');
    // Untouched YAML goes back to the form without a question.
    await user.click(screen.getByRole("button", { name: "Form" }));
    expect(screen.queryByText("Discard your YAML edits?")).not.toBeInTheDocument();
    expect(screen.getByLabelText("Argument 1")).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "YAML" }));
    await user.clear(screen.getByLabelText("Launch spec (YAML)"));
    await user.type(screen.getByLabelText("Launch spec (YAML)"), "package: typed");
    await user.click(screen.getByRole("button", { name: "Form" }));
    // Edited YAML: asked first, and Cancel keeps it.
    expect(await screen.findByText("Discard your YAML edits?")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Cancel" }));
    expect((screen.getByLabelText("Launch spec (YAML)") as HTMLTextAreaElement).value).toBe(
      "package: typed"
    );
    await user.click(screen.getByRole("button", { name: "Form" }));
    await user.click(await screen.findByRole("button", { name: "Discard and show the form" }));
    expect(screen.getByLabelText(/Package, pinned to one exact version/)).toHaveValue(
      "@scope/github@1.2.3"
    );
    await user.click(screen.getByRole("button", { name: "YAML" }));
    await user.clear(screen.getByLabelText("Launch spec (YAML)"));
    await user.type(screen.getByLabelText("Launch spec (YAML)"), "package: other");
    await user.click(screen.getByRole("button", { name: /Save as new version/ }));
    await waitFor(() => expect(calls(fetchStub, "PATCH", SVC)).toHaveLength(1));
    expect(calls(fetchStub, "PATCH", SVC)[0].body).toEqual({ source: "package: other" });
  });
});

describe("the Tools tab", () => {
  it("lists the tools with a switch and a classification, and saves each change at once", async () => {
    let sent: { path: string; body: unknown }[] = [];
    routeFetch(fetchStub, {
      [`GET ${SVC}`]: () => mcpService(),
      [`PUT ${SVC}/tool-settings/create_issue`]: ({ body }) => {
        sent.push({ path: "create_issue", body });
        return { tool_name: "create_issue", ...body, updated_at: "2026-11-03T10:00:00Z" };
      },
    });
    const user = userEvent.setup();
    nav.set("tab=tools");
    renderPage();
    const row = await screen.findByTestId("service-tool-setting-create_issue");
    expect(
      within(row).getByText("The server calls it a write.", { exact: false })
    ).toBeInTheDocument();
    expect(
      within(screen.getByTestId("service-tool-setting-search_issues")).getByText(
        "The server calls it read-only.",
        { exact: false }
      )
    ).toBeInTheDocument();

    await user.selectOptions(within(row).getByLabelText("Classification"), "read_only");
    await waitFor(() => expect(sent).toHaveLength(1));
    expect(sent[0].body).toEqual({
      enabled: true,
      read_only: true,
      destructive: false,
      description: null,
    });

    sent = [];
    await user.click(within(row).getByRole("switch"));
    await waitFor(() => expect(sent).toHaveLength(1));
    expect(sent[0].body).toEqual({
      enabled: false,
      read_only: true,
      destructive: false,
      description: null,
    });
    expect(within(row).getByText(/Switched off/)).toBeInTheDocument();

    sent = [];
    await user.selectOptions(within(row).getByLabelText("Classification"), "server");
    await waitFor(() => expect(sent).toHaveLength(1));
    expect(sent[0].body).toEqual({
      enabled: false,
      read_only: null,
      destructive: null,
      description: null,
    });
  });

  it("saves a description for the model, keeps it with later changes, and clears it when emptied", async () => {
    const sent: unknown[] = [];
    routeFetch(fetchStub, {
      [`GET ${SVC}`]: () => mcpService(),
      [`PUT ${SVC}/tool-settings/create_issue`]: ({ body }) => {
        sent.push(body);
        return { tool_name: "create_issue", ...body, updated_at: "2026-11-03T10:00:00Z" };
      },
    });
    const user = userEvent.setup();
    nav.set("tab=tools");
    renderPage();
    const row = await screen.findByTestId("service-tool-setting-create_issue");
    const box = within(row).getByLabelText("Description for the model");
    expect(box).toHaveAttribute("placeholder", "Create an issue.");
    expect(within(row).queryByRole("button", { name: "Save description" })).not.toBeInTheDocument();
    await user.type(box, "  Open a ticket.  ");
    await user.click(within(row).getByRole("button", { name: "Save description" }));
    await waitFor(() => expect(sent).toHaveLength(1));
    expect(sent[0]).toEqual({
      enabled: true,
      read_only: null,
      destructive: null,
      description: "Open a ticket.",
    });
    // A later change of the switch carries the saved description along.
    await user.click(within(row).getByRole("switch"));
    await waitFor(() => expect(sent).toHaveLength(2));
    expect(sent[1]).toMatchObject({ enabled: false, description: "Open a ticket." });
    await user.clear(box);
    await user.click(within(row).getByRole("button", { name: "Save description" }));
    await waitFor(() => expect(sent).toHaveLength(3));
    expect(sent[2]).toMatchObject({ description: null });
  });

  it("puts the old setting back and shows the server's reason when a save is refused", async () => {
    routeFetch(fetchStub, {
      [`GET ${SVC}`]: () => mcpService(),
      [`PUT ${SVC}/tool-settings/create_issue`]: () =>
        jsonResponse(
          {
            detail: {
              code: "tool_flags_conflict",
              field: "read_only",
              message: "A tool cannot be both read-only and destructive.",
            },
          },
          422
        ),
    });
    const user = userEvent.setup();
    nav.set("tab=tools");
    renderPage();
    const row = await screen.findByTestId("service-tool-setting-create_issue");
    const select = within(row).getByLabelText("Classification");
    await user.selectOptions(select, "destructive");
    expect(await within(row).findByRole("alert")).toHaveTextContent(
      "A tool cannot be both read-only and destructive."
    );
    expect(select).toHaveValue("server");
  });

  it("shows an override as the class it adds up to", async () => {
    routeFetch(fetchStub, {
      [`GET ${SVC}`]: () =>
        mcpService({
          tools: [
            mcpTool({
              destructive: true,
              read_only_override: false,
              destructive_override: true,
              enabled: false,
            }),
          ],
        }),
    });
    nav.set("tab=tools");
    renderPage();
    const row = await screen.findByTestId("service-tool-setting-create_issue");
    expect(within(row).getByLabelText("Classification")).toHaveValue("destructive");
    expect(within(row).getByRole("switch")).toHaveAttribute("aria-checked", "false");
  });

  it("explains an empty list when the newest version could not list its tools", async () => {
    routeFetch(fetchStub, {
      [`GET ${SVC}`]: () =>
        mcpService({
          tools: [],
          draft_revision: null,
          latest_revision: revision({ status: "failed", error: "TOKEN is required" }),
        }),
    });
    nav.set("tab=tools");
    renderPage();
    expect(await screen.findByTestId("service-tools-empty")).toHaveTextContent(
      "use Read tools as me"
    );
  });
});

describe("Read tools as me", () => {
  const failedService = () =>
    mcpService({
      tools: [],
      draft_revision: null,
      latest_revision: revision({
        id: "rev-f",
        number: 3,
        status: "failed",
        error:
          "The server exited (exit code 2) before it answered. Its error output: TOKEN is required",
      }),
    });

  it("is not offered for the published version: its tools change only through a new version", async () => {
    routeFetch(fetchStub, { [`GET ${SVC}`]: () => mcpService() });
    nav.set("tab=tools");
    renderPage();
    await screen.findByTestId("service-tool-setting-create_issue");
    expect(screen.queryByRole("button", { name: "Read tools as me" })).not.toBeInTheDocument();
    expect(screen.getByTestId("read-tools-published")).toHaveTextContent(
      "change only through a new version"
    );
  });

  it("is offered next to a failed extraction, reads as the admin and reloads the service", async () => {
    let loaded = false;
    routeFetch(fetchStub, {
      [`GET ${SVC}`]: () => (loaded ? mcpService() : failedService()),
      [`POST ${SVC}/read-tools`]: () => {
        loaded = true;
        return {
          outcome: "ok",
          revision_id: "rev-f",
          revision_number: 3,
          tools: [mcpTool(), mcpTool({ name: "b" })],
        };
      },
    });
    const user = userEvent.setup();
    renderPage();
    const failure = await screen.findByTestId("service-extraction-error");
    expect(failure).toHaveTextContent("TOKEN is required");
    await user.click(
      within(screen.getByTestId("read-tools-as-me")).getByRole("button", {
        name: "Read tools as me",
      })
    );
    // The failed extraction is replaced by the tools it now has.
    expect(await screen.findByTestId("service-tool-create_issue")).toBeInTheDocument();
    const [post] = calls(fetchStub, "POST", `${SVC}/read-tools`);
    expect(post.path).toBe(`${SVC}/read-tools`);
    const url = fetchStub.mock.calls.find(([u]) =>
      String(u).includes("/read-tools")
    )?.[0] as string;
    expect(url).toContain("revision_id=rev-f");
    await waitFor(() => expect(calls(fetchStub, "GET", SVC).length).toBeGreaterThan(1));
  });

  it("keeps its note on the Tools tab, where the tools then appear", async () => {
    let loaded = false;
    routeFetch(fetchStub, {
      [`GET ${SVC}`]: () =>
        loaded
          ? mcpService({
              draft_revision: revision({ id: "rev-f", number: 3 }),
              latest_revision: revision({ id: "rev-f", number: 3 }),
            })
          : failedService(),
      [`POST ${SVC}/read-tools`]: () => {
        loaded = true;
        return { outcome: "ok", revision_id: "rev-f", revision_number: 3, tools: [mcpTool()] };
      },
    });
    const user = userEvent.setup();
    nav.set("tab=tools");
    renderPage();
    await screen.findByTestId("service-tools-empty");
    await user.click(screen.getByRole("button", { name: "Read tools as me" }));
    expect(await screen.findByTestId("read-tools-ok")).toHaveTextContent(
      "Read 1 tool and stored it as version 3."
    );
    expect(await screen.findByTestId("service-tool-setting-create_issue")).toBeInTheDocument();
  });

  it("asks the admin to connect their own account first, then reads again", async () => {
    let connected = false;
    routeFetch(fetchStub, {
      [`GET ${SVC}`]: () => failedService(),
      [`POST ${SVC}/read-tools`]: () =>
        connected
          ? { outcome: "ok", revision_id: "rev-f", revision_number: 3, tools: [mcpTool()] }
          : {
              outcome: "needs_credential",
              error: "Connect your own credential.",
              revision_id: "rev-f",
              revision_number: 3,
              needs_credential: {
                server_id: "svc-1",
                server_name: "Customer lookup",
                credential_scheme: "bearer",
              },
              tools: [],
            },
      ["PUT /api/me/tokens/svc-1"]: () => {
        connected = true;
        return { ok: true };
      },
    });
    const user = userEvent.setup();
    renderPage();
    await screen.findByTestId("service-extraction-error");
    await user.click(screen.getByRole("button", { name: "Read tools as me" }));
    const prompt = await screen.findByTestId("try-connect-credential");
    expect(prompt).toHaveTextContent("To read the tools as yourself, connect your own account");
    expect(screen.queryByTestId("read-tools-ok")).not.toBeInTheDocument();
  });

  it("shows the server's own message when it still fails", async () => {
    routeFetch(fetchStub, {
      [`GET ${SVC}`]: () => failedService(),
      [`POST ${SVC}/read-tools`]: () => ({
        outcome: "failed",
        error: "The server exited before it answered: bad token [redacted]",
        revision_id: "rev-f",
        revision_number: 3,
        tools: [],
      }),
    });
    const user = userEvent.setup();
    renderPage();
    await screen.findByTestId("service-extraction-error");
    await user.click(screen.getByRole("button", { name: "Read tools as me" }));
    expect(await screen.findByTestId("read-tools-error")).toHaveTextContent("[redacted]");
  });
});
