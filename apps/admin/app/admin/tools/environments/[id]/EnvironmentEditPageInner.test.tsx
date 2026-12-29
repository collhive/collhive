/**
 * Sociable tests for `/admin/tools/environments/[id]`.
 *
 * Cluster: EnvironmentEditPageInner → EnvironmentForm (and every editor
 * under it) → DeleteEnvironmentModal → useClient (real) → fetch (seam).
 * External seams mocked: fetch, next/navigation.
 *
 * Behaviour verified:
 *   1. Pre-fills every field; stored tools start collapsed; the header
 *      names the slug and the persona-facing manifest; the "Image and test"
 *      card shows the environment's badges.
 *   2. Save PATCHes the WHOLE definition — every tool, untouched ones too,
 *      with its schema regenerated unchanged — since the server replaces
 *      `tools` whole.
 *   3. A server refusal at `tools[1].argv_template[0]` opens that tool,
 *      shows under that token, takes focus, and the tool cannot be
 *      collapsed while the error stands.
 *   4. Delete confirms in a ConfirmModal; a 409 shows its blockers inline.
 *   5. The helper library: the two limit fields pre-fill and
 *      save, a server refusal lands under the right one, and the Helpers
 *      section lists every user's helpers, shows a helper's code and deletes
 *      one through a ConfirmModal.
 */
import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AGENT_NAVIGATE_EVENT } from "@/lib/agentEvents";
import { AuthProvider } from "@/lib/auth";
import { EnvironmentEditPageInner } from "./EnvironmentEditPageInner";

const fetchStub = vi.hoisted(() => {
  const stub = vi.fn();
  vi.stubGlobal("fetch", stub);
  return stub;
});

const routerPush = vi.hoisted(() => vi.fn());
vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: routerPush }),
  usePathname: () => "/admin/tools/environments/env-1",
}));

process.env.NEXT_PUBLIC_API_URL = "http://localhost:8000";

