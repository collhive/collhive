/**
 * Sociable tests for `/admin/tools/environments/new`.
 *
 * Cluster: EnvironmentNewPageInner → EnvironmentForm → PackagesEditor /
 * ToolsEditor / ParameterBuilder / ArgvTemplateEditor → useClient (real) →
 * fetch (seam). External seams mocked: fetch, next/navigation.
 *
 * Behaviour verified:
 *   1. A definition built through the UI — a package, a tool with a
 *      parameter from the builder, the argv as tokens with an inserted
 *      placeholder — POSTs the generated JSON schema and argv, then opens
 *      the new environment's edit page.
 *   2. Client validation runs on Create: nothing is sent, each error shows
 *      under its input (a reserved tool name is refused by name) and focus
 *      moves to the first invalid input.
 *   3. A structured 422 lands under the input its `field` names.
 *   4. A list-shaped 422 shows the one generic line.
 *   5. "Internet access" carries the not-enforced note.
 */
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AuthProvider } from "@/lib/auth";
import { EnvironmentNewPageInner } from "./EnvironmentNewPageInner";

const fetchStub = vi.hoisted(() => {
  const stub = vi.fn();
  vi.stubGlobal("fetch", stub);
  return stub;
});

const routerPush = vi.hoisted(() => vi.fn());
vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: routerPush }),
  usePathname: () => "/admin/tools/environments/new",
}));

process.env.NEXT_PUBLIC_API_URL = "http://localhost:8000";

