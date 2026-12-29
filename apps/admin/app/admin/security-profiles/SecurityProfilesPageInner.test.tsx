/**
 * Sociable tests for SecurityProfilesPageInner — the admin Security profiles
 * page.
 *
 * Cluster: SecurityProfilesPageInner → editor components → useClient (real)
 * → fetch (seam, URL+method-routed). next/navigation mocked.
 *
 * Behaviour verified:
 *   1. The workspace default chat policy renders at the top ("Workspace
 *      default"), from `system_config`.
 *   2. The list shows each profile's entries, chat-policy mode, user count
 *      and a warning pill.
 *   3. New profile opens an inline panel (never a dialog); the two list
 *      editors add a server (deny), a tool picked from the chosen server's
 *      manifest AND a free-text tool not in it (marked "Not in manifest");
 *      there is no skill list (profiles restrict servers and tools only —
 *      migration 0109); the chat-policy override reveals its fields; Create
 *      POSTs the whole draft.
 *   4. Edit loads the profile, shows its drift warnings, and Save PATCHes
 *      the replaced lists; Save stays disabled until something changes.
 *   5. Delete confirms (yes/no) and DELETEs.
 */

import { act, cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ReactNode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AuthProvider } from "@/lib/auth";
import { SecurityProfilesPageInner } from "./SecurityProfilesPageInner";

/** Mutable per test — the detail GET's response. */
const detailOverride = vi.hoisted(() => ({ current: null as Record<string, unknown> | null }));

const fetchStub = vi.hoisted(() => {
  const stub = vi.fn();
  vi.stubGlobal("fetch", stub);
  return stub;
});

vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: vi.fn(), replace: vi.fn() }),
  usePathname: () => "/admin/security-profiles",
  useSearchParams: () => ({ get: () => null }),
}));

process.env.NEXT_PUBLIC_API_URL = "http://localhost:8000";

