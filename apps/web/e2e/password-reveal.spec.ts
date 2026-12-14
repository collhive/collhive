import { expect, test } from "@playwright/test";
import { seedLocalAdminSetupToken } from "../../admin/e2e/fixtures/db";

/**
 * Show/hide toggle on the employee web app's setup page, through
 * the real chat-ui `PasswordInput` (imported by `apps/web`'s own
 * `SetupClient.tsx` from `@collhive/chat-ui`, the same component
 * `LocalLoginForm.tsx` uses). `seedLocalAdminSetupToken` is reused by
 * import from the admin harness, same precedent as the local-accounts web spec
 * next to this one.
 */
test.describe("password show/hide toggle on the employee web setup page", () => {
  test("typing, revealing, and re-hiding a password on the real setup page", async ({ page }) => {
    const { token, cleanup } = await seedLocalAdminSetupToken();
    const password = "a-long-enough-e2e-password-reveal";

    try {
      await page.goto(`/setup/${token}`);

      const newPassword = page.getByLabel("New password", { exact: true });
      await newPassword.fill(password);
      await expect(newPassword).toHaveAttribute("type", "password");

      const showToggle = page.getByRole("button", { name: "Show password" }).first();
      await expect(showToggle).toHaveAttribute("aria-pressed", "false");
      await showToggle.click();

      await expect(newPassword).toHaveAttribute("type", "text");
      await expect(newPassword).toHaveValue(password);

      const hideToggle = page.getByRole("button", { name: "Hide password" }).first();
      await expect(hideToggle).toHaveAttribute("aria-pressed", "true");
      await hideToggle.click();
      await expect(newPassword).toHaveAttribute("type", "password");

      // The toggle never submits the form: still on the setup page, the
      // field is still populated.
      await expect(page).toHaveURL(new RegExp(`/setup/${token}$`));
      await expect(newPassword).toHaveValue(password);

      const confirmPassword = page.getByLabel("Confirm password", { exact: true });
      await confirmPassword.fill(password);
      // A real Enter keypress in the field still submits the form (jsdom doesn't implement implicit form submission,
      // so this real-browser assertion is the actual coverage for that
      // behaviour; PasswordInput.test.tsx only proves a submit event
      // reaching the field isn't intercepted).
      await confirmPassword.press("Enter");
      await expect(page.getByRole("link", { name: "Go to sign in" })).toBeVisible();
    } finally {
      await cleanup();
    }
  });
});