function jsonResponse(data: unknown, status = 200): Response {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function routeFetch(onPost: (body: unknown) => Response) {
  fetchStub.mockImplementation((url: string, init?: RequestInit) => {
    const method = (init?.method ?? "GET").toUpperCase();
    if (url.endsWith("/api/admin/tools/environments") && method === "POST") {
      return Promise.resolve(onPost(JSON.parse(String(init?.body))));
    }
    return Promise.resolve(jsonResponse({}));
  });
}

// These two tests drive ~35 form interactions through the whole page. They take
// 1.5-3 s alone but still exceeded 20 s under load (a full suite beside
// other work), so the budget is generous: it only has to catch
// a hang, and a hang is caught well inside a minute.
const LONG_FORM_TEST_TIMEOUT_MS = 60_000;

function postBodies(): unknown[] {
  return fetchStub.mock.calls
    .filter(([, init]) => (init?.method ?? "GET").toUpperCase() === "POST")
    .map(([, init]) => JSON.parse(String(init?.body)));
}

/** Type by pasting: one input event per field keeps the long UI-built
 * definition below quick (user.type fires one per character). */
async function fill(user: ReturnType<typeof userEvent.setup>, el: HTMLElement, text: string) {
  await user.click(el);
  await user.paste(text);
}

function renderPage() {
  localStorage.setItem("collhive_token", "test-token");
  return render(
    <AuthProvider>
      <EnvironmentNewPageInner />
    </AuthProvider>
  );
}

beforeEach(() => {
  fetchStub.mockReset();
  routerPush.mockReset();
  localStorage.clear();
});

describe("EnvironmentNewPageInner", () => {
  it(
    "creates an environment built through the UI: package, parameter builder, argv tokens and an inserted placeholder",
    async () => {
      const user = userEvent.setup({ delay: null });
      let posted: unknown = null;
      routeFetch((body) => {
        posted = body;
        return jsonResponse({ id: "env-9" }, 201);
      });
      renderPage();

      expect(screen.getByRole("heading", { name: "New environment" })).toBeInTheDocument();
      await fill(user, screen.getByLabelText("Display name"), "Python sandbox");
      await user.click(screen.getByRole("button", { name: "Add package" }));
      await fill(user, screen.getByLabelText("Package 1"), "python3");

      await user.click(screen.getByRole("button", { name: "Add tool" }));
      await fill(user, screen.getByLabelText("Tool name"), "run_script");
      await fill(user, screen.getByLabelText("Description"), "Run a script");
      await user.click(screen.getByRole("button", { name: "Add parameter" }));
      await fill(user, screen.getByLabelText("Parameter"), "path");
      await user.selectOptions(screen.getByLabelText("Type"), "string");
      await fill(user, screen.getByLabelText("Pattern (optional)"), "^[a-z.]+$");
      await user.click(screen.getByRole("button", { name: "Add parameter" }));
      const names = screen.getAllByLabelText("Parameter");
      await fill(user, names[1], "verbose");
      await user.selectOptions(screen.getAllByLabelText("Type")[1], "boolean");
      await user.click(screen.getAllByLabelText("Required")[1]);

      // argv: the program, then "--file=" with {path} inserted at its caret,
      // then "--verbose" made an "only when verbose is true" group. A
      // true/false parameter is never offered as a value.
      await fill(user, screen.getByLabelText("Program"), "python3");
      await user.click(screen.getByRole("button", { name: "Add argument" }));
      await fill(user, screen.getByLabelText("Argument 1"), "--file=");
      await user.click(screen.getByRole("button", { name: "Insert parameter path" }));
      expect(screen.getByLabelText("Argument 1")).toHaveValue("--file={path}");
      expect(screen.queryByRole("button", { name: "Insert parameter verbose" })).toBeNull();
      await user.click(screen.getByLabelText("Allow values starting with -"));
      await user.click(screen.getByRole("button", { name: "Add argument" }));
      await fill(user, screen.getByLabelText("Argument 2"), "--verbose");
      await user.click(
        screen.getByRole("button", { name: "Include argument 2 of run_script only when…" })
      );
      await user.selectOptions(screen.getByLabelText("Only when"), "verbose");
      expect(screen.getByLabelText("Group 2 argument 1")).toHaveValue("--verbose");
      expect(
        screen.getByText("python3 --file={path} [only when verbose is true: --verbose]")
      ).toBeInTheDocument();

      await user.clear(screen.getByLabelText("Timeout (seconds)"));
      await fill(user, screen.getByLabelText("Timeout (seconds)"), "30");
      await user.click(screen.getByLabelText("Read-only"));
      await user.click(screen.getByRole("switch", { name: "Exec tool" }));

      await user.click(screen.getByRole("button", { name: "Create environment" }));

      await waitFor(() =>
        expect(routerPush).toHaveBeenCalledWith("/admin/tools/environments/env-9")
      );
      expect(posted).toEqual({
        display_name: "Python sandbox",
        enabled: true,
        base_image: "debian:trixie-slim",
        packages: ["python3"],
        python_enabled: false,
        node_enabled: false,
        pip_packages: [],
        npm_packages: [],
        allow_install_scripts: false,
        files: [],
        daemons: [],
        internet_access: false,
        network_allowlist: null,
        exec_tool_enabled: true,
        idle_timeout_seconds: 900,
        max_lifetime_seconds: 7200,
        max_instances: 3,
        helper_max_count: 20,
        helper_max_bytes: 65536,
        stream_max_fps: 10,
        stream_max_frame_bytes: 524288,
        tools: [
          {
            name: "run_script",
            description: "Run a script",
            input_schema: {
              additionalProperties: false,
              type: "object",
              properties: {
                path: {
                  type: "string",
                  pattern: "^[a-z.]+$",
                  "x-collhive-allow-leading-dash": true,
                },
                verbose: { type: "boolean" },
              },
              required: ["path"],
            },
            argv_template: ["python3", "--file={path}", { when: "verbose", tokens: ["--verbose"] }],
            timeout_seconds: 30,
            read_only: true,
            destructive: false,
            live_view: false,
          },
        ],
      });
    },
    LONG_FORM_TEST_TIMEOUT_MS
  );

  it("renaming a parameter renames its placeholder in the command", async () => {
    const user = userEvent.setup({ delay: null });
    routeFetch(() => jsonResponse({ id: "x" }, 201));
    renderPage();
    await user.click(screen.getByRole("button", { name: "Add tool" }));
    await user.click(screen.getByRole("button", { name: "Add parameter" }));
    await user.type(screen.getByLabelText("Parameter"), "src");
    await user.click(screen.getByRole("button", { name: "Insert parameter src" }));
    expect(screen.getByLabelText("Argument 1")).toHaveValue("{src}");
    await user.type(screen.getByLabelText("Parameter"), "_file");
    expect(screen.getByLabelText("Argument 1")).toHaveValue("{src_file}");
  });

  it(
    "an only-when group: insert and rename reach inside it, and it turns back into plain arguments",
    async () => {
      // No per-keystroke delay, and room for a loaded host: it timed out at
      // 5.16 s under a full suite beside other work.
      const user = userEvent.setup({ delay: null });
      routeFetch(() => jsonResponse({ id: "x" }, 201));
      renderPage();
      await user.click(screen.getByRole("button", { name: "Add tool" }));
      await user.type(screen.getByLabelText("Tool name"), "convert");
      await user.click(screen.getByRole("button", { name: "Add parameter" }));
      await user.type(screen.getByLabelText("Parameter"), "q");
      await user.click(screen.getByLabelText("Required"));
      await user.type(screen.getByLabelText("Program"), "convert");
      await user.click(screen.getByRole("button", { name: "Add argument" }));
      await fill(user, screen.getByLabelText("Argument 1"), "-quality");
      await user.click(
        screen.getByRole("button", { name: "Include argument 1 of convert only when…" })
      );
      // The program never becomes a group: it has no such button.
      expect(screen.queryByRole("button", { name: /Include argument 0/ })).toBeNull();
      await user.selectOptions(screen.getByLabelText("Only when"), "q");
      await user.click(screen.getByRole("button", { name: "Add argument to group" }));
      await user.click(screen.getByLabelText("Group 1 argument 2"));
      await user.click(screen.getByRole("button", { name: "Insert parameter q" }));
      expect(screen.getByLabelText("Group 1 argument 2")).toHaveValue("{q}");
      expect(screen.getByText("convert [only when q is given: -quality {q}]")).toBeInTheDocument();

      await user.type(screen.getByLabelText("Parameter"), "uality");
      expect(screen.getByLabelText("Group 1 argument 2")).toHaveValue("{quality}");
      expect(screen.getByLabelText("Only when")).toHaveValue("quality");

      // A required non-boolean parameter would always include the group.
      await user.click(screen.getByLabelText("Required"));
      expect(screen.getByLabelText("Only when")).toHaveValue("quality");
      await user.type(screen.getByLabelText("Display name"), "Img");
      await user.click(screen.getByRole("button", { name: "Create environment" }));
      expect(postBodies()).toEqual([]);
      expect(screen.getByLabelText("Only when")).toHaveAccessibleDescription(/is required/);

      await user.click(
        screen.getByRole("button", { name: "Make plain arguments of argument group 1 of convert" })
      );
      expect(screen.queryByLabelText("Only when")).toBeNull();
      expect(screen.getByLabelText("Argument 1")).toHaveValue("-quality");
      expect(screen.getByLabelText("Argument 2")).toHaveValue("{quality}");
      await user.click(screen.getByRole("button", { name: "Create environment" }));
      await waitFor(() => expect(postBodies()).toHaveLength(1));
      expect(
        (postBodies()[0] as { tools: { argv_template: unknown }[] }).tools[0].argv_template
      ).toEqual(["convert", "-quality", "{quality}"]);
    },
    LONG_FORM_TEST_TIMEOUT_MS
  );

  it("a group moved to the program's place is refused on Create, with focus on its condition select", async () => {
    const user = userEvent.setup({ delay: null });
    routeFetch(() => jsonResponse({ id: "x" }, 201));
    renderPage();
    await user.type(screen.getByLabelText("Display name"), "Img");
    await user.click(screen.getByRole("button", { name: "Add tool" }));
    await user.type(screen.getByLabelText("Tool name"), "conv");
    await user.click(screen.getByRole("button", { name: "Add parameter" }));
    await user.type(screen.getByLabelText("Parameter"), "x");
    await user.click(screen.getByLabelText("Required"));
    await user.type(screen.getByLabelText("Program"), "ls");
    await user.click(screen.getByRole("button", { name: "Add argument" }));
    await fill(user, screen.getByLabelText("Argument 1"), "{x}");
    await user.click(screen.getByRole("button", { name: "Include argument 1 of conv only when…" }));
    await user.selectOptions(screen.getByLabelText("Only when"), "x");
    await user.click(screen.getByRole("button", { name: "Move argument group 1 of conv up" }));
    await user.click(screen.getByRole("button", { name: "Create environment" }));

    expect(postBodies()).toEqual([]);
    // Only the real fault: never a false "{x} is not used" beside it.
    expect(screen.queryByText(/is not used/)).toBeNull();
    const when = screen.getByLabelText("Only when");
    expect(when).toHaveAttribute("aria-invalid", "true");
    expect(when).toHaveAccessibleDescription(/never a \{parameter\} or an "only when" group/);
    await waitFor(() => expect(when).toHaveFocus());
  });

  it("a string default or allowed value starting with '-' needs 'Allow values starting with -'", async () => {
    const user = userEvent.setup({ delay: null });
    routeFetch(() => jsonResponse({ id: "x" }, 201));
    renderPage();
    await user.type(screen.getByLabelText("Display name"), "Img");
    await user.click(screen.getByRole("button", { name: "Add tool" }));
    await user.type(screen.getByLabelText("Tool name"), "conv");
    await user.click(screen.getByRole("button", { name: "Add parameter" }));
    await user.type(screen.getByLabelText("Parameter"), "mode");
    await fill(user, screen.getByLabelText("Allowed values (optional)"), "fast\n-slow");
    await user.type(screen.getByLabelText("Program"), "ls");
    await user.click(screen.getByRole("button", { name: "Insert parameter mode" }));
    await user.click(screen.getByRole("button", { name: "Create environment" }));

    expect(postBodies()).toEqual([]);
    const name = screen.getByLabelText("Parameter");
    expect(name).toHaveAccessibleDescription(
      /Values starting with '-' need 'Allow values starting with -'/
    );
    await waitFor(() => expect(name).toHaveFocus());

    await user.click(screen.getByLabelText("Allow values starting with -"));
    await user.click(screen.getByRole("button", { name: "Create environment" }));
    await waitFor(() => expect(postBodies()).toHaveLength(1));
    const sent = postBodies()[0] as { tools: { input_schema: { properties: unknown } }[] };
    expect(sent.tools[0].input_schema.properties).toEqual({
      mode: { type: "string", enum: ["fast", "-slow"], "x-collhive-allow-leading-dash": true },
    });
  });

  it("rename follows the last valid name even after the name was cleared", async () => {
    const user = userEvent.setup({ delay: null });
    routeFetch(() => jsonResponse({ id: "x" }, 201));
    renderPage();
    await user.click(screen.getByRole("button", { name: "Add tool" }));
    await user.click(screen.getByRole("button", { name: "Add parameter" }));
    await user.type(screen.getByLabelText("Parameter"), "src");
    await user.click(screen.getByRole("button", { name: "Insert parameter src" }));
    await user.clear(screen.getByLabelText("Parameter"));
    await user.type(screen.getByLabelText("Parameter"), "dst");
    expect(screen.getByLabelText("Argument 1")).toHaveValue("{dst}");
  });

  it("names the nested lists by tool, and parameters cannot be reordered (their order would not survive a save)", async () => {
    const user = userEvent.setup({ delay: null });
    routeFetch(() => jsonResponse({ id: "x" }, 201));
    renderPage();
    await user.click(screen.getByRole("button", { name: "Add tool" }));
    await user.type(screen.getByLabelText("Tool name"), "render");
    await user.click(screen.getByRole("button", { name: "Add parameter" }));
    await user.type(screen.getByLabelText("Parameter"), "scene");
    await user.click(screen.getByRole("button", { name: "Add parameter" }));

    expect(screen.getByRole("list", { name: "Parameters of render" })).toBeInTheDocument();
    expect(screen.getByRole("list", { name: "Command arguments of render" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Remove scene of render" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /^Move scene of render/ })).toBeNull();
    expect(screen.queryByRole("button", { name: /^Move parameter 2 of render/ })).toBeNull();
    // The command's own arguments still reorder.
    expect(
      screen.getByRole("button", { name: "Move the program of render down" })
    ).toBeInTheDocument();
  });

  it("an argv-level error is announced and reached through the program input", async () => {
    const user = userEvent.setup({ delay: null });
    routeFetch(() => jsonResponse({ id: "x" }, 201));
    renderPage();
    await user.type(screen.getByLabelText("Display name"), "Py");
    await user.click(screen.getByRole("button", { name: "Add tool" }));
    await user.type(screen.getByLabelText("Tool name"), "run");
    await user.click(screen.getByRole("button", { name: "Add parameter" }));
    await user.type(screen.getByLabelText("Parameter"), "unused");
    await user.type(screen.getByLabelText("Program"), "true");
    await user.click(screen.getByRole("button", { name: "Create environment" }));

    expect(postBodies()).toEqual([]);
    const alert = screen.getByRole("alert");
    expect(alert).toHaveTextContent(/\{unused\} is not used/);
    const program = screen.getByLabelText("Program");
    expect(program).toHaveAttribute("aria-invalid", "true");
    expect(program).toHaveAccessibleDescription(/\{unused\} is not used/);
    await waitFor(() => expect(program).toHaveFocus());
  });

  it("validates on Create: nothing is sent, errors show under their inputs and focus moves to the first", async () => {
    const user = userEvent.setup({ delay: null });
    routeFetch(() => jsonResponse({ id: "x" }, 201));
    renderPage();
    await user.click(screen.getByRole("button", { name: "Add package" }));
    await user.type(screen.getByLabelText("Package 1"), "Bad_Pkg");
    await user.click(screen.getByRole("button", { name: "Add tool" }));
    await user.type(screen.getByLabelText("Tool name"), "read_file");
    await user.type(screen.getByLabelText("Program"), "-rm");
    await user.clear(screen.getByLabelText("Idle timeout (seconds)"));
    await user.type(screen.getByLabelText("Idle timeout (seconds)"), "9000");

    await user.click(screen.getByRole("button", { name: "Create environment" }));

    expect(postBodies()).toEqual([]);
    const displayName = screen.getByLabelText("Display name");
    expect(displayName).toHaveAttribute("aria-invalid", "true");
    await waitFor(() => expect(displayName).toHaveFocus());
    expect(screen.getByLabelText("Package 1")).toHaveAccessibleDescription(
      /Not a Debian package name/
    );
    expect(screen.getByLabelText("Tool name")).toHaveAccessibleDescription(
      /'read_file' is a built-in tool of every environment/
    );
    expect(screen.getByLabelText("Program")).toHaveAccessibleDescription(/does not start with '-'/);
    expect(screen.getByLabelText("Idle timeout (seconds)")).toHaveAccessibleDescription(
      /cannot exceed the maximum lifetime/
    );

    // Errors follow the admin's typing once a save was attempted.
    await user.type(displayName, "Py");
    expect(displayName).not.toHaveAttribute("aria-invalid");
  });

  it("places a structured 422 under the input its field path names", async () => {
    const user = userEvent.setup({ delay: null });
    routeFetch(() =>
      jsonResponse(
        {
          detail: {
            code: "package_name_invalid",
            field: "packages[1]",
            message: "'zz' is not known to this server.",
          },
        },
        422
      )
    );
    renderPage();
    await user.type(screen.getByLabelText("Display name"), "Py");
    await user.click(screen.getByRole("button", { name: "Add package" }));
    await user.type(screen.getByLabelText("Package 1"), "curl");
    await user.click(screen.getByRole("button", { name: "Add package" }));
    await user.type(screen.getByLabelText("Package 2"), "zz");
    await user.click(screen.getByRole("button", { name: "Create environment" }));

    const second = screen.getByLabelText("Package 2");
    await waitFor(() =>
      expect(second).toHaveAccessibleDescription("'zz' is not known to this server.")
    );
    expect(second).toHaveFocus();
    expect(screen.getByLabelText("Package 1")).not.toHaveAttribute("aria-invalid");
    expect(screen.queryByTestId("environment-form-error")).toBeNull();
    expect(routerPush).not.toHaveBeenCalled();
  });

  it("shows one generic line for a list-shaped 422 (told apart by shape)", async () => {
    const user = userEvent.setup({ delay: null });
    routeFetch(() =>
      jsonResponse(
        { detail: [{ loc: ["body", "max_instances"], msg: "Input should be a valid integer" }] },
        422
      )
    );
    renderPage();
    await user.type(screen.getByLabelText("Display name"), "Py");
    await user.click(screen.getByRole("button", { name: "Create environment" }));

    expect(await screen.findByTestId("environment-form-error")).toHaveTextContent(
      "The server could not accept this definition. Check the fields and try again."
    );
  });

  it("shows an unrecognised object 422 as the same generic line", async () => {
    const user = userEvent.setup({ delay: null });
    routeFetch(() =>
      jsonResponse({ detail: { code: "something_new", field: "x", message: "?" } }, 422)
    );
    renderPage();
    await user.type(screen.getByLabelText("Display name"), "Py");
    await user.click(screen.getByRole("button", { name: "Create environment" }));
    expect(await screen.findByTestId("environment-form-error")).toHaveTextContent(
      /could not accept this definition/
    );
  });

  it("explains what Internet access allows", () => {
    routeFetch(() => jsonResponse({}, 201));
    renderPage();
    expect(screen.getByRole("radiogroup", { name: "Internet access" })).toBeInTheDocument();
    expect(screen.getByTestId("environment-internet-note")).toHaveTextContent(
      "Through CollHive's egress proxy: public addresses on ports 80 and 443 only."
    );
    // No status slot on a not-yet-created environment.
    expect(screen.queryByTestId("environment-status-slot")).toBeNull();
    expect(
      within(document.body).getByText("No tools yet. The model can still use the built-in tools.")
    ).toBeInTheDocument();
  });
});