function jsonResponse(data: unknown, status = 200): Response {
  return new Response(status === 204 ? null : JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

const TOOL_LIST = {
  name: "list_files",
  description: "List a directory",
  input_schema: {
    type: "object",
    properties: { dir: { type: "string", description: "Directory", minLength: 1 } },
    required: ["dir"],
  },
  argv_template: ["ls", "-la", "{dir}"],
  timeout_seconds: 10,
  read_only: true,
  destructive: false,
  position: 0,
};

const TOOL_RENDER = {
  name: "render",
  description: "Render a scene",
  input_schema: {
    type: "object",
    properties: { scene: { type: "string" }, frames: { type: "integer", minimum: 1 } },
    required: ["scene"],
    additionalProperties: false,
  },
  argv_template: ["blender", "-b", "{scene}", "--frames={frames}"],
  timeout_seconds: 600,
  read_only: false,
  destructive: false,
  position: 1,
};

const ENV = {
  id: "env-1",
  display_name: "Render box",
  enabled: true,
  base_image: "debian:trixie-slim",
  packages: ["blender", "coreutils"],
  python_enabled: false,
  node_enabled: false,
  pip_packages: [],
  npm_packages: [],
  allow_install_scripts: false,
  internet_access: false,
  exec_tool_enabled: true,
  idle_timeout_seconds: 900,
  max_lifetime_seconds: 7200,
  max_instances: 2,
  helper_max_count: 20,
  helper_max_bytes: 65536,
  tools: [TOOL_LIST, TOOL_RENDER],
  manifest_tool_names: [
    "session_start",
    "session_end",
    "list_files",
    "render",
    "exec",
    "read_file",
    "write_file",
  ],
  image_hash: "h1",
  image_status: "ready",
  latest_build: null,
  definition_fingerprint: "f1",
  test_status: "untested",
  latest_test: null,
  created_at: "2026-10-13T00:00:00Z",
  updated_at: "2026-10-13T00:00:00Z",
};

function routeFetch(opts: {
  env?: typeof ENV;
  onPatch?: (body: unknown) => Response;
  onDelete?: () => Response;
  helpers?: unknown[];
}) {
  fetchStub.mockImplementation((url: string, init?: RequestInit) => {
    const method = (init?.method ?? "GET").toUpperCase();
    if (url.endsWith("/api/admin/tools/environments/env-1")) {
      if (method === "GET") return Promise.resolve(jsonResponse(opts.env ?? ENV));
      if (method === "PATCH" && opts.onPatch) {
        return Promise.resolve(opts.onPatch(JSON.parse(String(init?.body))));
      }
      if (method === "DELETE" && opts.onDelete) return Promise.resolve(opts.onDelete());
    }
    // The "Image and test" card's history: no builds or tests yet.
    if (/\/env-1\/(builds|tests)$/.test(url)) return Promise.resolve(jsonResponse([]));
    // The Helpers section: none saved unless a test says so.
    if (url.endsWith("/env-1/helpers")) {
      return Promise.resolve(jsonResponse(opts.helpers ?? []));
    }
    return Promise.resolve(jsonResponse({}));
  });
}

function renderPage() {
  localStorage.setItem("collhive_token", "test-token");
  return render(
    <AuthProvider>
      <EnvironmentEditPageInner environmentId="env-1" />
    </AuthProvider>
  );
}

beforeEach(() => {
  fetchStub.mockReset();
  routerPush.mockReset();
  localStorage.clear();
});

describe("EnvironmentEditPageInner", () => {
  it("pre-fills the definition, starts stored tools collapsed and shows the image and test card", async () => {
    routeFetch({});
    renderPage();

    expect(await screen.findByRole("heading", { name: "Edit environment" })).toBeInTheDocument();
    expect(screen.getByLabelText("Display name")).toHaveValue("Render box");
    expect(screen.getByLabelText("Base image")).toHaveValue("debian:trixie-slim");
    expect(screen.getByLabelText("Package 2")).toHaveValue("coreutils");
    expect(screen.getByLabelText("Maximum instances")).toHaveValue(2);
    expect(screen.getByRole("switch", { name: "Exec tool" })).toHaveAttribute(
      "aria-checked",
      "true"
    );
    expect(screen.getByTestId("environment-manifest-tools")).toHaveTextContent(
      "session_start, session_end, list_files, render, exec, read_file, write_file"
    );

    const names = screen.getAllByLabelText("Tool name");
    expect(names.map((n) => (n as HTMLInputElement).value)).toEqual(["list_files", "render"]);
    expect(screen.getByTestId("environment-tool-1-summary")).toHaveTextContent(
      "2 parameters · runs blender · 600s timeout"
    );
    // Collapsed: no argv inputs until the admin opens a tool.
    expect(screen.queryByLabelText("Program")).toBeNull();

    // The "Image and test" card (its own behaviour is pinned in
    // EnvironmentImageStatusSlot.test.tsx) gets the page's environment.
    const slot = screen.getByTestId("environment-status-slot");
    expect(within(slot).getByTestId("environment-image-badge")).toHaveTextContent("Image ready");
    expect(within(slot).getByTestId("environment-test-badge")).toHaveTextContent("Untested");
    expect(within(slot).getByRole("button", { name: "Build" })).toBeEnabled();
    expect(within(slot).getByRole("button", { name: "Test" })).toBeEnabled();
  });

  it("shows the assistant's change when it navigates to this very route", async () => {
    let current = ENV;
    routeFetch({ env: ENV });
    const base = fetchStub.getMockImplementation();
    fetchStub.mockImplementation((url: string, init?: RequestInit) =>
      url.endsWith("/api/admin/tools/environments/env-1") && (init?.method ?? "GET") === "GET"
        ? Promise.resolve(jsonResponse(current))
        : (base as (u: string, i?: RequestInit) => Promise<Response>)(url, init)
    );
    renderPage();
    expect(await screen.findByLabelText("Display name")).toHaveValue("Render box");

    current = {
      ...ENV,
      display_name: "Render box v2",
      tools: [...ENV.tools, { ...TOOL_LIST, name: "extra_tool", position: 2 }],
    };
    act(() => {
      window.dispatchEvent(
        new CustomEvent(AGENT_NAVIGATE_EVENT, {
          detail: { route: "/admin/tools/environments/env-1" },
        })
      );
    });

    await waitFor(() => expect(screen.getByLabelText("Display name")).toHaveValue("Render box v2"));
    expect(screen.getAllByLabelText("Tool name").map((n) => (n as HTMLInputElement).value)).toEqual(
      ["list_files", "render", "extra_tool"]
    );
  });

  describe("an assistant navigate while the form holds unsaved edits", () => {
    const STALE_NOTICE =
      "The assistant changed this environment. Your unsaved edits are kept. Saving will overwrite its change; reload to see it.";

    function serveChangingEnvironment() {
      const state = { current: ENV as typeof ENV, helperReads: 0 };
      routeFetch({ env: ENV });
      const base = fetchStub.getMockImplementation() as (
        u: string,
        i?: RequestInit
      ) => Promise<Response>;
      fetchStub.mockImplementation((url: string, init?: RequestInit) => {
        const method = (init?.method ?? "GET").toUpperCase();
        if (url.endsWith("/api/admin/tools/environments/env-1") && method === "GET") {
          return Promise.resolve(jsonResponse(state.current));
        }
        if (url.endsWith("/env-1/helpers") && method === "GET") state.helperReads += 1;
        return base(url, init);
      });
      return state;
    }

    function agentNavigate() {
      act(() => {
        window.dispatchEvent(
          new CustomEvent(AGENT_NAVIGATE_EVENT, {
            detail: { route: "/admin/tools/environments/env-1" },
          })
        );
      });
    }

    it("keeps the typed value and says so; the page header still shows the assistant's change", async () => {
      const user = userEvent.setup();
      const state = serveChangingEnvironment();
      renderPage();
      const name = await screen.findByLabelText("Display name");
      await user.clear(name);
      await user.type(name, "My unsaved name");

      state.current = {
        ...ENV,
        display_name: "Assistant name",
        manifest_tool_names: [...ENV.manifest_tool_names, "extra_tool"],
      };
      agentNavigate();

      expect(await screen.findByText(STALE_NOTICE)).toBeInTheDocument();
      await waitFor(() =>
        expect(screen.getByTestId("environment-manifest-tools")).toHaveTextContent("extra_tool")
      );
      expect(screen.getByLabelText("Display name")).toHaveValue("My unsaved name");
    });

    it("a pristine form reloads, with no notice", async () => {
      const state = serveChangingEnvironment();
      renderPage();
      expect(await screen.findByLabelText("Display name")).toHaveValue("Render box");
      state.current = { ...ENV, display_name: "Assistant name" };
      agentNavigate();
      await waitFor(() =>
        expect(screen.getByLabelText("Display name")).toHaveValue("Assistant name")
      );
      expect(screen.queryByText(STALE_NOTICE)).toBeNull();
    });

    it("refetches the helpers list even while the form is dirty", async () => {
      const user = userEvent.setup();
      const state = serveChangingEnvironment();
      renderPage();
      const name = await screen.findByLabelText("Display name");
      await waitFor(() => expect(state.helperReads).toBe(1));
      await user.type(name, "x");

      agentNavigate();

      await waitFor(() => expect(state.helperReads).toBe(2));
      expect(screen.getByLabelText("Display name")).toHaveValue("Render boxx");
    });

    it("saving clears the notice", async () => {
      const user = userEvent.setup();
      serveChangingEnvironment();
      const base = fetchStub.getMockImplementation() as (
        u: string,
        i?: RequestInit
      ) => Promise<Response>;
      fetchStub.mockImplementation((url: string, init?: RequestInit) =>
        url.endsWith("/api/admin/tools/environments/env-1") && init?.method === "PATCH"
          ? Promise.resolve(jsonResponse({ ...ENV, display_name: "Render boxx" }))
          : base(url, init)
      );
      renderPage();
      await user.type(await screen.findByLabelText("Display name"), "x");
      agentNavigate();
      await screen.findByText(STALE_NOTICE);
      await user.click(screen.getByRole("button", { name: "Save" }));
      await waitFor(() => expect(screen.queryByText(STALE_NOTICE)).toBeNull());
    });
  });

  it("saves the whole definition, untouched tools included", async () => {
    const user = userEvent.setup();
    let patched: Record<string, unknown> | null = null;
    routeFetch({
      onPatch: (body) => {
        patched = body as Record<string, unknown>;
        return jsonResponse({ ...ENV, display_name: "Render farm" });
      },
    });
    renderPage();
    const displayName = await screen.findByLabelText("Display name");
    const save = screen.getByRole("button", { name: "Save" });
    expect(save).toBeDisabled();

    await user.clear(displayName);
    await user.type(displayName, "Render farm");
    await user.click(save);

    await waitFor(() => expect(patched).not.toBeNull());
    expect(patched).toEqual({
      display_name: "Render farm",
      enabled: true,
      base_image: "debian:trixie-slim",
      packages: ["blender", "coreutils"],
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
      max_instances: 2,
      helper_max_count: 20,
      helper_max_bytes: 65536,
      stream_max_fps: 10,
      stream_max_frame_bytes: 524288,
      tools: [
        {
          name: "list_files",
          description: "List a directory",
          input_schema: TOOL_LIST.input_schema,
          argv_template: ["ls", "-la", "{dir}"],
          timeout_seconds: 10,
          read_only: true,
          destructive: false,
          live_view: false,
        },
        {
          name: "render",
          description: "Render a scene",
          input_schema: TOOL_RENDER.input_schema,
          argv_template: ["blender", "-b", "{scene}", "--frames={frames}"],
          timeout_seconds: 600,
          read_only: false,
          destructive: false,
          live_view: false,
        },
      ],
    });
    // Saved: the bar is clean again and the page stays.
    await waitFor(() => expect(screen.getByRole("button", { name: "Save" })).toBeDisabled());
    expect(routerPush).not.toHaveBeenCalled();
  });

  it("saves Python with a pip list and the scripts switch; a bad entry is stopped on its row", async () => {
    const user = userEvent.setup();
    const bodies: Record<string, unknown>[] = [];
    routeFetch({
      onPatch: (body) => {
        bodies.push(body as Record<string, unknown>);
        return jsonResponse({
          ...ENV,
          python_enabled: true,
          pip_packages: ["pandas==2.2.3"],
          allow_install_scripts: true,
        });
      },
    });
    renderPage();
    await user.click(await screen.findByRole("checkbox", { name: "Python" }));
    expect(screen.getByTestId("environment-automatic-packages")).toHaveTextContent(
      "python3 - added for Python"
    );
    await user.click(screen.getByRole("button", { name: /Add pip package/ }));
    await user.type(screen.getByLabelText("pip package 1"), "pandas==");
    await user.click(screen.getByRole("switch", { name: "Allow install scripts" }));
    await user.click(screen.getByRole("button", { name: "Save" }));

    expect(await screen.findByText(/'pandas==' is not a pip package/)).toBeInTheDocument();
    expect(bodies).toHaveLength(0);

    await user.type(screen.getByLabelText("pip package 1"), "2.2.3");
    await user.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(bodies).toHaveLength(1));
    expect(bodies[0]).toMatchObject({
      python_enabled: true,
      node_enabled: false,
      pip_packages: ["pandas==2.2.3"],
      allow_install_scripts: true,
    });
    await waitFor(() => expect(screen.getByRole("button", { name: "Save" })).toBeDisabled());
    expect(screen.getByLabelText("pip package 1")).toHaveValue("pandas==2.2.3");
  });

  it("clears a list when its box is unchecked and confirmed, and sends the box off with an empty list", async () => {
    const user = userEvent.setup();
    const bodies: Record<string, unknown>[] = [];
    routeFetch({
      env: { ...ENV, python_enabled: true, pip_packages: ["pandas"] },
      onPatch: (body) => {
        bodies.push(body as Record<string, unknown>);
        return jsonResponse({ ...ENV, python_enabled: false, pip_packages: [] });
      },
    });
    renderPage();
    const box = await screen.findByRole("checkbox", { name: "Python" });
    expect(box).toBeChecked();
    expect(screen.getByLabelText("pip package 1")).toHaveValue("pandas");
    await user.click(box);
    await user.click(screen.getByRole("button", { name: "Turn off Python" }));
    await user.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(bodies).toHaveLength(1));
    expect(bodies[0]).toMatchObject({ python_enabled: false, pip_packages: [] });
  });

  it("places a refusal at tools[1].argv_template[0] on that token, opens the tool and keeps it open", async () => {
    const user = userEvent.setup();
    routeFetch({
      onPatch: () =>
        jsonResponse(
          {
            detail: {
              code: "argv_template_invalid",
              field: "tools[1].argv_template[0]",
              message: "The server refuses 'blender' here.",
            },
          },
          422
        ),
    });
    renderPage();
    const displayName = await screen.findByLabelText("Display name");
    await user.type(displayName, "!");
    await user.click(screen.getByRole("button", { name: "Save" }));

    const programs = await screen.findAllByLabelText("Program");
    // Only the refused tool opened; its program token carries the message.
    expect(programs).toHaveLength(1);
    expect(programs[0]).toHaveValue("blender");
    expect(programs[0]).toHaveAccessibleDescription("The server refuses 'blender' here.");
    await waitFor(() => expect(programs[0]).toHaveFocus());

    const toggle = screen.getByRole("button", { name: "Hide the details of render" });
    expect(toggle).toBeDisabled();
    const other = screen.getByRole("button", { name: "Show the details of list_files" });
    expect(other).toBeEnabled();

    // Any edit clears the server's error and the tool may close again.
    await user.type(screen.getByLabelText("Program"), "3");
    expect(screen.getByRole("button", { name: "Hide the details of render" })).toBeEnabled();
  });

  it("a server argv_group_invalid at a group lands on the group's condition select, with focus", async () => {
    const user = userEvent.setup();
    const env = {
      ...ENV,
      tools: [
        {
          ...TOOL_LIST,
          name: "grouped",
          input_schema: { type: "object", properties: { v: { type: "boolean" } } },
          argv_template: ["ls", { when: "v", tokens: ["-v"] }],
        },
      ],
    };
    routeFetch({
      env,
      onPatch: () =>
        jsonResponse(
          {
            detail: {
              code: "argv_group_invalid",
              field: "tools[0].argv_template[1]",
              message: "The server refuses this group.",
            },
          },
          422
        ),
    });
    renderPage();
    await user.type(await screen.findByLabelText("Display name"), "!");
    await user.click(screen.getByRole("button", { name: "Save" }));

    expect(await screen.findByRole("alert")).toHaveTextContent("The server refuses this group.");
    const when = screen.getByLabelText("Only when");
    expect(when).toHaveAttribute("aria-invalid", "true");
    expect(when).toHaveAccessibleDescription(/The server refuses this group\./);
    await waitFor(() => expect(when).toHaveFocus());
  });

  it("a stored enum the editor cannot hold shows read-only, and saving after only toggling Enabled sends every schema unchanged", async () => {
    const user = userEvent.setup();
    const odd = {
      type: "object",
      properties: {
        flag: { type: "boolean", enum: [true] },
        mode: {
          type: "string",
          enum: [" a ", ""],
          description: "  padded  ",
          pattern: "",
          "x-collhive-allow-leading-dash": false,
        },
      },
      required: ["mode", "flag"],
    };
    const env = {
      ...ENV,
      tools: [
        {
          ...TOOL_LIST,
          name: "odd",
          input_schema: odd,
          // A boolean is a group's condition, never a placeholder.
          argv_template: ["run", { when: "flag", tokens: ["--flag"] }, "{mode}"],
        },
      ],
    };
    let patched: { tools: { input_schema: unknown; description: string }[] } | null = null;
    routeFetch({
      env,
      onPatch: (body) => {
        patched = body as typeof patched;
        return jsonResponse(env);
      },
    });
    renderPage();
    await user.click(await screen.findByRole("button", { name: "Show the details of odd" }));
    expect(screen.getByTestId("environment-tool-0-param-0-enum-locked")).toHaveTextContent(
      "[true]"
    );
    expect(screen.getByTestId("environment-tool-0-param-1-enum-locked")).toHaveTextContent(
      '[" a ",""]'
    );

    await user.click(screen.getByRole("switch", { name: "Enabled" }));
    await user.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(patched).not.toBeNull());
    const sent = (
      patched as unknown as { tools: { input_schema: unknown; argv_template: unknown }[] }
    ).tools[0];
    expect(JSON.stringify(sent.input_schema)).toBe(JSON.stringify(odd));
    expect(JSON.stringify(sent.argv_template)).toBe(JSON.stringify(env.tools[0].argv_template));
  });

  it("a tool open before a save stays open after it", async () => {
    const user = userEvent.setup();
    routeFetch({ onPatch: () => jsonResponse(ENV) });
    renderPage();
    await user.click(await screen.findByRole("button", { name: "Show the details of render" }));
    expect(screen.getByLabelText("Program")).toHaveValue("blender");
    await user.type(screen.getByLabelText("Display name"), "!");
    await user.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(screen.getByRole("button", { name: "Save" })).toBeDisabled());
    expect(screen.getByRole("button", { name: "Hide the details of render" })).toBeInTheDocument();
    expect(screen.getByLabelText("Program")).toHaveValue("blender");
    // A collapsed tool's toggle still controls a (hidden) element.
    const other = screen.getByRole("button", { name: "Show the details of list_files" });
    const controlled = document.getElementById(other.getAttribute("aria-controls") ?? "");
    expect(controlled).not.toBeNull();
    expect(controlled).toHaveAttribute("hidden");
  });

  it("deletes through a ConfirmModal and shows a 409's blockers inline", async () => {
    const user = userEvent.setup();
    routeFetch({
      onDelete: () =>
        jsonResponse(
          { detail: "1 skill(s) use this environment ('Renderer'); reassign or delete them first" },
          409
        ),
    });
    renderPage();
    await user.click(await screen.findByRole("button", { name: "Delete" }));
    const dialog = await screen.findByRole("dialog");
    expect(within(dialog).getByText("Render box")).toBeInTheDocument();
    await user.click(within(dialog).getByRole("button", { name: "Delete" }));

    expect(await within(dialog).findByTestId("delete-environment-blockers")).toHaveTextContent(
      "1 skill(s) use this environment ('Renderer'); reassign or delete them first"
    );
    expect(routerPush).not.toHaveBeenCalled();
  });

  it("returns to the list after a delete", async () => {
    const user = userEvent.setup();
    routeFetch({ onDelete: () => jsonResponse(null, 204) });
    renderPage();
    await user.click(await screen.findByRole("button", { name: "Delete" }));
    const dialog = await screen.findByRole("dialog");
    await user.click(within(dialog).getByRole("button", { name: "Delete" }));
    await waitFor(() => expect(routerPush).toHaveBeenCalledWith("/admin/tools/environments"));
  });

  it("pre-fills the helper limits, saves a changed one and places a server refusal under it", async () => {
    const user = userEvent.setup();
    const bodies: Record<string, unknown>[] = [];
    routeFetch({
      onPatch: (body) => {
        bodies.push(body as Record<string, unknown>);
        if (bodies.length === 1) {
          return jsonResponse(
            {
              detail: {
                code: "helper_max_bytes_out_of_range",
                field: "helper_max_bytes",
                message: "The helper size (bytes) must be between 1024 and 1048576, got 2000000.",
              },
            },
            422
          );
        }
        return jsonResponse({ ...ENV, helper_max_count: 5, helper_max_bytes: 4096 });
      },
    });
    renderPage();
    const count = await screen.findByLabelText("Helpers per user");
    const size = screen.getByLabelText("Helper size (bytes)");
    expect(count).toHaveValue(20);
    expect(size).toHaveValue(65536);

    // The client range check mirrors the server and blocks the save.
    await user.clear(count);
    await user.type(count, "0");
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(await screen.findByText(/from 1 to 100/)).toBeInTheDocument();
    expect(bodies).toHaveLength(0);

    await user.clear(count);
    await user.type(count, "5");
    await user.clear(size);
    // In range for the client; the stub refuses the first save the way the server would.
    await user.type(size, "4096");
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(await screen.findByText(/must be between 1024 and 1048576/)).toBeInTheDocument();
    expect(bodies[0]).toMatchObject({ helper_max_count: 5, helper_max_bytes: 4096 });

    await user.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(bodies).toHaveLength(2));
    await waitFor(() => expect(screen.getByLabelText("Helpers per user")).toHaveValue(5));
    expect(screen.getByLabelText("Helper size (bytes)")).toHaveValue(4096);
  });

  it("lists every user's helpers, shows a helper's code and deletes one through a ConfirmModal", async () => {
    const user = userEvent.setup();
    const helper = (id: string, name: string, lastUsed: string | null) => ({
      id,
      user: { id: `u-${id}`, email: `${id}@x.test`, display_name: `Person ${id}` },
      persona: { id: `p-${id}`, name: `Persona ${id}` },
      name,
      description: `does ${name}`,
      byte_size: 2048,
      created_at: "2026-10-20T00:00:00Z",
      updated_at: "2026-10-20T00:00:00Z",
      last_used_at: lastUsed,
    });
    let remaining = [
      helper("h1", "parse_dxf.py", "2026-10-21T00:00:00Z"),
      helper("h2", "inspect.sh", null),
    ];
    const deleted: string[] = [];
    fetchStub.mockImplementation((url: string, init?: RequestInit) => {
      const method = (init?.method ?? "GET").toUpperCase();
      if (url.endsWith("/env-1")) return Promise.resolve(jsonResponse(ENV));
      if (/\/env-1\/(builds|tests)$/.test(url)) return Promise.resolve(jsonResponse([]));
      if (url.endsWith("/env-1/helpers")) return Promise.resolve(jsonResponse(remaining));
      if (url.endsWith("/env-1/helpers/h1") && method === "GET") {
        return Promise.resolve(jsonResponse({ ...remaining[0], content: "print('SECRET-CODE')" }));
      }
      if (url.endsWith("/env-1/helpers/h1") && method === "DELETE") {
        deleted.push("h1");
        remaining = remaining.filter((h) => h.id !== "h1");
        return Promise.resolve(jsonResponse(null, 204));
      }
      return Promise.resolve(jsonResponse({}));
    });
    renderPage();

    const section = await screen.findByTestId("environment-helpers");
    expect(await within(section).findByText("parse_dxf.py")).toBeInTheDocument();
    expect(within(section).getByText("Person h1")).toBeInTheDocument();
    expect(within(section).getByText("h2@x.test")).toBeInTheDocument();
    expect(within(section).getByText("Persona h2")).toBeInTheDocument();
    expect(within(section).getByText("does inspect.sh")).toBeInTheDocument();
    expect(within(section).getAllByText("2.0 KB")).toHaveLength(2);
    expect(within(section).getByText("Never")).toBeInTheDocument();

    await user.click(
      within(section).getByRole("button", { name: "View the code of parse_dxf.py" })
    );
    expect(await within(section).findByTestId("helper-code")).toHaveTextContent("SECRET-CODE");

    await user.click(
      within(section).getByRole("button", { name: "Delete parse_dxf.py of Person h1" })
    );
    const dialog = await screen.findByRole("dialog");
    expect(within(dialog).getByText(/Persona h1/)).toBeInTheDocument();
    expect(dialog.querySelector("input, select, textarea")).toBeNull();
    await user.click(within(dialog).getByRole("button", { name: "Delete" }));
    await waitFor(() => expect(deleted).toEqual(["h1"]));
    await waitFor(() => expect(within(section).queryByText("parse_dxf.py")).toBeNull());
    expect(within(section).getByText("inspect.sh")).toBeInTheDocument();
    expect(within(section).queryByTestId("helper-code")).toBeNull();
  });

  it("says so when no helper has been saved", async () => {
    routeFetch({});
    renderPage();
    const section = await screen.findByTestId("environment-helpers");
    expect(await within(section).findByText("No helpers saved yet.")).toBeInTheDocument();
  });
});

