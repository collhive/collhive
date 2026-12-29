/**
 * Sociable tests for "Update available".
 *
 * Cluster: DefinitionUpdateNote -> DefinitionChangeList / Btn -> useClient (real) -> the
 * api-client -> fetch (seam). External seams mocked: fetch.
 *
 * Behaviour verified:
 *   1. The note names the version and the source and downloads nothing until Review update.
 *   2. The review shows the code diff, the package differences and the settings.
 *   3. A service: "Create draft from vX" saves the draft, says it is unpublished, and lists the
 *      live settings not applied, each with its own Apply button.
 *   4. A workspace: Apply update is one call.
 *   5. A refusal shows inline and nothing is reported as done.
 */
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AuthProvider } from "@/lib/auth";
import { DefinitionUpdateNote } from "./DefinitionUpdateNote";

const fetchStub = vi.hoisted(() => {
  const stub = vi.fn();
  vi.stubGlobal("fetch", stub);
  return stub;
});
vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: vi.fn() }),
  usePathname: () => "/admin/tools/services/s1",
}));
process.env.NEXT_PUBLIC_API_URL = "http://localhost:8000";

function json(data: unknown, status = 200): Response {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

const UPDATE = { version: "1.1.0", source_id: "src-1", source_name: "Acme mirror" };
const SETTING_NET = {
  field: "network_allowlist",
  label: "Network allowlist",
  before: "files.example.com:445",
  after: "files.example.com:445, files2.example.com:445",
};
const SETTING_TIMEOUT = {
  field: "call_timeout_seconds",
  label: "Call timeout",
  before: "60",
  after: "90",
};
const SERVICE_PREVIEW = {
  kind: "service",
  server_id: "s1",
  source_id: "src-1",
  source_name: "Acme mirror",
  definition_id: "smb-share",
  current_version: "1.0.0",
  new_version: "1.1.0",
  code_diff: { text: "--- current draft\n+++ version 1.1.0\n+# smb v1.1.0", truncated: false },
  code_changed: true,
  package_changes: [
    {
      field: "pip_packages",
      label: "Python packages",
      before: "smbprotocol",
      after: "smbprotocol, pyspnego",
    },
  ],
  setting_changes: [SETTING_NET, SETTING_TIMEOUT],
  workspace_changes: [],
  secrets_missing: ["SMB_DOMAIN"],
};

let routes: Record<string, (init: RequestInit) => Response>;
function bodies(path: string): unknown[] {
  return fetchStub.mock.calls
    .filter(([url]) => String(url).endsWith(path))
    .map(([, init]) => (init?.body ? JSON.parse(init.body as string) : undefined));
}

beforeEach(() => {
  fetchStub.mockReset();
  routes = {};
  fetchStub.mockImplementation(async (url: string, init: RequestInit = {}) => {
    const key = `${init.method ?? "GET"} ${String(url).replace("http://localhost:8000", "")}`;
    const handler = routes[key];
    if (!handler) throw new Error(`unrouted ${key}`);
    return handler(init);
  });
});

function renderNote(kind: "service" | "workspace", onChanged = vi.fn()) {
  localStorage.setItem("collhive_token", "test-token");
  render(
    <AuthProvider>
      <DefinitionUpdateNote kind={kind} serverId="s1" update={UPDATE} onChanged={onChanged} />
    </AuthProvider>
  );
  return onChanged;
}

describe("Update available", () => {
  it("names the version and source and fetches nothing until Review update", async () => {
    renderNote("service");
    const note = screen.getByTestId("definition-update-note");
    expect(note).toHaveTextContent("Update available: v1.1.0");
    expect(note).toHaveTextContent("from Acme mirror");
    expect(fetchStub).not.toHaveBeenCalled();
  });

  it("reviews the code diff, packages and settings of a service", async () => {
    routes["GET /api/admin/tools/services/s1/update-preview?version=1.1.0"] = () =>
      json(SERVICE_PREVIEW);
    const user = userEvent.setup();
    renderNote("service");
    await user.click(screen.getByRole("button", { name: "Review update" }));
    const review = await screen.findByTestId("definition-update-review");
    expect(within(review).getByTestId("update-code-diff")).toHaveTextContent("+# smb v1.1.0");
    expect(within(review).getByTestId("changes-Packages")).toHaveTextContent("pyspnego");
    const settings = within(review).getByTestId("changes-Settings (applied only when you ask)");
    expect(settings).toHaveTextContent("Network allowlist");
    expect(settings).toHaveTextContent("Call timeout");
    expect(review).toHaveTextContent("SMB_DOMAIN");
    expect(screen.getByRole("button", { name: "Create draft from v1.1.0" })).toBeInTheDocument();
  });

  it("lists a daemons change under its own heading, not under Packages", async () => {
    routes["GET /api/admin/tools/services/s1/update-preview?version=1.1.0"] = () =>
      json({
        ...SERVICE_PREVIEW,
        package_changes: [
          ...SERVICE_PREVIEW.package_changes,
          { field: "daemons", label: "Daemons", before: "none", after: "web: run.sh" },
        ],
      });
    const user = userEvent.setup();
    renderNote("service");
    await user.click(screen.getByRole("button", { name: "Review update" }));
    const review = await screen.findByTestId("definition-update-review");
    const packages = within(review).getByTestId("changes-Packages");
    expect(packages).toHaveTextContent("pyspnego");
    expect(packages).not.toHaveTextContent("web: run.sh");
    const daemons = within(review).getByTestId("changes-Daemons");
    expect(daemons).toHaveTextContent("web: run.sh");
    expect(review).toHaveTextContent("Daemons are saved in the draft with the code");
  });

  it("creates the draft, says it is unpublished, and applies each remaining setting on its own", async () => {
    routes["GET /api/admin/tools/services/s1/update-preview?version=1.1.0"] = () =>
      json(SERVICE_PREVIEW);
    routes["POST /api/admin/tools/services/s1/update"] = () =>
      json({
        kind: "service",
        server_id: "s1",
        version: "1.1.0",
        revision_id: "r2",
        setting_changes: [SETTING_NET, SETTING_TIMEOUT],
      });
    routes["POST /api/admin/tools/services/s1/update/settings"] = () =>
      json({ server_id: "s1", applied: ["call_timeout_seconds"], setting_changes: [SETTING_NET] });
    const user = userEvent.setup();
    const onChanged = renderNote("service");
    await user.click(screen.getByRole("button", { name: "Review update" }));
    await user.click(await screen.findByRole("button", { name: "Create draft from v1.1.0" }));

    expect(await screen.findByRole("status")).toHaveTextContent(/Draft created from 1.1.0/);
    expect(screen.getByRole("status")).toHaveTextContent(/publish it under Versions/);
    expect(bodies("/services/s1/update")[0]).toEqual({ version: "1.1.0" });
    expect(onChanged).toHaveBeenCalled();
    const left = screen.getByTestId("changes-Settings not applied");
    expect(left).toHaveTextContent("Network allowlist");
    expect(bodies("/update/settings")).toHaveLength(0); // never applied by itself

    await user.click(within(left).getByRole("button", { name: "Apply call timeout" }));
    await waitFor(() =>
      expect(screen.getByTestId("changes-Settings not applied")).not.toHaveTextContent(
        "Call timeout"
      )
    );
    expect(bodies("/update/settings")[0]).toEqual({
      version: "1.1.0",
      fields: ["call_timeout_seconds"],
    });
  });

  it("applies a workspace update in one call", async () => {
    routes["GET /api/admin/tools/environments/s1/update-preview?version=1.1.0"] = () =>
      json({
        ...SERVICE_PREVIEW,
        kind: "workspace",
        code_diff: null,
        code_changed: false,
        setting_changes: [],
        secrets_missing: [],
        workspace_changes: [
          { field: "max_instances", label: "Most sandboxes at once", before: "3", after: "5" },
        ],
      });
    routes["POST /api/admin/tools/environments/s1/update"] = () =>
      json({ kind: "workspace", server_id: "s1", version: "1.1.0", setting_changes: [] });
    const user = userEvent.setup();
    const onChanged = renderNote("workspace");
    await user.click(screen.getByRole("button", { name: "Review update" }));
    expect(await screen.findByTestId("changes-Workspace")).toHaveTextContent("Most sandboxes");
    await user.click(screen.getByRole("button", { name: "Apply update" }));
    expect(await screen.findByRole("status")).toHaveTextContent("Updated to 1.1.0.");
    expect(onChanged).toHaveBeenCalled();
  });

  it("says a workspace update kept the site list and what the new version suggests", async () => {
    routes["GET /api/admin/tools/environments/s1/update-preview?version=1.1.0"] = () =>
      json({
        ...SERVICE_PREVIEW,
        kind: "workspace",
        code_diff: null,
        code_changed: false,
        setting_changes: [],
        secrets_missing: [],
        workspace_changes: [],
        suggested_network_allowlist: ["portal.example.com", "*.cdn.example.com"],
      });
    routes["POST /api/admin/tools/environments/s1/update"] = () =>
      json({
        kind: "workspace",
        server_id: "s1",
        version: "1.1.0",
        setting_changes: [],
        suggested_network_allowlist: ["portal.example.com", "*.cdn.example.com"],
      });
    const user = userEvent.setup();
    renderNote("workspace");
    await user.click(screen.getByRole("button", { name: "Review update" }));
    expect(await screen.findByTestId("suggested-sites")).toHaveTextContent(
      "suggests limiting internet access to portal.example.com, *.cdn.example.com. Updating keeps your own site list"
    );
    await user.click(screen.getByRole("button", { name: "Apply update" }));
    expect(await screen.findByRole("status")).toHaveTextContent(
      "Your site list was kept; this version suggests: portal.example.com, *.cdn.example.com."
    );
  });

  it("shows a refusal and does not report success", async () => {
    routes["GET /api/admin/tools/services/s1/update-preview?version=1.1.0"] = () =>
      json(
        {
          detail: {
            code: "file_hash_mismatch",
            field: "service.py",
            message: "service.py does not match the checksum the catalogue lists; refused.",
          },
        },
        422
      );
    const user = userEvent.setup();
    const onChanged = renderNote("service");
    await user.click(screen.getByRole("button", { name: "Review update" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(/does not match the checksum/);
    expect(screen.queryByRole("status")).not.toBeInTheDocument();
    expect(onChanged).not.toHaveBeenCalled();
  });
});
