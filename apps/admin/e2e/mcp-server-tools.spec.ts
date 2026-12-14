import type { Server } from "node:http";
import http from "node:http";
import { expect, type Page, test } from "@playwright/test";
import { adminApiClient } from "./fixtures/adminApi";
import { loginAsDevAdmin } from "./fixtures/login";

/**
 * The MCP Servers page's "View tools" panel, against a real
 * backend and a native server whose manifest is really fetched from a stub
 * MCP server: the tool count in the Manifest column and the panel header,
 * each tool's classification pill (read from its MCP annotations by the
 * real backend), the input-schema disclosure, "Used by" linking to the
 * skill editor, the raw-JSON disclosure, and a Refresh Manifest from the
 * panel after the server dropped a tool a skill declares (the list shrinks
 * and the removed-tools warning names the tool and the skill).
 *
 * The stub is a bare `node:http` JSON-RPC `tools/list` server started in
 * this spec, the same way `mcp-static-credential.spec.ts` starts its own
 * (that one checks an Authorization header, this one serves a mutable tool
 * list — not the same stub, so not a shared fixture). `stubTools` is what
 * the next `tools/list` returns.
 */

const STUB_PORT = 39699;

const READ_ONLY_TOOL = {
  name: "e2e_tools_lookup_order",
  description: "Look up an order",
  inputSchema: {
    type: "object",
    properties: { order_id: { type: "string", description: "The order id" } },
    required: ["order_id"],
  },
  annotations: { readOnlyHint: true },
};
const DESTRUCTIVE_TOOL = {
  name: "e2e_tools_delete_order",
  description: "Delete an order",
  inputSchema: { type: "object" },
  annotations: { destructiveHint: true },
};
const UNANNOTATED_TOOL = {
  name: "e2e_tools_ping",
  description: "Ping the service",
  inputSchema: { type: "object" },
};
const DROPPED_TOOL = {
  name: "e2e_tools_archive_order",
  description: "Archive an order",
  inputSchema: { type: "object" },
  annotations: { readOnlyHint: false },
};

let stubTools: object[] = [];

function startStubMcpServer(): Promise<Server> {
  return new Promise((resolve) => {
    const server = http.createServer((req, res) => {
      let body = "";
      req.on("data", (chunk) => {
        body += chunk;
      });
      req.on("end", () => {
        let payload: { id?: number } = {};
        try {
          payload = JSON.parse(body);
        } catch {
          // fall through with default id
        }
        res.writeHead(200, { "Content-Type": "application/json" });
        res.end(
          JSON.stringify({ jsonrpc: "2.0", id: payload.id ?? 1, result: { tools: stubTools } })
        );
      });
    });
    server.listen(STUB_PORT, () => resolve(server));
  });
}

async function openViewTools(page: Page, displayName: string) {
  await page.getByRole("button", { name: `Actions for ${displayName}` }).click();
  await page.getByRole("menuitem", { name: "View tools" }).click();
  const panel = page.getByRole("region", { name: `Tools — ${displayName}` });
  await expect(panel).toBeVisible();
  return panel;
}

function toolRow(panel: ReturnType<Page["getByRole"]>, serverId: string, tool: string) {
  return panel.locator(`[data-agent-id="mcp-tool-${serverId}-${tool}"]`);
}