describe("Definitions", () => {
  const ORIGIN = {
    id: "imp-1",
    kind: "workspace",
    definition_id: "text-tools",
    definition_version: "1.4.0",
    source: null,
    files: [{ path: "definition.yaml", sha256: "c".repeat(64), size: 900 }],
    service_revision_id: null,
    imported_by: "u-1",
    imported_by_name: "Ada Admin",
    imported_at: "2026-10-30T09:00:00Z",
  };

  it("shows where an imported environment came from, with its file hashes", async () => {
    routeFetch({ env: { ...ENV, imported_from: ORIGIN } as typeof ENV });
    renderPage();
    const note = await screen.findByTestId("definition-origin");
    expect(note).toHaveTextContent("Imported from a file: text-tools 1.4.0 by Ada Admin");
    expect(note).toHaveTextContent("definition.yaml 900 B sha256 cccccccccccc");
  });

  it("names the source in the provenance line and offers a reviewed update", async () => {
    routeFetch({
      env: {
        ...ENV,
        imported_from: { ...ORIGIN, source: "https://defs.test/p", source_name: "Acme mirror" },
        update_available: { version: "1.5.0", source_id: "src-1", source_name: "Acme mirror" },
      } as typeof ENV,
    });
    renderPage();
    const origin = await screen.findByTestId("definition-origin");
    expect(origin).toHaveTextContent("Imported from Acme mirror: text-tools 1.4.0 by Ada Admin");
    expect(await screen.findByTestId("definition-update-note")).toHaveTextContent(
      "Update available: v1.5.0"
    );
  });

  it("shows no update note when none is on offer", async () => {
    routeFetch({ env: { ...ENV, imported_from: ORIGIN } as typeof ENV });
    renderPage();
    await screen.findByTestId("definition-origin");
    expect(screen.queryByTestId("definition-update-note")).not.toBeInTheDocument();
  });

  it("shows no origin for an environment made by hand", async () => {
    routeFetch({});
    renderPage();
    await screen.findByRole("heading", { name: "Edit environment" });
    expect(screen.queryByTestId("definition-origin")).not.toBeInTheDocument();
  });

  it("opens the export panel, suggesting the id and the imported version", async () => {
    routeFetch({ env: { ...ENV, imported_from: ORIGIN } as typeof ENV });
    renderPage();
    await screen.findByRole("heading", { name: "Edit environment" });
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: "Export definition" }));
    expect(screen.getByLabelText("Definition id")).toHaveValue("render-box");
    expect(screen.getByLabelText("Version")).toHaveValue("1.4.0");
    expect(screen.queryByLabelText("Code to export")).not.toBeInTheDocument();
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
        in_use: { environments: 1, services: 0, live_sessions: 0, live_containers: 0 },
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

  function routeWithRunners(env: Record<string, unknown>, patches: Record<string, unknown>[]) {
    fetchStub.mockImplementation((url: string, init?: RequestInit) => {
      const method = (init?.method ?? "GET").toUpperCase();
      if (url.endsWith("/api/admin/system/sandbox-runners"))
        return Promise.resolve(jsonResponse(RUNNERS));
      if (url.endsWith("/api/admin/tools/environments/env-1")) {
        if (method === "PATCH") {
          const body = JSON.parse(String(init?.body));
          patches.push(body);
          return Promise.resolve(jsonResponse({ ...env, ...body }));
        }
        return Promise.resolve(jsonResponse(env));
      }
      if (/\/env-1\/(builds|tests)$/.test(url)) return Promise.resolve(jsonResponse([]));
      if (url.endsWith("/env-1/helpers")) return Promise.resolve(jsonResponse([]));
      return Promise.resolve(jsonResponse({}));
    });
  }

  it("shows the Runs on choice in the Environment card, following the default", async () => {
    routeWithRunners(ENV, []);
    renderPage();
    const select = (await screen.findByLabelText("Runs on")) as HTMLSelectElement;
    await screen.findByRole("option", { name: "Paris" });
    expect(select.value).toBe("");
    expect(select.closest("section, div")).not.toBeNull();
  });

  it("moves the environment only after a confirm, and sends only runner_id", async () => {
    const patches: Record<string, unknown>[] = [];
    routeWithRunners(ENV, patches);
    const user = userEvent.setup();
    renderPage();
    await screen.findByRole("option", { name: "Paris" });
    await user.selectOptions(screen.getByLabelText("Runs on"), "r2");
    expect(patches).toHaveLength(0);
    expect(screen.getByTestId("runs-on-confirm")).toHaveTextContent(
      "Move Render box to Paris? Its running sessions end now, and its image is built again on Paris before the next call."
    );
    await user.click(screen.getByRole("button", { name: "Move" }));
    await waitFor(() => expect(patches).toHaveLength(1));
    expect(patches[0]).toEqual({ runner_id: "r2" });
  });

  it("follows the default again with an explicit null", async () => {
    const patches: Record<string, unknown>[] = [];
    routeWithRunners({ ...ENV, runner_id: "r2" }, patches);
    const user = userEvent.setup();
    renderPage();
    const select = (await screen.findByLabelText("Runs on")) as HTMLSelectElement;
    await waitFor(() => expect(select.value).toBe("r2"));
    await user.selectOptions(select, "");
    await user.click(screen.getByRole("button", { name: "Move" }));
    await waitFor(() => expect(patches).toHaveLength(1));
    expect(patches[0]).toEqual({ runner_id: null });
  });

  it("an ordinary save of an environment on a runner never carries runner_id", async () => {
    const patches: Record<string, unknown>[] = [];
    routeWithRunners({ ...ENV, runner_id: "r2" }, patches);
    const user = userEvent.setup();
    renderPage();
    const name = await screen.findByLabelText("Display name");
    await user.clear(name);
    await user.type(name, "Render farm");
    await user.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(patches).toHaveLength(1));
    expect(Object.keys(patches[0])).not.toContain("runner_id");
  });

  it("flags a runner that is down", async () => {
    routeWithRunners(
      {
        ...ENV,
        runner: {
          id: "r1",
          display_name: "Berlin",
          is_default: true,
          enabled: true,
          check_ok: false,
          check_error: "Connection refused",
        },
      },
      []
    );
    renderPage();
    expect(await screen.findByText("Runner unreachable")).toBeInTheDocument();
  });
});

