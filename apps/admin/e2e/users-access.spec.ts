import { expect, test } from "@playwright/test";
import { adminApiClient } from "./fixtures/adminApi";
import { psql } from "./fixtures/db";
import { loginAsDevAdmin } from "./fixtures/login";

/** Removes a user this spec promoted to admin, bypassing the last-admin
 * guard a REST delete would hit when it is the only admin able to sign in
 * (the same escape hatch `last-admin-guard.spec.ts` uses). */
function deleteUserDirectly(userId: string): void {
  psql(`DELETE FROM user_setup_tokens WHERE user_id = '${userId}';`);
  psql(`DELETE FROM web_sessions WHERE user_id = '${userId}';`);
  psql(`DELETE FROM users WHERE id = '${userId}';`);
}

/**
 * Users without form modals: the `/admin/users/new` route
 * page and the inline bands that replaced `CreateUserModal`/
 * `ChangeRoleModal`/`SetupLinkModal`, through the real backend + real
 * admin portal (not mocked fetch — see docs/claude-roles/CLAUDE-CODER.md's
 * "e2e (admin portal)"). `admin-users.spec.ts` already covers the
 * create -> setup-link -> sign-in -> deactivate chain end to end; this
 * spec covers the surfaces that one doesn't: change role and reset
 * credential's reveal band. (The Access page's role create/edit/delete and
 * its roles rail went with the page; the role is the fixed
 * admin|user enum now, see `fixed-role.spec.ts`.)
 */

test.describe("Users: change role is an InlineEditorBand, not a dialog", () => {
  test("the kebab's Change role opens a band under the row; Save updates it, Cancel discards it", async ({
    page,
  }) => {
    const client = adminApiClient();
    const email = `e2e-users-access-changerole-${Date.now()}@example.com`;
    let userId: string | null = null;

    try {
      const created = await client.admin.createUser({
        email,
        // Deliberately NOT containing the substring "Change role" — the
        // row's kebab trigger's own accessible name is "Actions for
        // {display_name}", and Playwright's getByLabel/getByText match
        // substrings by default, so a display name containing that
        // phrase collides with the Change-role SELECT's own label.
        display_name: "E2E Users Role Test Subject",
        role: "user",
      });
      userId = created.user.id;

      await loginAsDevAdmin(page);
      await page.goto("/admin/users");
      const row = page.locator(`[data-agent-id="${userId}"]`);
      await expect(row).toBeVisible();

      // Cancel discards without writing.
      await row.getByRole("button").last().click();
      await page.locator(`[data-agent-id="user-change-role-${userId}"]`).click();
      const select = page.getByLabel("Change role", { exact: true });
      await expect(select).toBeVisible();
      await expect(page.getByRole("dialog")).toHaveCount(0);
      await expect(page.getByRole("button", { name: "Save" })).toBeDisabled();
      await page.getByRole("button", { name: "Cancel" }).click();
      await expect(select).toHaveCount(0);
      await expect(row.getByText("User", { exact: true })).toBeVisible();

      // Save actually changes the role.
      await row.getByRole("button").last().click();
      await page.locator(`[data-agent-id="user-change-role-${userId}"]`).click();
      await page.getByLabel("Change role", { exact: true }).selectOption({ label: "Admin" });
      await expect(page.getByRole("button", { name: "Save" })).toBeEnabled();
      await page.getByRole("button", { name: "Save" }).click();

      await expect(row.getByText("Admin", { exact: true })).toBeVisible();
    } finally {
      // The user ends as an admin; if no other admin can sign in, the
      // guarded delete refuses it — remove it directly.
      if (userId) deleteUserDirectly(userId);
    }
  });
});

