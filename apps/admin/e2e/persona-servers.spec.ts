import { expect, type Page, test } from "@playwright/test";
import { adminApiClient, seedMinimalSkillDependencies } from "./fixtures/adminApi";
import { loginAsDevAdmin } from "./fixtures/login";

/**
 * A persona attaches an MCP server, end
 * to end against the real backend: from the persona's "Servers & tools"
 * panel, attach a server (all tools, following its manifest), narrow it to
 * two chosen tools, see the persona under a tool's "Used by" (and the
 * server row's "Attached to 1 persona") on the MCP Servers page, then
 * detach.
 *
 * The server is a `local` one: its tools come from the admin-declared
 * manifest (`backend/mcp_client/tool_resolver.py`'s LOCAL branch), so no live MCP
 * process or stub is needed. `E2E ` prefix on every display name (the
 * globalTeardown sweep relies on it); cleanup runs in a `finally`.
 */

const TOOLS = ["e2e_servers_alpha", "e2e_servers_beta", "e2e_servers_gamma"];

async function openServersPanel(page: Page, personaId: string, personaName: string) {
  await page.getByRole("button", { name: `Actions for ${personaName}` }).click();
  await page.locator(`[data-agent-id="persona-servers-${personaId}"]`).click();
  await expect(page.getByText(`Servers & tools for ${personaName}`)).toBeVisible();
}

test.describe("persona Servers & tools", () => {
  test("attach all tools, narrow to two, see it under Used by, detach", async ({ page }) => {
    const client = adminApiClient();
    let deps: Awaited<ReturnType<typeof seedMinimalSkillDependencies>> | undefined;
    let localId: string | undefined;
    try {
      deps = await seedMinimalSkillDependencies(client);
      const stamp = Date.now();
      const local = await client.admin.createLocalMcpServer({
        display_name: `E2E persona-servers Local ${stamp}`,
        command: "true",
        args: [],
        env: null,
        declared_manifest: {
          tools: TOOLS.map((name) => ({ name, inputSchema: { type: "object" } })),
        },
        enabled: true,
      });
      localId = local.id;
      const serverId = local.mcp_server_id;
      const persona = deps.persona;

      await loginAsDevAdmin(page);
      await page.goto(`/admin/personas?persona=${persona.id}`);
      const personaRow = page.locator(`[data-agent-id="${persona.id}"]`);
      await expect(personaRow).toBeVisible();
      await expect(page.locator(`[data-agent-id="persona-server-count-${persona.id}"]`)).toHaveText(
        "no servers"
      );

      // 1. Attach — every tool, following the manifest.
      await openServersPanel(page, persona.id, persona.name);
      const serverRow = page.locator(`[data-agent-id="attachable-server-row-${serverId}"]`);
      await serverRow.locator(`[data-agent-id="btn-attach-server-${serverId}"]`).click();
      await expect(serverRow).toContainText(
        "All tools — follows the server's manifest (all 3 tools)"
      );
      await expect(page.locator(`[data-agent-id="persona-server-count-${persona.id}"]`)).toHaveText(
        "1 server"
      );
      expect((await client.admin.listPersonaServers(persona.id))[0].tool_names).toBeNull();

      await expect(page.getByTestId(`server-follows-badge-${serverId}`)).toBeVisible();

      // 2. Narrow to two chosen tools. A following attachment opens with the
      //    "Follow the server" switch ON; switching it OFF saves nothing.
      await serverRow.locator(`[data-agent-id="btn-choose-tools-${serverId}"]`).click();
      const followSwitch = page.locator(`[data-agent-id="switch-follow-server-${serverId}"]`);
      await expect(followSwitch).toHaveAttribute("aria-checked", "true");
      await followSwitch.click();
      await expect(followSwitch).toHaveAttribute("aria-checked", "false");
      expect((await client.admin.listPersonaServers(persona.id))[0].tool_names).toBeNull();
      await page.locator(`[data-agent-id="server-tool-${serverId}-${TOOLS[2]}"]`).uncheck();
      await page.locator(`[data-agent-id="btn-save-tools-${serverId}"]`).click();
      await expect(serverRow).toContainText("2 of 3 tools");
      expect((await client.admin.listPersonaServers(persona.id))[0].tool_names).toEqual([
        TOOLS[0],
        TOOLS[1],
      ]);

      // 2b. Back to following: switch ON, Save stores null; then OFF, Save
      //     stores an explicit array again.
      await serverRow.locator(`[data-agent-id="btn-choose-tools-${serverId}"]`).click();
      await expect(followSwitch).toHaveAttribute("aria-checked", "false");
      await followSwitch.click();
      await page.locator(`[data-agent-id="btn-save-tools-${serverId}"]`).click();
      await expect(serverRow).toContainText("All tools — follows the server's manifest");
      expect((await client.admin.listPersonaServers(persona.id))[0].tool_names).toBeNull();
      await serverRow.locator(`[data-agent-id="btn-choose-tools-${serverId}"]`).click();
      await followSwitch.click();
      await page.locator(`[data-agent-id="btn-save-tools-${serverId}"]`).click();
      await expect(serverRow).toContainText("3 of 3 tools");
      expect((await client.admin.listPersonaServers(persona.id))[0].tool_names).toEqual(TOOLS);
      // Re-narrow to the two for the Used-by checks below.
      await serverRow.locator(`[data-agent-id="btn-choose-tools-${serverId}"]`).click();
      await page.locator(`[data-agent-id="server-tool-${serverId}-${TOOLS[2]}"]`).uncheck();
      await page.locator(`[data-agent-id="btn-save-tools-${serverId}"]`).click();
      await expect(serverRow).toContainText("2 of 3 tools");

      // 3. The MCP Servers page: the row's persona count, and the persona
      //    under each attached tool's "Used by" — not under the third.
      await page.goto("/admin/tools/mcp-servers");
      const mcpRow = page.locator(`[data-agent-id="${serverId}"]`);
      await expect(mcpRow).toContainText("Attached to 1 persona");
      await page.getByRole("button", { name: `Actions for ${local.display_name}` }).click();
      await page.getByRole("menuitem", { name: "View tools" }).click();
      const panel = page.getByRole("region", { name: `Tools — ${local.display_name}` });
      const alpha = panel.locator(`[data-agent-id="mcp-tool-${serverId}-${TOOLS[0]}"]`);
      await expect(alpha.getByRole("link", { name: persona.name })).toHaveAttribute(
        "href",
        `/admin/personas?persona=${persona.id}`
      );
      await expect(
        panel.locator(`[data-agent-id="mcp-tool-${serverId}-${TOOLS[2]}"]`)
      ).toContainText("Used by—");

      // 4. Detach.
      await page.goto(`/admin/personas?persona=${persona.id}`);
      await openServersPanel(page, persona.id, persona.name);
      await serverRow.locator(`[data-agent-id="btn-detach-server-${serverId}"]`).click();
      await expect(
        serverRow.locator(`[data-agent-id="btn-attach-server-${serverId}"]`)
      ).toBeVisible();
      await expect(page.locator(`[data-agent-id="persona-server-count-${persona.id}"]`)).toHaveText(
        "no servers"
      );
      expect(await client.admin.listPersonaServers(persona.id)).toEqual([]);
    } finally {
      if (localId) await client.admin.deleteLocalMcpServer(localId).catch(() => {});
      await deps?.cleanup();
    }
  });
});
