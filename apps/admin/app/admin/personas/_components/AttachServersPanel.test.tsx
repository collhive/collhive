/**
 * Sociable tests for the "Servers & tools" panel: the real panel, rows and checklist over a real `useClient()`,
 * with only `fetch` faked — by a small in-memory backend that applies the
 * PUT/DELETE it receives, so every assertion after a click reads what the
 * panel re-fetched, not a scripted reply.
 */
import type { PersonaAttachableServer, PersonaServerItem } from "@collhive/types";
import { cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AdminAuthWrapper, jsonResponse } from "@/test-support/adminModalTest";
import { AttachServersPanel } from "./AttachServersPanel";

const fetchStub = vi.hoisted(() => {
  const stub = vi.fn();
  vi.stubGlobal("fetch", stub);
  return stub;
});

vi.mock("next/navigation", () => ({
  useRouter: vi.fn(() => ({ push: vi.fn() })),
}));

process.env.NEXT_PUBLIC_API_URL = "http://localhost:8000";

interface FakeServer {
  id: string;
  display_name: string;
  kind: string;
  credential_scope: string;
  enabled: boolean;
  manifest: string[];
}

const SERVERS: FakeServer[] = [
  {
    id: "srv-gh",
    display_name: "GitHub",
    kind: "native_mcp",
    credential_scope: "per_user",
    enabled: true,
    manifest: ["create_issue", "list_issues", "search_code"],
  },
  {
    id: "srv-jira",
    display_name: "Jira",
    kind: "native_mcp",
    credential_scope: "shared",
    enabled: true,
    manifest: ["get_ticket", "update_ticket"],
  },
];

let attached: Map<string, string[] | null>;
let writes: { method: string; serverId: string; body?: unknown }[];
let refusePut: string | null;

function item(s: FakeServer, names: string[] | null): PersonaServerItem {
  return {
    mcp_server_id: s.id,
    display_name: s.display_name,
    kind: s.kind,
    enabled: s.enabled,
    credential_scope: s.credential_scope,
    tool_names: names,
    manifest_tool_names: s.manifest,
    effective_tool_names: names === null ? s.manifest : names.filter((n) => s.manifest.includes(n)),
  };
}

function attachable(s: FakeServer): PersonaAttachableServer {
  return {
    mcp_server_id: s.id,
    display_name: s.display_name,
    kind: s.kind,
    credential_scope: s.credential_scope,
    tool_count: s.manifest.length,
    tool_names: s.manifest,
  };
}

function installBackend() {
  fetchStub.mockImplementation(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input instanceof Request ? input.url : input);
    const method = (init?.method ?? "GET").toUpperCase();
    if (url.endsWith("/api/admin/personas/p-1/servers") && method === "GET") {
      return jsonResponse(
        SERVERS.filter((s) => attached.has(s.id)).map((s) => item(s, attached.get(s.id) ?? null))
      );
    }
    if (url.endsWith("/api/admin/personas/p-1/attachable-servers") && method === "GET") {
      return jsonResponse(SERVERS.filter((s) => !attached.has(s.id)).map(attachable));
    }
    const m = url.match(/\/api\/admin\/personas\/p-1\/servers\/([^/]+)$/);
    if (m && method === "PUT" && refusePut) {
      return jsonResponse({ detail: refusePut }, 422);
    }
    if (m && method === "PUT") {
      const body = JSON.parse(String(init?.body));
      writes.push({ method, serverId: m[1], body });
      attached.set(m[1], body.tool_names);
      const s = SERVERS.find((x) => x.id === m[1]) as FakeServer;
      return jsonResponse(item(s, body.tool_names));
    }
    if (m && method === "DELETE") {
      writes.push({ method, serverId: m[1] });
      attached.delete(m[1]);
      return new Response(null, { status: 204 });
    }
    return jsonResponse({ detail: `unmocked ${method} ${url}` }, 404);
  });
}

function renderPanel(onChanged = vi.fn()) {
  render(<AttachServersPanel personaId="p-1" onChanged={onChanged} onCancel={vi.fn()} />, {
    wrapper: AdminAuthWrapper,
  });
  return onChanged;
}

const row = (id: string) =>
  document.querySelector(`[data-agent-id="attachable-server-row-${id}"]`) as HTMLElement;