test.describe("the one-time setup link survives pagination", () => {
  test("creating the 55th user (alphabetically off page 1) still shows the reveal band, via the pinned row; a second create pins the second user; Done unpins", async ({
    page,
  }) => {
    const client = adminApiClient();
    const seededIds: string[] = [];
    let targetUserId: string | null = null;
    let secondUserId: string | null = null;

    try {
      // 54 users sorting BEFORE the target alphabetically (display_name
      // is list_users' own primary sort key) — PAGE_SIZE is 50, so the
      // target (below) is guaranteed off page 1.
      for (let i = 0; i < 54; i++) {
        const seeded = await client.admin.createUser({
          email: `e2e-users-access-m1-filler-${i}-${Date.now()}@example.com`,
          display_name: `AAA Filler ${String(i).padStart(3, "0")}`,
          role: "user",
        });
        seededIds.push(seeded.user.id);
      }

      await loginAsDevAdmin(page);
      await page.goto("/admin/users/new");
      const targetEmail = `e2e-users-access-m1-target-${Date.now()}@example.com`;
      await page.getByLabel("Email").fill(targetEmail);
      // Sorts LAST among 55 users — would be on page 2, not page 1.
      await page.getByLabel("Display name").fill("ZZZ Target User");
      await page.getByLabel("Role", { exact: true }).selectOption({ label: "User" });
      await page.getByRole("button", { name: "Create user" }).click();

      // A plain /admin/users — the sessionStorage handoff is
      // the only carrier of the new user's id, never the URL.
      await expect(page).toHaveURL(/\/admin\/users$/);

      const created = await client.admin.listUsers({ search: targetEmail });
      targetUserId = created.items[0]?.id ?? null;
      expect(targetUserId).toBeTruthy();

      // The pinned row shows the reveal band regardless of the main
      // table's own page/filters — the target is NOT on the (default,
      // unfiltered) page 1 of the main list.
      const pinned = page.locator('[data-agent-id="users-pinned-created-row"]');
      await expect(pinned).toBeVisible();
      const revealBand = pinned.getByRole("region", { name: "Setup link" });
      await expect(revealBand).toBeVisible();
      const setupLink = await revealBand.getByRole("textbox").first().inputValue();
      expect(setupLink).toContain("/setup/");

      // Confirm the target genuinely is NOT among the main table's own
      // (unpinned) page-1 rows — proving the pinned fetch, not luck, is
      // what made the band visible.
      const mainTableTarget = page
        .locator('[aria-label="Users"] tbody')
        .getByText("ZZZ Target User");
      await expect(mainTableTarget).toHaveCount(0);

      // Done clears the band AND the pin, and the URL stays
      // a plain /admin/users.
      await revealBand.getByRole("button", { name: "Done" }).click();
      await expect(pinned).toHaveCount(0);
      await expect(page.getByRole("region", { name: "Setup link" })).toHaveCount(0);
      await expect(page).toHaveURL(/\/admin\/users$/);
      await expect(page.getByRole("button", { name: "New user" })).toBeFocused();

      // ---- a second create, straight after: the pin is the SECOND user,
      //      never the first one again ----
      await page.getByRole("button", { name: "New user" }).click();
      await expect(page).toHaveURL(/\/admin\/users\/new$/);
      const secondEmail = `e2e-users-access-m1-second-${Date.now()}@example.com`;
      await page.getByLabel("Email").fill(secondEmail);
      await page.getByLabel("Display name").fill("ZZZ Second User");
      await page.getByLabel("Role", { exact: true }).selectOption({ label: "User" });
      await page.getByRole("button", { name: "Create user" }).click();

      await expect(page).toHaveURL(/\/admin\/users$/);
      secondUserId = (await client.admin.listUsers({ search: secondEmail })).items[0]?.id ?? null;
      expect(secondUserId).toBeTruthy();
      await expect(pinned).toBeVisible();
      await expect(pinned.locator(`[data-agent-id="${secondUserId}"]`)).toHaveCount(1);
      await expect(pinned.locator(`[data-agent-id="${targetUserId}"]`)).toHaveCount(0);
      const secondBand = pinned.getByRole("region", { name: "Setup link" });
      await expect(secondBand.getByText(secondEmail)).toBeVisible();
      const secondLink = await secondBand.getByRole("textbox").first().inputValue();
      expect(secondLink).toContain("/setup/");
      expect(secondLink).not.toBe(setupLink);

      await secondBand.getByRole("button", { name: "Done" }).click();
      await expect(pinned).toHaveCount(0);
      await expect(page).toHaveURL(/\/admin\/users$/);

      // ---- leaving and coming back through the NAV LINKS (client-side
      //      navigation — the path an earlier bug took, where the
      //      old ?created= came back) re-pins nothing ----
      await page.getByRole("link", { name: "Security profiles", exact: true }).click();
      await expect(page).toHaveURL(/\/admin\/security-profiles$/);
      await expect(page.getByRole("heading", { name: "Workspace default" })).toBeVisible();
      await page.getByRole("link", { name: "Users", exact: true }).click();
      await expect(page.getByRole("table", { name: "Users" })).toBeVisible();
      // The list has loaded (so a pin, had one been fetched, would be up).
      await expect(page.getByText("AAA Filler 000")).toBeVisible();
      expect(new URL(page.url()).pathname).toBe("/admin/users");
      expect(new URL(page.url()).search).toBe("");
      await expect(pinned).toHaveCount(0);

      // ---- and through a full page load ----
      await page.goto("/admin/security-profiles");
      await page.goto("/admin/users");
      await expect(page.getByRole("table", { name: "Users" })).toBeVisible();
      await expect(page).toHaveURL(/\/admin\/users$/);
      await expect(pinned).toHaveCount(0);
    } finally {
      if (secondUserId) await client.admin.deleteUser(secondUserId).catch(() => {});
      if (targetUserId) await client.admin.deleteUser(targetUserId).catch(() => {});
      for (const id of seededIds) await client.admin.deleteUser(id).catch(() => {});
    }
  });
});