test.describe("View tools on the MCP Servers page", () => {
  let stub: Server;

  test.beforeAll(async () => {
    stub = await startStubMcpServer();
  });

  test.afterAll(async () => {
    await new Promise<void>((resolve) => stub.close(() => resolve()));
  });

  test("a native server's tools: count, pills, schema, Used by, raw JSON, refresh after a removal", async ({
    page,
  }) => {
    stubTools = [READ_ONLY_TOOL, DESTRUCTIVE_TOOL, UNANNOTATED_TOOL, DROPPED_TOOL];
    const client = adminApiClient();
    const stamp = Date.now();
    const displayName = `E2E mcp-server-tools Native ${stamp}`;
    let serverId: string | undefined;
    let skillId: string | undefined;
    try {
      const server = await client.admin.createMcpServer({
        display_name: displayName,
        base_url: `http://localhost:${STUB_PORT}`,
      });
      serverId = server.id;
      await client.admin.refreshManifest(server.id);

      await loginAsDevAdmin(page);
      await page.goto("/admin/tools/mcp-servers");
      const row = page.locator(`[data-agent-id="${server.id}"]`);
      await expect(row).toContainText(/4 tools · /);

      // 1. The panel: count, the three classifications, the schema disclosure.
      let panel = await openViewTools(page, displayName);
      await expect(panel.getByText("4 tools", { exact: true })).toBeVisible();
      await expect(panel.getByText(/^Last refreshed /)).toBeVisible();
      const readOnly = toolRow(panel, server.id, READ_ONLY_TOOL.name);
      await expect(readOnly).toContainText("Read-only");
      await expect(readOnly).toContainText("Look up an order");
      await expect(toolRow(panel, server.id, DESTRUCTIVE_TOOL.name)).toContainText("Mutating");
      await expect(toolRow(panel, server.id, UNANNOTATED_TOOL.name)).toContainText("Unclassified");
      await expect(toolRow(panel, server.id, UNANNOTATED_TOOL.name)).toContainText("Used by—");

      const schemaToggle = readOnly.getByRole("button", { name: "Input schema" });
      await expect(schemaToggle).toHaveAttribute("aria-expanded", "false");
      await expect(readOnly.locator("pre")).toHaveCount(0);
      await schemaToggle.click();
      await expect(schemaToggle).toHaveAttribute("aria-expanded", "true");
      await expect(readOnly.locator("pre")).toContainText('"order_id"');

      // 3. Raw JSON: closed by default, opened it shows the stored manifest.
      const rawToggle = panel.getByRole("button", { name: "View raw JSON" });
      await expect(rawToggle).toHaveAttribute("aria-expanded", "false");
      await expect(panel.locator(`[data-agent-id="raw-manifest-${server.id}"]`)).toHaveCount(0);
      await rawToggle.click();
      const raw = panel.locator(`[data-agent-id="raw-manifest-${server.id}"]`);
      await expect(raw).toContainText(`"name": "${DESTRUCTIVE_TOOL.name}"`);
      await expect(raw).toContainText('"destructiveHint": true');

      // 2. Used by: a shared skill declaring a tool is named, and links to its editor.
      const skillName = `E2E mcp-server-tools Skill ${stamp}`;
      const skill = await client.admin.createSkill({
        display_name: skillName,
        tools: [{ mcp_server_id: server.id, mcp_tool: DROPPED_TOOL.name }],
      });
      skillId = skill.id;
      await panel.getByRole("button", { name: "Close" }).click();
      panel = await openViewTools(page, displayName);
      const dropped = toolRow(panel, server.id, DROPPED_TOOL.name);
      await expect(dropped.getByRole("link", { name: skillName })).toBeVisible();

      // 4. The server drops the declared tool; Refresh Manifest from the panel.
      stubTools = [READ_ONLY_TOOL, DESTRUCTIVE_TOOL, UNANNOTATED_TOOL];
      await panel.getByRole("button", { name: "Refresh Manifest" }).click();
      await expect(dropped).toHaveCount(0);
      await expect(panel.getByText("3 tools", { exact: true })).toBeVisible();
      const warning = page.locator(`[data-agent-id="removed-tools-warning-${server.id}"]`);
      await expect(warning).toContainText("The refresh removed 1 tool that is still in use");
      await expect(warning).toContainText(`${DROPPED_TOOL.name}: used by skill ${skillName}`);
      await expect(row).toContainText("Refreshed just now");

      // Put the tool back, then follow the Used-by link to the skill editor.
      stubTools = [READ_ONLY_TOOL, DESTRUCTIVE_TOOL, UNANNOTATED_TOOL, DROPPED_TOOL];
      await panel.getByRole("button", { name: "Refresh Manifest" }).click();
      await expect(toolRow(panel, server.id, DROPPED_TOOL.name)).toBeVisible();
      await toolRow(panel, server.id, DROPPED_TOOL.name)
        .getByRole("link", { name: skillName })
        .click();
      await expect(page).toHaveURL(new RegExp(`/admin/automations/skills\\?skill=${skill.id}$`));
      await expect(page.getByLabel("Display name")).toHaveValue(skillName);
    } finally {
      if (skillId) await client.admin.deleteSkill(skillId).catch(() => {});
      if (serverId) await client.admin.deleteMcpServer(serverId).catch(() => {});
    }
  });

  test("a wrapper row offers View tools and lists its operations", async ({ page }) => {
    const client = adminApiClient();
    const stamp = Date.now();
    const displayName = `E2E mcp-server-tools Wrapper ${stamp}`;
    let wrapperId: string | undefined;
    try {
      // Shape from fixtures/adminApi.ts's seedContrastWalkFixtures.
      const wrapper = await client.admin.createWrapper({
        display_name: displayName,
        transport: "http",
        base_config: { base_url: "https://example.invalid" },
        token_injection: {
          type: "header",
          name: "Authorization",
          value_template: "Bearer {token}",
        },
        operations: [
          {
            name: "e2e_tools_get_status",
            description: "Get the status",
            method: "GET",
            path: "/status",
            parameters: [],
            response_shape: null,
            enabled: true,
          },
        ],
      });
      wrapperId = wrapper.id;

      await loginAsDevAdmin(page);
      await page.goto("/admin/tools/mcp-servers");
      const panel = await openViewTools(page, displayName);
      await expect(panel.getByText("1 tool", { exact: true })).toBeVisible();
      const op = toolRow(panel, wrapper.mcp_server_id, "e2e_tools_get_status");
      await expect(op).toContainText("Read-only");
      await expect(panel.getByRole("button", { name: "Refresh Manifest" })).toHaveCount(0);
    } finally {
      if (wrapperId) await client.admin.deleteWrapper(wrapperId).catch(() => {});
    }
  });
});