describe("AttachServersPanel", () => {
  beforeEach(() => {
    localStorage.setItem("collhive_token", "test-token");
    fetchStub.mockReset();
    attached = new Map([["srv-jira", ["get_ticket"]]]);
    writes = [];
    refusePut = null;
    installBackend();
  });

  it("labels a service as a Service, attachable like any server", async () => {
    const service: FakeServer = {
      id: "srv-svc",
      display_name: "Cloud files",
      kind: "service",
      credential_scope: "per_user",
      enabled: true,
      manifest: ["search", "upload"],
    };
    SERVERS.push(service);
    try {
      renderPanel();
      expect(await screen.findByText("Cloud files")).toBeInTheDocument();
      expect(screen.getByTestId("server-status-srv-svc")).toHaveTextContent("Service · 2 tools");
    } finally {
      SERVERS.pop();
    }
  });

  it("labels an execution environment as an environment, attachable like any server", async () => {
    const user = userEvent.setup();
    const environment: FakeServer = {
      id: "srv-env",
      display_name: "Python sandbox",
      kind: "environment",
      credential_scope: "shared",
      enabled: true,
      manifest: ["exec", "read_file", "run_script", "session_end", "session_start", "write_file"],
    };
    SERVERS.push(environment);
    try {
      renderPanel();
      expect(await screen.findByText("Python sandbox")).toBeInTheDocument();
      expect(screen.getByTestId("server-environment-badge-srv-env")).toHaveTextContent(
        "Environment"
      );
      expect(screen.getByTestId("server-status-srv-env")).toHaveTextContent(
        "Environment · 6 tools"
      );
      expect(screen.queryByTestId("server-environment-inert-srv-env")).not.toBeInTheDocument();
      expect(screen.queryByText(/Not active yet/)).not.toBeInTheDocument();
      expect(screen.getByTestId("attach-servers-help")).toHaveTextContent(
        "The persona's chat runs with the tools attached here."
      );
      // An ordinary server carries no environment badge or note.
      expect(screen.queryByTestId("server-environment-inert-srv-gh")).toBeNull();
      expect(screen.queryByTestId("server-environment-badge-srv-gh")).toBeNull();
      expect(screen.getByTestId("server-status-srv-gh")).toHaveTextContent("MCP · 3 tools");

      await user.click(within(row("srv-env")).getByRole("button", { name: "Attach" }));
      await waitFor(() =>
        expect(screen.getByTestId("server-status-srv-env")).toHaveTextContent(
          "Environment · All tools"
        )
      );
      expect(writes).toEqual([{ method: "PUT", serverId: "srv-env", body: { tool_names: null } }]);
    } finally {
      SERVERS.pop();
    }
  });

  it("the built-in server attaches an explicit list and never offers 'follows the manifest'", async () => {
    const user = userEvent.setup();
    const builtin: FakeServer = {
      id: "srv-builtin",
      display_name: "Built-in tools",
      kind: "builtin",
      credential_scope: "shared",
      enabled: true,
      manifest: ["download_file", "list_my_skills"],
    };
    SERVERS.push(builtin);
    try {
      renderPanel();
      await screen.findByText("Built-in tools");

      await user.click(within(row("srv-builtin")).getByRole("button", { name: "Attach" }));
      await waitFor(() =>
        expect(screen.getByTestId("server-status-srv-builtin")).toHaveTextContent(
          "Built-in · 2 of 2 tools"
        )
      );
      expect(screen.getByTestId("server-status-srv-builtin")).not.toHaveTextContent(/follows/);
      expect(writes).toEqual([
        {
          method: "PUT",
          serverId: "srv-builtin",
          body: { tool_names: ["download_file", "list_my_skills"] },
        },
      ]);

      await user.click(within(row("srv-builtin")).getByRole("button", { name: "Choose tools" }));
      expect(screen.queryByRole("switch")).toBeNull();
      expect(screen.queryByRole("button", { name: "All tools" })).toBeNull();
      expect(screen.getByTestId("server-explicit-note-srv-builtin")).toHaveTextContent(
        "added later appears unticked"
      );

      // A tool the registry gains later is not granted to the stored list.
      builtin.manifest = ["download_file", "list_my_skills", "new_tool"];
      cleanup();
      renderPanel();
      await screen.findByText("Built-in tools");
      expect(screen.getByTestId("server-status-srv-builtin")).toHaveTextContent(
        "Built-in · 2 of 3 tools"
      );
      await user.click(within(row("srv-builtin")).getByRole("button", { name: "Choose tools" }));
      expect(screen.getByRole("checkbox", { name: "new_tool" })).not.toBeChecked();
    } finally {
      SERVERS.pop();
    }
  });

  it("lists attached servers with their tool coverage and the rest as attachable", async () => {
    renderPanel();
    expect(await screen.findByText("GitHub")).toBeInTheDocument();

    expect(screen.getByTestId("server-status-srv-jira")).toHaveTextContent("1 of 2 tools");
    expect(within(row("srv-jira")).getByRole("button", { name: "Detach" })).toBeInTheDocument();
    expect(screen.getByTestId("server-status-srv-gh")).toHaveTextContent("MCP · 3 tools");
    // A per-user server carries its scope badge.
    expect(within(row("srv-gh")).getByText("Per-user")).toBeInTheDocument();
    expect(within(row("srv-jira")).queryByText("Per-user")).not.toBeInTheDocument();
    expect(screen.getByText("1 attached")).toBeInTheDocument();
  });

  it("Attach attaches every tool, following the manifest", async () => {
    const user = userEvent.setup();
    const onChanged = renderPanel();
    await screen.findByText("GitHub");

    await user.click(within(row("srv-gh")).getByRole("button", { name: "Attach" }));

    await waitFor(() =>
      expect(screen.getByTestId("server-status-srv-gh")).toHaveTextContent(
        "All tools — follows the server's manifest (all 3 tools)"
      )
    );
    expect(writes).toEqual([{ method: "PUT", serverId: "srv-gh", body: { tool_names: null } }]);
    expect(onChanged).toHaveBeenCalledTimes(1);
  });

  it("Choose tools narrows to a chosen list; the Follow the server switch widens back", async () => {
    const user = userEvent.setup();
    renderPanel();
    await screen.findByText("GitHub");

    await user.click(within(row("srv-gh")).getByRole("button", { name: "Choose tools" }));
    // Unattached: starts from the whole manifest ticked.
    await user.click(screen.getByRole("checkbox", { name: "search_code" }));
    await user.click(screen.getByRole("button", { name: "Save 2 tools" }));

    await waitFor(() =>
      expect(screen.getByTestId("server-status-srv-gh")).toHaveTextContent("2 of 3 tools")
    );
    expect(writes.at(-1)).toEqual({
      method: "PUT",
      serverId: "srv-gh",
      body: { tool_names: ["create_issue", "list_issues"] },
    });

    await user.click(within(row("srv-gh")).getByRole("button", { name: "Choose tools" }));
    // Attached as a list: starts from that list.
    expect(screen.getByRole("checkbox", { name: "search_code" })).not.toBeChecked();
    expect(screen.getByRole("checkbox", { name: "create_issue" })).toBeChecked();
    expect(screen.getByRole("switch", { name: "Follow the server" })).not.toBeChecked();
    await user.click(screen.getByRole("switch", { name: "Follow the server" }));
    await user.click(screen.getByRole("button", { name: "Save" }));

    await waitFor(() =>
      expect(screen.getByTestId("server-status-srv-gh")).toHaveTextContent("all 3 tools")
    );
    expect(writes.at(-1)).toEqual({
      method: "PUT",
      serverId: "srv-gh",
      body: { tool_names: null },
    });
  });

  it("saving with nothing chosen is disabled", async () => {
    const user = userEvent.setup();
    renderPanel();
    await screen.findByText("Jira");

    await user.click(within(row("srv-jira")).getByRole("button", { name: "Choose tools" }));
    await user.click(screen.getByRole("checkbox", { name: "get_ticket" }));

    expect(screen.getByRole("button", { name: "Save 0 tools" })).toBeDisabled();
  });

  it("Detach removes the attachment and the server becomes attachable again", async () => {
    const user = userEvent.setup();
    const onChanged = renderPanel();
    await screen.findByText("Jira");

    await user.click(within(row("srv-jira")).getByRole("button", { name: "Detach" }));

    await waitFor(() =>
      expect(within(row("srv-jira")).getByRole("button", { name: "Attach" })).toBeInTheDocument()
    );
    expect(writes).toEqual([{ method: "DELETE", serverId: "srv-jira" }]);
    expect(onChanged).toHaveBeenCalledTimes(1);
    expect(screen.getByText("0 attached")).toBeInTheDocument();
  });

  it("searches by server name or tool name", async () => {
    const user = userEvent.setup();
    renderPanel();
    await screen.findByText("GitHub");

    await user.type(screen.getByRole("textbox", { name: "Search servers or tools" }), "ticket");

    expect(screen.queryByText("GitHub")).not.toBeInTheDocument();
    expect(screen.getByText("Jira")).toBeInTheDocument();
  });

  it("shows the server's refusal and keeps the row as it was", async () => {
    const user = userEvent.setup();
    refusePut = "Not in the manifest of 'GitHub': nope";
    renderPanel();
    await screen.findByText("GitHub");

    await user.click(within(row("srv-gh")).getByRole("button", { name: "Attach" }));

    expect(await screen.findByText(/Not in the manifest of 'GitHub'/)).toBeInTheDocument();
    expect(screen.getByTestId("server-status-srv-gh")).toHaveTextContent("MCP · 3 tools");
  });

  describe("Follow the server switch", () => {
    const sw = () => screen.getByRole("switch", { name: "Follow the server" });
    const boxes = () => screen.getAllByRole("checkbox") as HTMLInputElement[];

    async function openChecklist(id: string) {
      const user = userEvent.setup();
      renderPanel();
      await screen.findByText("GitHub");
      await user.click(within(row(id)).getByRole("button", { name: "Choose tools" }));
      return user;
    }

    it("starts ON for a following attachment and OFF for an explicit or unattached one", async () => {
      attached = new Map([
        ["srv-gh", null],
        ["srv-jira", ["get_ticket"]],
      ]);
      const user = await openChecklist("srv-gh");
      expect(sw()).toBeChecked();
      expect(sw()).toHaveAttribute("data-agent-id", "switch-follow-server-srv-gh");
      expect(
        screen.getByText("Every tool it publishes, including ones it adds later.")
      ).toBeVisible();
      await user.click(within(row("srv-gh")).getByRole("button", { name: "Choose tools" }));

      await user.click(within(row("srv-jira")).getByRole("button", { name: "Choose tools" }));
      expect(sw()).not.toBeChecked();
    });

    it("an unattached row's checklist starts OFF", async () => {
      await openChecklist("srv-gh");
      expect(sw()).not.toBeChecked();
    });

    it("ON ticks and disables every box, and Save stores null", async () => {
      const user = await openChecklist("srv-jira");
      expect(screen.getByRole("checkbox", { name: "update_ticket" })).not.toBeChecked();
      await user.click(sw());
      for (const b of boxes()) {
        expect(b).toBeChecked();
        expect(b).toBeDisabled();
      }
      await user.click(screen.getByRole("button", { name: "Save" }));
      await waitFor(() =>
        expect(screen.getByTestId("server-status-srv-jira")).toHaveTextContent("All tools")
      );
      expect(writes).toEqual([{ method: "PUT", serverId: "srv-jira", body: { tool_names: null } }]);
      expect(screen.getByTestId("server-follows-badge-srv-jira")).toHaveTextContent(
        "Follows server"
      );
    });

    it("OFF keeps the ticks, and Save stores the list", async () => {
      const user = await openChecklist("srv-jira");
      await user.click(screen.getByRole("checkbox", { name: "update_ticket" }));
      await user.click(sw());
      await user.click(sw());
      expect(screen.getByRole("checkbox", { name: "get_ticket" })).toBeChecked();
      expect(screen.getByRole("checkbox", { name: "update_ticket" })).toBeChecked();
      expect(screen.getByRole("checkbox", { name: "get_ticket" })).toBeEnabled();
      await user.click(screen.getByRole("button", { name: "Save 2 tools" }));
      await waitFor(() => expect(writes).toHaveLength(1));
      expect(writes[0].body).toEqual({ tool_names: ["get_ticket", "update_ticket"] });
    });

    it("a following attachment switched OFF is pre-ticked with the manifest and saves that list", async () => {
      attached = new Map([["srv-gh", null]]);
      const user = await openChecklist("srv-gh");
      await user.click(sw());
      expect(boxes().every((b) => b.checked && !b.disabled)).toBe(true);
      await user.click(screen.getByRole("checkbox", { name: "search_code" }));
      await user.click(screen.getByRole("button", { name: "Save 2 tools" }));
      await waitFor(() => expect(writes).toHaveLength(1));
      expect(writes[0].body).toEqual({ tool_names: ["create_issue", "list_issues"] });
    });

    it("switching ON then OFF restores the earlier selection", async () => {
      const user = await openChecklist("srv-jira");
      await user.click(sw());
      expect(screen.getByRole("checkbox", { name: "update_ticket" })).toBeChecked();
      await user.click(sw());
      expect(screen.getByRole("checkbox", { name: "update_ticket" })).not.toBeChecked();
      await user.click(screen.getByRole("button", { name: "Save 1 tool" }));
      await waitFor(() => expect(writes).toHaveLength(1));
      expect(writes[0].body).toEqual({ tool_names: ["get_ticket"] });
    });

    it("Save is disabled at zero ticked while OFF but enabled once ON, and sends null", async () => {
      const user = await openChecklist("srv-jira");
      await user.click(screen.getByRole("checkbox", { name: "get_ticket" }));
      expect(screen.getByRole("button", { name: "Save 0 tools" })).toBeDisabled();
      await user.click(sw());
      const save = screen.getByRole("button", { name: "Save" });
      expect(save).toBeEnabled();
      await user.click(save);
      await waitFor(() => expect(writes).toHaveLength(1));
      expect(writes[0].body).toEqual({ tool_names: null });
    });

    it("the switch is described by its note, environment line included", async () => {
      await openChecklist("srv-jira");
      expect(sw()).toHaveAttribute("aria-describedby", "server-follow-note-srv-jira");
      expect(sw()).toHaveAccessibleDescription(
        "Every tool it publishes, including ones it adds later."
      );
    });

    it("flipping the switch alone sends no request", async () => {
      const user = await openChecklist("srv-jira");
      await user.click(sw());
      await user.click(sw());
      await user.click(sw());
      expect(writes).toEqual([]);
      const puts = fetchStub.mock.calls.filter(
        (c) => String((c[1] as RequestInit | undefined)?.method ?? "GET").toUpperCase() !== "GET"
      );
      expect(puts).toEqual([]);
    });

    it("the freeze note shows only for a following attachment switched OFF", async () => {
      attached = new Map([
        ["srv-gh", null],
        ["srv-jira", ["get_ticket"]],
      ]);
      const user = await openChecklist("srv-gh");
      const note = "Saving fixes this list: tools the server adds later will not be included.";
      expect(screen.queryByText(note)).toBeNull();
      await user.click(sw());
      expect(screen.getByText(note)).toBeInTheDocument();
      await user.click(sw());
      expect(screen.queryByText(note)).toBeNull();
      await user.click(within(row("srv-gh")).getByRole("button", { name: "Choose tools" }));

      // An explicit attachment switched ON then OFF never shows it.
      await user.click(within(row("srv-jira")).getByRole("button", { name: "Choose tools" }));
      await user.click(sw());
      await user.click(sw());
      expect(screen.queryByText(note)).toBeNull();
    });

    it("an environment shows the extra line; an ordinary server does not", async () => {
      const environment: FakeServer = {
        id: "srv-env",
        display_name: "Python sandbox",
        kind: "environment",
        credential_scope: "shared",
        enabled: true,
        manifest: ["exec", "read_file"],
      };
      SERVERS.push(environment);
      try {
        const user = await openChecklist("srv-env");
        const line = "Includes the session and file tools every environment has.";
        expect(screen.getByText(line)).toBeInTheDocument();
        await user.click(within(row("srv-env")).getByRole("button", { name: "Choose tools" }));
        await user.click(within(row("srv-gh")).getByRole("button", { name: "Choose tools" }));
        expect(screen.queryByText(line)).toBeNull();
      } finally {
        SERVERS.pop();
      }
    });

    it("the Follows server badge shows only on a following attachment", async () => {
      attached = new Map([
        ["srv-gh", null],
        ["srv-jira", ["get_ticket"]],
      ]);
      renderPanel();
      await screen.findByText("GitHub");
      expect(screen.getByTestId("server-follows-badge-srv-gh")).toHaveTextContent("Follows server");
      expect(screen.queryByTestId("server-follows-badge-srv-jira")).toBeNull();
    });
  });
});
