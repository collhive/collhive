import { expect, test } from "@playwright/test";
import { seedLocalAdminSetupToken } from "../../admin/e2e/fixtures/db";

/**
 * The local-account bootstrap flow end to end, on
 * the employee web app surface: a one-time setup link -> set a password -> sign
 * in with email/password (cookie session) -> land on the real chat shell.
 *
 * `seedLocalAdminSetupToken` is imported (not copied) from the admin
 * harness's `db.ts`, same as `seedChatSkill.ts`'s reuse of `mockLlm.ts` —
 * see `docs/claude-roles/CLAUDE-CODER.md`'s "What's reused by IMPORT" note. The account it
 * seeds happens to carry an admin role (that fixture's own shape — see its
 * docstring), but nothing about local login on the employee web app is admin-specific:
 * any active local user can sign in here.
 */
test.describe("local account bootstrap (web): setup link -> set password -> log in", () => {
  test("a local user sets their password via the one-time link, then signs in and lands on the chat shell", async ({
    page,
  }) => {
    const { email, token, cleanup } = await seedLocalAdminSetupToken();
    const password = "a-long-enough-e2e-password-1";

    try {
      await page.goto(`/setup/${token}`);
      await page.getByLabel("New password").fill(password);
      await page.getByLabel("Confirm password").fill(password);
      await page.getByRole("button", { name: "Set password" }).click();

      const signInLink = page.getByRole("link", { name: "Go to sign in" });
      await expect(signInLink).toBeVisible();
      await signInLink.click();

      await expect(page).toHaveURL(/\/login\/?$/);
      await page.getByLabel("Email").fill(email);
      await page.getByLabel("Password", { exact: true }).fill(password);
      await page.getByRole("button", { name: "Sign in", exact: true }).click();

      await expect(page).toHaveURL(/^(?!.*\/login).*$/);
      // Land on the chat shell root — the connected message composer is the
      // landing-state marker. This user is connected to no persona, so it
      // reads "No persona to talk to yet" (a conversation needs
      // a persona) rather than "Message…".
      await expect(page.getByPlaceholder("No persona to talk to yet")).toBeVisible();
    } finally {
      await cleanup();
    }
  });
});
