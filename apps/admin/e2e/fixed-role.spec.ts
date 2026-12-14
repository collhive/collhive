import { expect, test } from "@playwright/test";
import { adminApiClient } from "./fixtures/adminApi";
import { psql } from "./fixtures/db";
import { loginAsDevAdmin } from "./fixtures/login";

/**
 * A user's role is the fixed `admin | user`
 * enum (`users.role`), set on the real Users page; the roles table, its
 * grants and the Access page are gone.
 *
 *   1. An admin changes a user's role to Admin and back to User through the
 *      Change role band (a two-value select).
 *   2. Demoting the last admin able to sign in is refused: the band shows
 *      the backend's own 409 detail, and the row stays Admin. (The row
 *      menu disables Change role for the flagged last admin up front —
 *      so the 409 is reached the way it happens in practice: the
 *      other admin disappears between the page load and Save.)
 *   3. `/admin/access` (and `/admin/access/new`) is a real 404 inside the
 *      shell, there is no Access nav item, and `/api/admin/roles` 404s.
 *
 * Who counts as "able to sign in" is this predicate: the dev-bypass
 * admin never does in this environment (an `oidc` user with no issuer
 * configured), while each LOCAL admin created here does, through its fresh
 * setup link. The true last admin cannot be removed through any guarded
 * call, so cleanup removes it with direct SQL, as last-admin-guard.spec.ts does.
 *
 * Naming: `e2e-`/`E2E ` prefixes for the globalTeardown sweep.
 */

const BACKEND_URL = process.env.E2E_BACKEND_URL ?? "http://localhost:8000";
const DEMOTE_REFUSAL = "Cannot change this user's role: it would leave no active admin users.";

function deleteDirectly(userId: string): void {
  psql(`DELETE FROM user_setup_tokens WHERE user_id = '${userId}';`);
  psql(`DELETE FROM web_sessions WHERE user_id = '${userId}';`);
  psql(`DELETE FROM users WHERE id = '${userId}';`);
}

test.describe("the fixed admin|user role", () => {
  test("an admin changes a user's role to Admin and back to User", async ({ page }) => {
    const client = adminApiClient();
    const stamp = Date.now();
    let anchorId: string | null = null;
    let targetId: string | null = null;

    try {
      // A second counting admin, so the target can be demoted again below.
      const anchor = await client.admin.createUser({
        email: `e2e-fixed-role-anchor-${stamp}@example.com`,
        display_name: `E2E fixed-role Anchor ${stamp}`,
        role: "admin",
      });
      anchorId = anchor.user.id;
      const target = await client.admin.createUser({
        email: `e2e-fixed-role-target-${stamp}@example.com`,
        display_name: `E2E fixed-role Target ${stamp}`,
        role: "user",
      });
      targetId = target.user.id;

      await loginAsDevAdmin(page);
      await page.goto("/admin/users");
      await page
        .getByPlaceholder("Search by email or name…")
        .fill(`E2E fixed-role Target ${stamp}`);
      const row = page.locator(`[data-agent-id="${targetId}"]`);
      await expect(row).toBeVisible();
      await expect(row.getByText("User", { exact: true })).toBeVisible();

      for (const [label, value] of [
        ["Admin", "admin"],
        ["User", "user"],
      ] as const) {
        await row.getByRole("button", { name: /Actions for/ }).click();
        await page.locator(`[data-agent-id="user-change-role-${targetId}"]`).click();
        const select = page.getByLabel("Change role", { exact: true });
        await expect(select.locator("option")).toHaveText(["User", "Admin"]);
        await select.selectOption({ label });
        await page.getByRole("button", { name: "Save" }).click();
        await expect(select).toHaveCount(0);
        await expect(row.getByText(label, { exact: true })).toBeVisible();
        expect((await client.admin.getUser(targetId)).role).toBe(value);
      }
    } finally {
      if (targetId) await client.admin.deleteUser(targetId).catch(() => {});
      if (anchorId) deleteDirectly(anchorId);
    }
  });

  test("demoting the last admin able to sign in is refused with the backend's 409, inline", async ({
    page,
  }) => {
    const client = adminApiClient();
    const stamp = Date.now();
    let lastId: string | null = null;
    let otherId: string | null = null;

    try {
      const last = await client.admin.createUser({
        email: `e2e-fixed-role-last-${stamp}@example.com`,
        display_name: `E2E fixed-role Last Admin ${stamp}`,
        role: "admin",
      });
      lastId = last.user.id;
      const other = await client.admin.createUser({
        email: `e2e-fixed-role-other-${stamp}@example.com`,
        display_name: `E2E fixed-role Other Admin ${stamp}`,
        role: "admin",
      });
      otherId = other.user.id;

      await loginAsDevAdmin(page);
      await page.goto("/admin/users");
      await page
        .getByPlaceholder("Search by email or name…")
        .fill(`E2E fixed-role Last Admin ${stamp}`);
      const row = page.locator(`[data-agent-id="${lastId}"]`);
      await expect(row).toBeVisible();

      // Two admins count: Change role is enabled. Open the band, pick User…
      await row.getByRole("button", { name: /Actions for/ }).click();
      await page.locator(`[data-agent-id="user-change-role-${lastId}"]`).click();
      await page.getByLabel("Change role", { exact: true }).selectOption({ label: "User" });

      // …then the other admin stops counting before Save.
      await client.admin.deactivateUser(otherId);

      await page.getByRole("button", { name: "Save" }).click();
      await expect(page.getByText(DEMOTE_REFUSAL, { exact: true })).toBeVisible();
      await expect(page.getByText(/API error/)).toHaveCount(0);
      await expect(page.getByRole("dialog")).toHaveCount(0);
      expect((await client.admin.getUser(lastId)).role).toBe("admin");

      // The API says the same thing, verbatim.
      const res = await fetch(`${BACKEND_URL}/api/admin/users/${lastId}/role`, {
        method: "PATCH",
        headers: { Authorization: "Bearer dev", "Content-Type": "application/json" },
        body: JSON.stringify({ role: "user" }),
      });
      expect(res.status).toBe(409);
      expect((await res.json()).detail).toBe(DEMOTE_REFUSAL);
    } finally {
      if (otherId) await client.admin.deleteUser(otherId).catch(() => {});
      if (lastId) deleteDirectly(lastId);
    }
  });

  test("the Access page is gone: /admin/access 404s inside the shell, no nav item, no roles API", async ({
    page,
  }) => {
    await loginAsDevAdmin(page);

    for (const path of ["/admin/access", "/admin/access/new", "/admin/rbac"]) {
      const response = await page.goto(path);
      expect(response?.status(), path).toBe(404);
      await expect(page.getByRole("heading", { name: "Page not found" })).toBeVisible();
    }
    await expect(page.getByRole("link", { name: "Access", exact: true })).toHaveCount(0);
    await expect(page.getByRole("link", { name: "Users", exact: true })).toBeVisible();
    await expect(page.getByRole("link", { name: "Security profiles", exact: true })).toBeVisible();

    const roles = await fetch(`${BACKEND_URL}/api/admin/roles`, {
      headers: { Authorization: "Bearer dev" },
    });
    expect(roles.status).toBe(404);
  });
});