function jsonResponse(data: unknown, status = 200): Response {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

const SERVERS = [
  { id: "srv-gh", name: "github", display_name: "GitHub", enabled: true, kind: "native_mcp" },
  { id: "srv-off", name: "old", display_name: "Retired", enabled: false, kind: "native_mcp" },
];

const LIST_ITEM = {
  id: "prof-1",
  name: "Contractors",
  description: "Outside staff",
  chat_policy_override: true,
  restrict_servers: true,
  server_entry_count: 1,
  tool_entry_count: 2,
  user_count: 3,
  warning_count: 1,
};

const DETAIL = {
  id: "prof-1",
  name: "Contractors",
  description: "Outside staff",
  restrict_servers: true,
  allow_dont_ask_again: true,
  allow_secret_questions: true,
  chat_policy_override: true,
  chat_policy_enabled: true,
  chat_policy_whitelist: null,
  chat_policy_blacklist: "salaries",
  chat_policy_refusal_message: null,
  servers: [{ mcp_server_id: "srv-gh", effect: "allow", server_name: "GitHub" }],
  tools: [
    {
      mcp_server_id: "srv-gh",
      mcp_tool: "delete_repo",
      effect: "deny",
      server_name: "GitHub",
      in_manifest: true,
    },
    {
      mcp_server_id: "srv-gh",
      mcp_tool: "gone",
      effect: "deny",
      server_name: "GitHub",
      in_manifest: false,
    },
  ],
  warnings: [
    { kind: "unresolvable_deny", mcp_server_id: "srv-gh", server_name: "GitHub", mcp_tool: "gone" },
  ] as Record<string, unknown>[],
  user_count: 3,
  created_at: "2026-09-24T00:00:00Z",
  updated_at: "2026-09-24T00:00:00Z",
};

function route(profiles = [LIST_ITEM]) {
  fetchStub.mockImplementation((url: string, init?: RequestInit) => {
    const method = (init?.method ?? "GET").toUpperCase();
    if (url.includes("/api/admin/system/config")) {
      return Promise.resolve(
        jsonResponse({
          chat_policy_enabled: true,
          chat_policy_whitelist: null,
          chat_policy_blacklist: "politics",
          chat_policy_refusal_message: null,
        })
      );
    }
    if (url.includes("/api/admin/tools/mcp-servers/srv-gh/tools")) {
      return Promise.resolve(
        jsonResponse([{ name: "read_repo" }, { name: "delete_repo" }, { name: "open_pr" }])
      );
    }
    if (url.endsWith("/api/admin/tools/mcp-servers")) return Promise.resolve(jsonResponse(SERVERS));
    if (url.endsWith("/api/admin/security-profiles") && method === "GET") {
      return Promise.resolve(jsonResponse(profiles));
    }
    if (url.endsWith("/api/admin/security-profiles") && method === "POST") {
      const body = JSON.parse(init?.body as string);
      return Promise.resolve(jsonResponse({ ...DETAIL, ...body, id: "prof-new" }, 201));
    }
    if (url.endsWith("/api/admin/security-profiles/prof-1") && method === "GET") {
      return Promise.resolve(jsonResponse(detailOverride.current ?? DETAIL));
    }
    if (url.endsWith("/api/admin/security-profiles/prof-1") && method === "PATCH") {
      return Promise.resolve(jsonResponse(DETAIL));
    }
    if (url.endsWith("/api/admin/security-profiles/prof-1") && method === "DELETE") {
      return Promise.resolve(new Response(null, { status: 204 }));
    }
    return Promise.resolve(jsonResponse({}));
  });
}

function Wrapper({ children }: { children: ReactNode }) {
  return <AuthProvider>{children}</AuthProvider>;
}

function renderPage() {
  localStorage.setItem("collhive_token", "test-token");
  return render(
    <Wrapper>
      <SecurityProfilesPageInner />
    </Wrapper>
  );
}

function callsTo(suffix: string, method: string) {
  return fetchStub.mock.calls.filter(
    ([u, init]) =>
      String(u).endsWith(suffix) &&
      ((init as RequestInit | undefined)?.method ?? "GET").toUpperCase() === method
  );
}

beforeEach(() => {
  cleanup();
  detailOverride.current = null;
  fetchStub.mockReset();
  localStorage.clear();
});

describe("SecurityProfilesPageInner — list and workspace default", () => {
  it("shows the workspace default chat policy at the top and the profiles below", async () => {
    route();
    renderPage();
    expect(await screen.findByText("Workspace default")).toBeInTheDocument();
    expect(await screen.findByText("Contractors")).toBeInTheDocument();
    expect(screen.getByText("1 server · 2 tools")).toBeInTheDocument();
    expect(screen.getByText("Own policy")).toBeInTheDocument();
    expect(screen.getByText("3 users")).toBeInTheDocument();
    expect(screen.getByText("1 warning")).toBeInTheDocument();
  });
});

describe("SecurityProfilesPageInner — create inline", () => {
  // One page render costs ~200 ms per interaction in jsdom, so the old single
  // test (about 35 steps, 2.4-3 s idle, 4-5.6 s loaded) is three focused ones
  // that each POST and check their own part of the body.
  async function openNewProfile(name: string) {
    const user = userEvent.setup({ delay: null });
    route([]);
    renderPage();
    await screen.findByText("Workspace default");
    await user.click(screen.getByRole("button", { name: "New profile" }));
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    await user.type(screen.getByLabelText("Name"), name);
    return user;
  }

  async function createAndReadBody(user: ReturnType<typeof userEvent.setup>) {
    await user.click(screen.getByRole("button", { name: "Create profile" }));
    await waitFor(() => expect(callsTo("/api/admin/security-profiles", "POST")).toHaveLength(1));
    const [post] = callsTo("/api/admin/security-profiles", "POST");
    return JSON.parse((post[1] as RequestInit).body as string);
  }

  it("offers only enabled servers, adds one to the list and POSTs it — no skill list", async () => {
    const user = await openNewProfile("Interns");
    const serverSelect = screen.getByLabelText("MCP servers");
    expect(within(serverSelect).queryByText("Retired")).not.toBeInTheDocument();
    await user.selectOptions(serverSelect, "srv-gh");
    await user.click(screen.getByRole("button", { name: "Add server" }));
    const serverEntries = screen.getByRole("list", { name: "Server entries" });
    expect(within(serverEntries).getByText("GitHub")).toBeInTheDocument();

    // No skill list editor and no "Allow only listed skills" switch.
    expect(screen.queryByLabelText("Skills")).not.toBeInTheDocument();
    expect(screen.queryByText(/Allow only listed skills/)).not.toBeInTheDocument();

    expect(await createAndReadBody(user)).toEqual({
      name: "Interns",
      description: null,
      restrict_servers: false,
      allow_dont_ask_again: true,
      allow_secret_questions: true,
      chat_policy_override: false,
      chat_policy_enabled: false,
      chat_policy_whitelist: null,
      chat_policy_blacklist: null,
      chat_policy_refusal_message: null,
      servers: [{ mcp_server_id: "srv-gh", effect: "deny" }],
      tools: [],
    });
    await waitFor(() =>
      expect(screen.queryByRole("region", { name: "New security profile" })).not.toBeInTheDocument()
    );
  });

  it("adds a manifest tool and a free-text tool not in the manifest, then POSTs both", async () => {
    const user = await openNewProfile("Interns");
    await user.selectOptions(screen.getByLabelText("MCP tools — server"), "srv-gh");
    await user.click(screen.getByLabelText("Tool"));
    await user.click(await screen.findByText("delete_repo"));
    await user.click(screen.getByRole("button", { name: "Add tool" }));
    // The picker remounts empty after an add; type a name not in the
    // manifest (the free-text escape).
    await user.type(screen.getByLabelText("Tool"), "future_tool{Enter}");
    await user.click(screen.getByRole("button", { name: "Add tool" }));
    const toolEntries = screen.getByRole("list", { name: "Tool entries" });
    expect(within(toolEntries).getByText("GitHub · delete_repo")).toBeInTheDocument();
    expect(within(toolEntries).getByText("GitHub · future_tool")).toBeInTheDocument();
    expect(within(toolEntries).getAllByText("Not in manifest")).toHaveLength(1);

    const body = await createAndReadBody(user);
    expect(body.servers).toEqual([]);
    expect(body.tools).toEqual([
      { mcp_server_id: "srv-gh", mcp_tool: "delete_repo", effect: "deny" },
      { mcp_server_id: "srv-gh", mcp_tool: "future_tool", effect: "deny" },
    ]);
  });

  it("overrides the workspace chat policy for the profile and POSTs its blacklist", async () => {
    const user = await openNewProfile("Interns");
    // (The workspace default card above has its own "Blacklist" field.)
    expect(document.getElementById("profile-chat-blacklist")).toBeNull();
    await user.click(screen.getByLabelText("Override the workspace chat policy for this profile"));
    await user.type(
      screen.getByLabelText("Blacklist", { selector: "#profile-chat-blacklist" }),
      "salaries"
    );
    const body = await createAndReadBody(user);
    expect(body).toEqual({
      name: "Interns",
      description: null,
      restrict_servers: false,
      allow_dont_ask_again: true,
      allow_secret_questions: true,
      chat_policy_override: true,
      chat_policy_enabled: false,
      chat_policy_whitelist: null,
      chat_policy_blacklist: "salaries",
      chat_policy_refusal_message: null,
      servers: [],
      tools: [],
    });
  });
});

describe("SecurityProfilesPageInner — edit and delete", () => {
  it("edit shows the drift warnings and PATCHes the replaced lists", async () => {
    const user = userEvent.setup({ delay: null });
    route();
    renderPage();
    await screen.findByText("Contractors");
    await user.click(screen.getByRole("button", { name: "Actions for Contractors" }));
    await user.click(screen.getByRole("menuitem", { name: "Edit" }));

    const warnings = await screen.findByRole("status");
    expect(warnings).toHaveTextContent("Deny gone on GitHub");
    expect(warnings).toHaveTextContent("no effect");
    expect(screen.getByRole("button", { name: "Save profile" })).toBeDisabled();

    await user.click(screen.getByRole("button", { name: "Remove GitHub · gone" }));
    expect(screen.getByRole("button", { name: "Save profile" })).toBeEnabled();
    await act(async () => {
      await user.click(screen.getByRole("button", { name: "Save profile" }));
    });
    const [patch] = callsTo("/api/admin/security-profiles/prof-1", "PATCH");
    const body = JSON.parse((patch[1] as RequestInit).body as string);
    expect(body.tools).toEqual([
      { mcp_server_id: "srv-gh", mcp_tool: "delete_repo", effect: "deny" },
    ]);
    expect(body.servers).toEqual([{ mcp_server_id: "srv-gh", effect: "allow" }]);
    expect(body.chat_policy_blacklist).toBe("salaries");
  });

  it('shows the current Allow "don\'t ask again" value and PATCHes it when turned off', async () => {
    const user = userEvent.setup({ delay: null });
    detailOverride.current = { ...DETAIL, allow_dont_ask_again: true };
    route();
    renderPage();
    await screen.findByText("Contractors");
    await user.click(screen.getByRole("button", { name: "Actions for Contractors" }));
    await user.click(screen.getByRole("menuitem", { name: "Edit" }));
    const box = await screen.findByRole("checkbox", {
      name: /Allow "don't ask again"/,
    });
    expect(box).toBeChecked();
    expect(screen.getByText(/kept, not deleted/)).toBeInTheDocument();
    await user.click(box);
    await act(async () => {
      await user.click(screen.getByRole("button", { name: "Save profile" }));
    });
    const [patch] = callsTo("/api/admin/security-profiles/prof-1", "PATCH");
    expect(JSON.parse((patch[1] as RequestInit).body as string).allow_dont_ask_again).toBe(false);
  });

  it("an edited profile that has it off shows the box unchecked", async () => {
    const user = userEvent.setup({ delay: null });
    detailOverride.current = { ...DETAIL, allow_dont_ask_again: false };
    route();
    renderPage();
    await screen.findByText("Contractors");
    await user.click(screen.getByRole("button", { name: "Actions for Contractors" }));
    await user.click(screen.getByRole("menuitem", { name: "Edit" }));
    expect(
      await screen.findByRole("checkbox", { name: /Allow "don't ask again"/ })
    ).not.toBeChecked();
  });

  it("delete confirms with a yes/no dialog and DELETEs", async () => {
    const user = userEvent.setup({ delay: null });
    route();
    renderPage();
    await screen.findByText("Contractors");
    await user.click(screen.getByRole("button", { name: "Actions for Contractors" }));
    await user.click(screen.getByRole("menuitem", { name: "Delete" }));
    const dialog = await screen.findByRole("dialog");
    expect(dialog).toHaveTextContent("3 users are left with no profile");
    await act(async () => {
      await user.click(within(dialog).getByRole("button", { name: "Delete" }));
    });
    expect(callsTo("/api/admin/security-profiles/prof-1", "DELETE")).toHaveLength(1);
  });
});

describe("SecurityProfilesPageInner — Allow only listed", () => {
  it("turning it off with Allow entries asks first, then drops them", async () => {
    const user = userEvent.setup({ delay: null });
    route();
    renderPage();
    await screen.findByText("Contractors");
    await user.click(screen.getByRole("button", { name: "Actions for Contractors" }));
    await user.click(screen.getByRole("menuitem", { name: "Edit" }));
    const toggle = await screen.findByLabelText("Allow only listed servers", { exact: false });
    expect(toggle).toBeChecked();

    await user.click(toggle);
    const dialog = await screen.findByRole("dialog");
    expect(dialog).toHaveTextContent("The 1 Allow entry in this list will be removed");
    expect(within(dialog).queryByRole("textbox")).not.toBeInTheDocument();
    // Cancel keeps everything.
    await user.click(within(dialog).getByRole("button", { name: "Cancel" }));
    expect(toggle).toBeChecked();
    expect(screen.getByRole("list", { name: "Server entries" })).toHaveTextContent("GitHub");

    await user.click(toggle);
    await user.click(
      within(await screen.findByRole("dialog")).getByRole("button", { name: "Turn off" })
    );
    expect(toggle).not.toBeChecked();
    expect(screen.queryByRole("list", { name: "Server entries" })).not.toBeInTheDocument();
    await act(async () => {
      await user.click(screen.getByRole("button", { name: "Save profile" }));
    });
    const [patch] = callsTo("/api/admin/security-profiles/prof-1", "PATCH");
    const body = JSON.parse((patch[1] as RequestInit).body as string);
    expect(body.restrict_servers).toBe(false);
    expect(body.servers).toEqual([]);
  });

  it("an empty whitelist shows its warning", async () => {
    const user = userEvent.setup({ delay: null });
    detailOverride.current = {
      ...DETAIL,
      servers: [],
      warnings: [{ kind: "allow_list_empty", list_kind: "servers" }],
    };
    route();
    renderPage();
    await screen.findByText("Contractors");
    await user.click(screen.getByRole("button", { name: "Actions for Contractors" }));
    await user.click(screen.getByRole("menuitem", { name: "Edit" }));
    const warnings = await screen.findByRole("status");
    expect(warnings).toHaveTextContent("no MCP server is reachable");
  });
});

describe("Allow secret questions", () => {
  it("shows the current value and PATCHes it when turned off", async () => {
    const user = userEvent.setup({ delay: null });
    detailOverride.current = { ...DETAIL, allow_secret_questions: true };
    route();
    renderPage();
    await screen.findByText("Contractors");
    await user.click(screen.getByRole("button", { name: "Actions for Contractors" }));
    await user.click(screen.getByRole("menuitem", { name: "Edit" }));
    const box = await screen.findByRole("checkbox", { name: /Allow secret questions/ });
    expect(box).toBeChecked();
    await user.click(box);
    await act(async () => {
      await user.click(screen.getByRole("button", { name: "Save profile" }));
    });
    const [patch] = callsTo("/api/admin/security-profiles/prof-1", "PATCH");
    expect(JSON.parse((patch[1] as RequestInit).body as string).allow_secret_questions).toBe(false);
  });

  it("an edited profile that has it off shows the box unchecked", async () => {
    const user = userEvent.setup({ delay: null });
    detailOverride.current = { ...DETAIL, allow_secret_questions: false };
    route();
    renderPage();
    await screen.findByText("Contractors");
    await user.click(screen.getByRole("button", { name: "Actions for Contractors" }));
    await user.click(screen.getByRole("menuitem", { name: "Edit" }));
    expect(
      await screen.findByRole("checkbox", { name: /Allow secret questions/ })
    ).not.toBeChecked();
  });
});