test.describe("keyboard-only: change role and reset credential", () => {
  test("change role: Tab to the kebab, open with the keyboard, pick a role, Save with Enter — no mouse", async ({
    page,
  }) => {
    const client = adminApiClient();
    let userId: string | null = null;

    try {
      const created = await client.admin.createUser({
        email: `e2e-users-access-kbd-changerole-${Date.now()}@example.com`,
        display_name: "E2E Users Keyboard Subject",
        role: "user",
      });
      userId = created.user.id;

      await loginAsDevAdmin(page);
      await page.goto("/admin/users");
      const row = page.locator(`[data-agent-id="${userId}"]`);
      await expect(row).toBeVisible();

      const kebab = row.getByRole("button", { name: /Actions for/ });
      await kebab.focus();
      await page.keyboard.press("Enter");
      const changeRoleItem = page.getByRole("menuitem", { name: "Change role" });
      await expect(changeRoleItem).toBeFocused();
      await page.keyboard.press("Enter");

      const select = page.getByLabel("Change role", { exact: true });
      await expect(select).toBeFocused();
      await select.selectOption({ label: "Admin" });

      await page.keyboard.press("Tab"); // Select -> Cancel
      await page.keyboard.press("Tab"); // Cancel -> Save
      await expect(page.getByRole("button", { name: "Save" })).toBeFocused();
      await page.keyboard.press("Enter");

      await expect(row.getByText("Admin", { exact: true })).toBeVisible();
      // Focus returns to the row's own kebab.
      await expect(kebab).toBeFocused();
    } finally {
      // Ends as an admin — see the first test's cleanup.
      if (userId) deleteUserDirectly(userId);
    }
  });

  test("Tab and Shift+Tab out of an open row menu land beside the kebab, not at the page's ends", async ({
    page,
  }) => {
    const client = adminApiClient();
    let userId: string | null = null;
    try {
      const created = await client.admin.createUser({
        email: `e2e-users-access-kbd-tabout-${Date.now()}@example.com`,
        display_name: "E2E Users Keyboard Tab Out",
        role: "user",
      });
      userId = created.user.id;

      await loginAsDevAdmin(page);
      await page.goto("/admin/users");
      const row = page.locator(`[data-agent-id="${userId}"]`);
      await expect(row).toBeVisible();
      const kebab = row.getByRole("button", { name: /Actions for/ });

      // Shift+Tab: back to the kebab itself, menu closed.
      await kebab.focus();
      await page.keyboard.press("Enter");
      await expect(page.getByRole("menuitem", { name: "Change role" })).toBeFocused();
      await page.keyboard.press("Shift+Tab");
      await expect(kebab).toBeFocused();
      await expect(page.getByRole("menu")).toHaveCount(0);

      // Tab: the next tabbable element after the kebab in document order (the menu lives at
      // the end of <body>, so a plain Tab would jump to the far end of the page).
      await page.keyboard.press("Enter");
      await expect(page.getByRole("menuitem", { name: "Change role" })).toBeFocused();
      await page.keyboard.press("Tab");
      await expect(page.getByRole("menu")).toHaveCount(0);
      const where = await page.evaluate((id) => {
        const trigger = document.querySelector(
          `[data-agent-id="${id}"] button[aria-haspopup="menu"]`
        );
        const active = document.activeElement;
        return {
          sameElement: active === trigger,
          inMenu: Boolean(active?.closest("[role=menu]")),
          after: trigger
            ? Boolean(
                active && trigger.compareDocumentPosition(active) & Node.DOCUMENT_POSITION_FOLLOWING
              )
            : false,
        };
      }, userId);
      expect(where).toEqual({ sameElement: false, inMenu: false, after: true });
    } finally {
      if (userId) deleteUserDirectly(userId);
    }
  });

  test("reset credential: keyboard-only through the ConfirmModal to the reveal band and Done", async ({
    page,
  }) => {
    const client = adminApiClient();
    let userId: string | null = null;

    try {
      const created = await client.admin.createUser({
        email: `e2e-users-access-kbd-reset-${Date.now()}@example.com`,
        display_name: "E2E Users Keyboard Reset Subject",
        role: "user",
      });
      userId = created.user.id;

      await loginAsDevAdmin(page);
      await page.goto("/admin/users");
      const row = page.locator(`[data-agent-id="${userId}"]`);
      await expect(row).toBeVisible();

      const kebab = row.getByRole("button", { name: /Actions for/ });
      await kebab.focus();
      await page.keyboard.press("Enter");
      // Change role, Reset credential — one ArrowDown from the first item.
      await page.keyboard.press("ArrowDown");
      const resetItem = page.getByRole("menuitem", { name: "Reset credential" });
      await expect(resetItem).toBeFocused();
      await page.keyboard.press("Enter");

      const dialog = page.getByRole("dialog");
      await expect(dialog).toBeVisible();
      await dialog.getByRole("button", { name: "Reset" }).click();

      const revealBand = row.getByRole("region", { name: "Setup link" });
      await expect(revealBand).toBeVisible();
      const valueInput = revealBand.getByRole("textbox").first();
      await expect(valueInput).toBeFocused();

      // Escape must NOT discard the one-time link (a real regression an earlier
      // fix introduced: the deleted SetupLinkModal set
      // dismissOnEscape={false} for the identical reason). The band —
      // and the link — must still be there afterwards.
      await page.keyboard.press("Escape");
      await expect(revealBand).toBeVisible();
      await expect(valueInput).toHaveValue(/\/setup\//);

      // Only the explicit Done closes it.
      await revealBand.getByRole("button", { name: "Done" }).click();
      await expect(revealBand).toHaveCount(0);
      await expect(kebab).toBeFocused();
    } finally {
      if (userId) await client.admin.deleteUser(userId).catch(() => {});
    }
  });
});
