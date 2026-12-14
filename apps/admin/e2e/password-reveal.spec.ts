import { expect, test } from "@playwright/test";
import { seedLocalAdminSetupToken } from "./fixtures/db";

/**
 * Show/hide toggle on the setup page's password fields, through
 * the real admin portal (the layer `PasswordInput.test.tsx`'s mocked-DOM
 * unit tests structurally can't reach: a real `type="password"` field's
 * masking is a genuine browser behaviour, not something jsdom enforces —
 * `input.value` reads the same either way there, so only a real browser
 * proves the toggle actually changes what's on screen).
 */
test.describe("password show/hide toggle on the admin setup page", () => {
  test("typing, revealing, and re-hiding a password on the real setup page", async ({ page }) => {
    const { token, cleanup } = await seedLocalAdminSetupToken();
    const password = "a-long-enough-e2e-password-reveal";

    try {
      await page.goto(`/admin/setup/${token}`);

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

      // The Confirm password field has its own, independent toggle.
      const confirmPassword = page.getByLabel("Confirm password", { exact: true });
      await confirmPassword.fill(password);
      await expect(confirmPassword).toHaveAttribute("type", "password");
      await page.getByRole("button", { name: "Show password" }).last().click();
      await expect(confirmPassword).toHaveAttribute("type", "text");
      // Revealing the confirm field must not affect the new-password field.
      await expect(newPassword).toHaveAttribute("type", "password");

      // The toggle never submits the form: still on the setup page, both
      // fields still populated.
      await expect(page).toHaveURL(new RegExp(`/admin/setup/${token}$`));
      await expect(newPassword).toHaveValue(password);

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
