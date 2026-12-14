import { expect, test } from "@playwright/test";
import { adminApiClient, seedMinimalSkillDependencies } from "./fixtures/adminApi";
import { loginAsDevAdmin } from "./fixtures/login";

/**
 * The admin Groups page on the real portal.
 *
 * Seeds via REST: a persona and a local `role: "user"` account. Then drives
 * the real UI: create a group (a duplicate name shows its 409 inline), add
 * the user through the member search, attach the persona, set Show usage,
 * move the group down in the precedence order (the order survives a reload),
 * and delete it through the confirm that says what the member loses.
 *
 * Naming: `E2E ` / `e2e-` prefixes for the globalTeardown sweep (which also
 * deletes `E2E %` groups); cleanup in a `finally`, seeded from inside the `try`.
 */
test.describe("groups page", () => {
  test("create, add a member, attach a persona, reorder, delete", async ({ page }) => {
    const client = adminApiClient();
    const stamp = Date.now();
    const groupName = `E2E groups Finance ${stamp}`;
    const otherName = `E2E groups Support ${stamp}`;
    const userName = `E2E groups User ${stamp}`;
    let deps: Awaited<ReturnType<typeof seedMinimalSkillDependencies>> | undefined;
    let userId: string | null = null;
    const groupIds: string[] = [];

    try {
      deps = await seedMinimalSkillDependencies(client);
      const created = await client.admin.createUser({
        email: `e2e-groups-${stamp}@example.com`,
        display_name: userName,
        role: "user",
      });
      userId = created.user.id;
      const other = await client.admin.createGroup({ name: otherName });
      groupIds.push(other.id);

      await loginAsDevAdmin(page);
      await page.goto("/admin/groups");
      await expect(page.getByRole("heading", { name: "Groups" })).toBeVisible();

      // Create — and a name clash shows under the field.
      await page.getByRole("button", { name: "New group" }).click();
      const panel = page.getByRole("region", { name: "New group" });
      await expect(page.getByRole("dialog")).toHaveCount(0);
      await panel.getByLabel("Name").fill(otherName.toLowerCase());
      await panel.getByRole("button", { name: "Create group" }).click();
      await expect(panel.getByText(/already/i)).toBeVisible();
      await panel.getByLabel("Name").fill(groupName);
      await panel.getByRole("button", { name: "Create group" }).click();

      // The editor opens on the new group.
      const editor = page.getByRole("region", { name: `Edit ${groupName}` });
      await expect(editor).toBeVisible();
      const made = (await client.admin.listGroups()).find((g) => g.name === groupName);
      if (made) groupIds.push(made.id);

      await editor.getByLabel("Add members").fill(userName);
      await editor.getByRole("button", { name: `Add ${userName}` }).click();
      await expect(
        editor.getByRole("list", { name: `Members of ${groupName}` }).getByText(userName)
      ).toBeVisible();

      await editor.getByPlaceholder("Search personas…").click();
      await page.getByRole("option", { name: deps.persona.name }).click();
      await editor.getByRole("button", { name: "Attach" }).click();
      await expect(
        editor.getByRole("list", { name: `Personas attached to ${groupName}` })
      ).toContainText(deps.persona.name);

      // A group setting saves at once, so the box shows its new state only after the save.
      await editor.getByRole("checkbox", { name: "Tokens" }).click();
      await expect(editor.getByRole("checkbox", { name: "Tokens" })).toBeChecked();
      await editor.getByRole("button", { name: "Close" }).click();
      await expect(page.getByText("Show usage: tokens")).toBeVisible();
      await expect(page.getByText("1 member", { exact: true })).toBeVisible();

      // Reorder: the new group is last; move it up, it survives a reload.
      await page.getByRole("button", { name: `Move ${groupName} up` }).click();
      // It reached the top, so focus moves to its other button rather than to <body>.
      await expect(page.getByRole("button", { name: `Move ${groupName} down` })).toBeFocused();
      await page.reload();
      await expect(page.getByRole("table", { name: "Groups" }).getByText(groupName)).toBeVisible();
      const names = await page
        .getByRole("table", { name: "Groups" })
        .getByRole("row")
        .allTextContents();
      expect(names.findIndex((t) => t.includes(groupName))).toBeLessThan(
        names.findIndex((t) => t.includes(otherName))
      );

      // Delete: the confirm names what the member loses.
      await page.getByRole("button", { name: `Actions for ${groupName}` }).click();
      await page.getByRole("menuitem", { name: "Delete" }).click();
      const dialog = page.getByRole("dialog");
      await expect(dialog.getByText("1 member.")).toBeVisible();
      await expect(dialog.getByText(`1 loses the ${deps.persona.name} persona.`)).toBeVisible();
      await dialog.getByRole("button", { name: "Delete" }).click();
      await expect(page.getByText(groupName)).toHaveCount(0);
    } finally {
      for (const gid of groupIds) await client.admin.deleteGroup(gid).catch(() => {});
      if (userId) await client.admin.deleteUser(userId).catch(() => {});
      await deps?.cleanup();
    }
  });
  test("a member sees the group as the source on the Users page", async ({ page }) => {
    const client = adminApiClient();
    const stamp = Date.now();
    const groupName = `E2E groups Sources ${stamp}`;
    const userName = `E2E groups Member ${stamp}`;
    let userId: string | null = null;
    let groupId: string | null = null;

    try {
      const created = await client.admin.createUser({
        email: `e2e-groups-${stamp}@example.com`,
        display_name: userName,
        role: "user",
      });
      userId = created.user.id;
      const group = await client.admin.createGroup({ name: groupName });
      groupId = group.id;
      await client.admin.setGroupDebug(group.id, true);
      await client.admin.addGroupMembers(group.id, [userId]);

      await loginAsDevAdmin(page);
      await page.goto("/admin/users");
      await page.getByLabel("Search users").fill(userName);
      const row = page.getByRole("row", { name: new RegExp(userName) });
      await expect(row.getByText("Debug via group")).toBeVisible();

      await row.getByRole("button", { name: `Actions for ${userName}` }).click();
      await page.getByRole("menuitem", { name: "Advanced settings" }).click();
      await expect(page.getByText("DEBUG is on", { exact: false })).toContainText(
        `via the ${groupName} group`
      );
      await expect(page.getByRole("link", { name: groupName })).toHaveAttribute(
        "href",
        "/admin/groups"
      );
    } finally {
      if (groupId) await client.admin.deleteGroup(groupId).catch(() => {});
      if (userId) await client.admin.deleteUser(userId).catch(() => {});
    }
  });
});
