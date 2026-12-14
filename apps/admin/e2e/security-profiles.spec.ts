import { expect, test } from "@playwright/test";
import { adminApiClient, seedMinimalSkillDependencies } from "./fixtures/adminApi";
import { loginAsDevAdmin } from "./fixtures/login";

/**
 * Security profiles on the real admin portal.
 *
 * Seeds via REST: a local MCP server whose declared manifest has two tools,
 * a persona (from a skill group) offering one skill that declares both, a
 * local `role: "user"` account connected to the persona. Then drives the
 * real UI:
 *
 *   1. /admin/security-profiles shows the workspace default chat policy at
 *      the top; "New profile" opens an inline panel (no dialog); the tool
 *      list editor picks the server, then `delete_notes` from its manifest;
 *      Create adds the row ("1 tool").
 *   2. /admin/users: the user's row menu -> "Security profile" -> an inline
 *      band -> pick the profile -> Save: the row shows the profile, with no
 *      warning (the profile only denies a tool).
 *   3. The profile gains a deny entry for a tool the server does not offer
 *      (an inert entry): the users list now shows a warning pill whose
 *      tooltip names the tool and the server. (Profiles restrict servers
 *      and tools only — the skill list went with migration 0109.)
 *
 * Naming: `E2E ` / `e2e-` prefixes for the globalTeardown sweep (which also
 * deletes `E2E %` security profiles — un-assigning their users); cleanup in
 * a `finally`, seeded from inside the `try`.
 */
test.describe("security profiles page, assignment and the users-list warning", () => {
  test("create a profile denying one tool, assign it, then see the drift warning", async ({
    page,
  }) => {
    const client = adminApiClient();
    const stamp = Date.now();
    const profileName = `E2E security-profiles Contractors ${stamp}`;
    const userName = `E2E security-profiles User ${stamp}`;
    let deps: Awaited<ReturnType<typeof seedMinimalSkillDependencies>> | undefined;
    let localServerId: string | null = null;
    let skillId: string | null = null;
    let userId: string | null = null;
    let profileId: string | null = null;

    try {
      deps = await seedMinimalSkillDependencies(client);
      const local = await client.admin.createLocalMcpServer({
        display_name: `E2E security-profiles Notes ${stamp}`,
        command: "true",
        args: [],
        declared_manifest: {
          tools: [
            { name: "read_notes", description: "Read notes", inputSchema: { type: "object" } },
            { name: "delete_notes", description: "Delete notes", inputSchema: { type: "object" } },
          ],
        },
      });
      localServerId = local.id;
      const skill = await client.admin.createSkill({
        display_name: `E2E security-profiles Notes Skill ${stamp}`,
        persona_id: deps.persona.id,
        tools: [
          { mcp_server_id: local.mcp_server_id, mcp_tool: "read_notes", mutating: false },
          { mcp_server_id: local.mcp_server_id, mcp_tool: "delete_notes", mutating: true },
        ],
      });
      skillId = skill.id;
      const persona = deps.persona;
      const created = await client.admin.createUser({
        email: `e2e-security-profiles-${stamp}@example.com`,
        display_name: userName,
        role: "user",
      });
      userId = created.user.id;
      await client.admin.connectUserPersona(userId, persona.id);

      // ---- 1. create the profile on the Security profiles page ----
      await loginAsDevAdmin(page);
      await page.goto("/admin/security-profiles");
      await expect(page.getByRole("heading", { name: "Workspace default" })).toBeVisible();
      await page.getByRole("button", { name: "New profile" }).click();
      const panel = page.getByRole("region", { name: "New security profile" });
      await expect(panel).toBeVisible();
      await expect(page.getByRole("dialog")).toHaveCount(0);
      await panel.getByLabel("Name").fill(profileName);
      await panel
        .getByLabel("MCP tools — server")
        .selectOption({ label: `E2E security-profiles Notes ${stamp}` });
      const toolPicker = panel.getByRole("combobox", { name: "Tool", exact: true });
      await toolPicker.click();
      await panel.getByRole("option", { name: "delete_notes" }).click();
      await panel.getByRole("button", { name: "Add tool" }).click();
      const toolEntries = panel.getByRole("list", { name: "Tool entries" });
      await expect(
        toolEntries.getByText(`E2E security-profiles Notes ${stamp} · delete_notes`)
      ).toBeVisible();
      await panel.getByRole("button", { name: "Create profile" }).click();
      await expect(panel).toHaveCount(0);

      const profile = (await client.admin.listSecurityProfiles()).find(
        (p) => p.name === profileName
      );
      expect(profile, "the profile the UI created").toBeDefined();
      profileId = profile?.id ?? null;
      const detail = await client.admin.getSecurityProfile(profileId as string);
      expect(detail.tools).toEqual([
        expect.objectContaining({ mcp_tool: "delete_notes", effect: "deny", in_manifest: true }),
      ]);
      const profileRow = page.locator(`[data-agent-id="${profileId}"]`).first();
      await expect(profileRow.getByText("1 tool")).toBeVisible();

      // ---- 2. assign it on the Users page ----
      await page.goto("/admin/users");
      // Narrow the list to this user — it sorts by name, so it may be off
      // page 1 (the old `?created=<id>` deep link is gone).
      await page.getByLabel("Search users").fill(userName);
      const row = page.locator(`[data-agent-id="${userId}"]`).first();
      await expect(row).toBeVisible();
      await row.getByRole("button", { name: `Actions for ${userName}` }).click();
      await page.locator(`[data-agent-id="user-security-profile-${userId}"]`).first().click();
      await page.getByLabel("Security profile").first().selectOption({ label: profileName });
      await page.getByRole("button", { name: "Save" }).click();
      const cell = page.locator(`[data-agent-id="user-profile-${userId}"]`).first();
      await expect(cell.getByText(profileName)).toBeVisible();
      await expect(page.locator(`[data-agent-id="user-profile-warnings-${userId}"]`)).toHaveCount(
        0
      );
      expect((await client.admin.getUser(userId)).security_profile_id).toBe(profileId);

      // ---- 3. a deny entry the server no longer offers -> the warning ----
      await client.admin.patchSecurityProfile(profileId as string, {
        tools: [
          { mcp_server_id: local.mcp_server_id, mcp_tool: "delete_notes", effect: "deny" },
          { mcp_server_id: local.mcp_server_id, mcp_tool: "shred_notes", effect: "deny" },
        ],
      });
      await page.reload();
      await page.getByLabel("Search users").fill(userName);
      const pill = page.locator(`[data-agent-id="user-profile-warnings-${userId}"]`).first();
      await expect(pill).toBeVisible();
      await pill.hover();
      const tooltip = page.getByRole("tooltip");
      await expect(tooltip).toContainText("shred_notes");
      await expect(tooltip).toContainText(`E2E security-profiles Notes ${stamp}`);
    } finally {
      if (profileId) await client.admin.deleteSecurityProfile(profileId).catch(() => {});
      if (userId) await client.admin.deleteUser(userId).catch(() => {});
      if (skillId) await client.admin.deleteSkill(skillId).catch(() => {});
      if (localServerId) await client.admin.deleteLocalMcpServer(localServerId).catch(() => {});
      await deps?.cleanup();
    }
  });
});
