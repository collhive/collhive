import { expect, test } from "@playwright/test";
import { adminApiClient } from "./fixtures/adminApi";
import { loginAsDevAdmin } from "./fixtures/login";

/**
 * The admin Users page end to end, through the
 * real backend, the real admin portal, AND the real employee web app (the
 * one-time setup link is always web-app-anchored — see
 * `backend.services.auth_local.mint_setup_link`'s docstring — so the
 * created user's setup + first sign-in genuinely happens there, not on the
 * admin portal).
 *
 * Full chain: an admin creates a local user via the real `/admin/users/new`
 * route page (`CreateUserModal` deleted) -> reads the
 * one-time setup link out of the real `InlineRevealBand` that replaces the
 * new user's row back on `/admin/users` -> a SEPARATE browser context (a
 * distinct employee identity, no admin cookies/tokens) follows that link on
 * the employee web app, sets a password, and signs in, landing on the real
 * chat shell -> back on the admin portal, the admin deactivates the same
 * user through the real UI (its kebab `RowMenu`, then the yes/no
 * `ConfirmModal`) -> a THIRD fresh browser context's next
 * login attempt with the same credentials is refused.
 *
 * `E2E_WEB_URL` is read directly (not wired through `playwright.config.ts`,
 * which only knows the admin portal's own `baseURL`) — defaults to
 * `http://localhost:3001`, matching `scripts/e2e-env.sh`'s own default;
 * override it when running against non-default ports (e.g.
 * `E2E_WEB_PORT=3141` per docs/claude-roles/CLAUDE-CODER.md's worktree convention ->
 * `E2E_WEB_URL=http://localhost:3141`).
 */
const CHAT_BASE_URL = process.env.E2E_WEB_URL ?? "http://localhost:3001";

test.describe("admin Users: create -> setup link -> sign in; deactivate -> login refused", () => {
  test("a real admin creates a user who sets their password and signs in; deactivating them then blocks their next login", async ({
    page,
    browser,
  }) => {
    const client = adminApiClient();
    const email = `e2e-admin-users-${Date.now()}@example.com`;
    const password = "a-long-enough-e2e-password-1";
    let createdUserId: string | null = null;

    try {
      // ---- admin creates the user via the real /admin/users/new route page
      //      (CreateUserModal deleted) ----
      await loginAsDevAdmin(page);
      await page.goto("/admin/users");
      await page.getByRole("button", { name: "New user" }).click();
      await expect(page).toHaveURL(/\/admin\/users\/new$/);
      await expect(page.getByRole("dialog")).toHaveCount(0);

      await page.getByLabel("Email").fill(email);
      await page.getByLabel("Display name").fill("E2E Admin Users User");
      await page.getByLabel("Role", { exact: true }).selectOption({ label: "User" });
      await page.getByRole("button", { name: "Create user" }).click();

      // Lands back on /admin/users with the new row replaced, in place,
      // by an InlineRevealBand — no dialog, per the no-modal
      // patterns.
      // A plain /admin/users — the new user's id and link
      // travel only in the sessionStorage handoff, never the URL.
      await expect(page).toHaveURL(/\/admin\/users$/);
      const revealBand = page.getByRole("region", { name: "Setup link" });
      await expect(revealBand).toBeVisible();
      const setupLink = await revealBand.getByRole("textbox").first().inputValue();
      expect(setupLink).toBeTruthy();
      expect(setupLink).toContain("/setup/");
      const token = (setupLink as string).split("/setup/")[1];
      await revealBand.getByRole("button", { name: "Done" }).click();
      await expect(revealBand).toHaveCount(0);

      const created = await client.admin.listUsers({ search: email });
      createdUserId = created.items[0]?.id ?? null;
      expect(createdUserId).toBeTruthy();

      // ---- the new employee sets their password + signs in, on the
      //      employee web app, in a SEPARATE browser context (a distinct
      //      identity) ----
      const employeeContext = await browser.newContext();
      try {
        const employeePage = await employeeContext.newPage();
        await employeePage.goto(`${CHAT_BASE_URL}/setup/${token}`);
        await employeePage.getByLabel("New password").fill(password);
        await employeePage.getByLabel("Confirm password").fill(password);
        await employeePage.getByRole("button", { name: "Set password" }).click();
        await employeePage.getByRole("link", { name: "Go to sign in" }).click();

        await expect(employeePage).toHaveURL(/\/login\/?$/);
        await employeePage.getByLabel("Email").fill(email);
        await employeePage.getByLabel("Password", { exact: true }).fill(password);
        await employeePage.getByRole("button", { name: "Sign in", exact: true }).click();

        // Signed in: the connected chat composer. This user is connected to
        // no persona, so it reads "No persona to talk to yet" rather than
        // "Message…" (a conversation needs a persona).
        await expect(employeePage.getByPlaceholder("No persona to talk to yet")).toBeVisible();
      } finally {
        await employeeContext.close();
      }

      // ---- admin deactivates the user via the real UI — the row's kebab
      //      rowMenu, then the unchanged yes/no ConfirmModal (the per-action text buttons this used to be a plain click on
      //      are gone) ----
      await page.goto("/admin/users");
      const row = page.locator(`[data-agent-id="${createdUserId}"]`);
      await expect(row).toBeVisible();
      await row.getByRole("button").last().click();
      await page.locator(`[data-agent-id="user-deactivate-${createdUserId}"]`).click();
      await page.getByRole("dialog").getByRole("button", { name: "Deactivate" }).click();
      await expect(row.getByText("Inactive")).toBeVisible();

      // ---- the deactivated user's next login attempt is refused ----
      const refusedContext = await browser.newContext();
      try {
        const refusedPage = await refusedContext.newPage();
        await refusedPage.goto(`${CHAT_BASE_URL}/login`);
        await refusedPage.getByLabel("Email").fill(email);
        await refusedPage.getByLabel("Password", { exact: true }).fill(password);
        await refusedPage.getByRole("button", { name: "Sign in", exact: true }).click();
        await expect(refusedPage.getByText(/invalid email or password/i)).toBeVisible();
      } finally {
        await refusedContext.close();
      }
    } finally {
      if (createdUserId) {
        await client.admin.deleteUser(createdUserId).catch(() => {});
      }
    }
  });
});