describe("Sandbox size", () => {
  const RUNNER = {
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

  function routeSize(
    env: Record<string, unknown>,
    patches: Record<string, unknown>[],
    refuse?: Record<string, unknown>
  ) {
    fetchStub.mockImplementation((url: string, init?: RequestInit) => {
      const method = (init?.method ?? "GET").toUpperCase();
      if (url.endsWith("/api/admin/system/sandbox-runners"))
        return Promise.resolve(jsonResponse({ runners: [], implicit_default: null }));
      if (url.endsWith("/api/admin/tools/environments/env-1")) {
        if (method === "PATCH") {
          const body = JSON.parse(String(init?.body));
          patches.push(body);
          if (refuse) return Promise.resolve(jsonResponse({ detail: refuse }, 422));
          return Promise.resolve(jsonResponse({ ...env, ...body }));
        }
        return Promise.resolve(jsonResponse(env));
      }
      if (/\/env-1\/(builds|tests)$/.test(url)) return Promise.resolve(jsonResponse([]));
      if (url.endsWith("/env-1/helpers")) return Promise.resolve(jsonResponse([]));
      return Promise.resolve(jsonResponse({}));
    });
  }

  it("shows the Size card empty, with the runner's defaults as placeholders and the helper", async () => {
    routeSize({ ...ENV, runner: RUNNER }, []);
    renderPage();
    const card = await screen.findByTestId("environment-size");
    expect(within(card).getByLabelText("CPUs")).toHaveValue("");
    expect(within(card).getByLabelText("CPUs")).toHaveAttribute(
      "placeholder",
      "Runner default (2)"
    );
    expect(within(card).getByLabelText("Memory (GiB)")).toHaveAttribute(
      "placeholder",
      "Runner default (4 GiB)"
    );
    expect(within(card).getByLabelText("Work space (GiB)")).toHaveAttribute(
      "placeholder",
      "Runner default (1 GiB)"
    );
    expect(card).toHaveTextContent(
      "Work space (/work) and /tmp live in memory; at least 768 MiB is left for programs. Changes apply to the next session."
    );
  });

  it("shows the sizes the environment asks for, memory in GiB", async () => {
    routeSize({ ...ENV, runner: RUNNER, cpus: 4, memory_mib: 6144, work_mib: 1536 }, []);
    renderPage();
    const card = await screen.findByTestId("environment-size");
    expect(within(card).getByLabelText("CPUs")).toHaveValue("4");
    expect(within(card).getByLabelText("Memory (GiB)")).toHaveValue("6");
    expect(within(card).getByLabelText("Work space (GiB)")).toHaveValue("1.5");
  });

  it("an ordinary save sends no size, even for an environment that has one", async () => {
    const patches: Record<string, unknown>[] = [];
    routeSize({ ...ENV, runner: RUNNER, cpus: 4, memory_mib: 6144, work_mib: 1536 }, patches);
    const user = userEvent.setup();
    renderPage();
    const name = await screen.findByLabelText("Display name");
    await user.clear(name);
    await user.type(name, "Render farm");
    await user.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(patches).toHaveLength(1));
    expect(Object.keys(patches[0])).not.toContain("cpus");
    expect(Object.keys(patches[0])).not.toContain("memory_mib");
    expect(Object.keys(patches[0])).not.toContain("work_mib");
    expect(Object.keys(patches[0])).not.toContain("runner_id");
  });

  it("sends only the sizes that were changed, in MiB", async () => {
    const patches: Record<string, unknown>[] = [];
    routeSize({ ...ENV, runner: RUNNER }, patches);
    const user = userEvent.setup();
    renderPage();
    await user.type(await screen.findByLabelText("CPUs"), "4");
    await user.type(screen.getByLabelText("Memory (GiB)"), "6.5");
    await user.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(patches).toHaveLength(1));
    expect(patches[0]).toMatchObject({ cpus: 4, memory_mib: 6656 });
    expect(Object.keys(patches[0])).not.toContain("work_mib");
  });

  it("clearing a size sends null, and only that one", async () => {
    const patches: Record<string, unknown>[] = [];
    routeSize({ ...ENV, runner: RUNNER, cpus: 4, memory_mib: 6144 }, patches);
    const user = userEvent.setup();
    renderPage();
    await user.clear(await screen.findByLabelText("CPUs"));
    await user.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(patches).toHaveLength(1));
    expect(patches[0]).toMatchObject({ cpus: null });
    expect(Object.keys(patches[0])).not.toContain("memory_mib");
    // The saved record is the new baseline: a second save sends nothing about sizes.
    const name = screen.getByLabelText("Display name");
    await user.clear(name);
    await user.type(name, "Render farm");
    await user.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(patches).toHaveLength(2));
    expect(Object.keys(patches[1])).not.toContain("cpus");
  });

  it("shows a size the runner refuses under its field, with the numbers", async () => {
    const patches: Record<string, unknown>[] = [];
    routeSize({ ...ENV, runner: RUNNER }, patches, {
      code: "size_exceeds_runner",
      field: "cpus",
      message:
        "«Render box» asks for 8 CPUs; the «Local» sandbox runner allows at most 4 CPUs per sandbox. Raise the runner's maximum in System → Sandbox runners, or choose a larger runner.",
      runner_id: "r-big",
    });
    const user = userEvent.setup();
    renderPage();
    const cpus = await screen.findByLabelText("CPUs");
    await user.type(cpus, "8");
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(
      await screen.findByText(/the «Local» sandbox runner allows at most 4 CPUs per sandbox/)
    ).toBeInTheDocument();
    expect(cpus).toHaveAttribute("aria-invalid", "true");
    expect(screen.queryByTestId("environment-form-error")).toBeNull();
    // The Size card links to the runner that refused, with its panel open.
    expect(
      within(screen.getByTestId("environment-size")).getByTestId("sandbox-refusal-link")
    ).toHaveAttribute("href", "/admin/system?tab=sandbox-runners&runner=r-big");
  });

  it("refuses a memory that is not a number before sending", async () => {
    const patches: Record<string, unknown>[] = [];
    routeSize({ ...ENV, runner: RUNNER }, patches);
    const user = userEvent.setup();
    renderPage();
    await user.type(await screen.findByLabelText("Memory (GiB)"), "abc");
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(await screen.findByText(/Memory: enter a number of GiB/)).toBeInTheDocument();
    expect(patches).toHaveLength(0);
  });

  it("renames an environment whose stored memory is not a multiple of 512 MiB", async () => {
    const patches: Record<string, unknown>[] = [];
    routeSize({ ...ENV, runner: RUNNER, memory_mib: 3000 }, patches);
    const user = userEvent.setup();
    renderPage();
    expect(await screen.findByLabelText("Memory (GiB)")).toHaveValue("2.9296875");
    const name = screen.getByLabelText("Display name");
    await user.clear(name);
    await user.type(name, "Render farm");
    await user.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(patches).toHaveLength(1));
    expect(Object.keys(patches[0])).not.toContain("memory_mib");
  });
});
