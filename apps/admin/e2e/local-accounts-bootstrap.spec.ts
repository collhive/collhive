import { expect, test } from "@playwright/test";
import { adminApiClient } from "./fixtures/adminApi";
import { psql, seedLocalAdminSetupToken } from "./fixtures/db";

/**
 * The local-account bootstrap flow end to end,
 * through the real backend and the real admin portal: a one-time setup
 * link -> set a password -> sign in with email/password -> land on the
 * real admin dashboard. No dev-bypass, no OIDC — this is the local-login
 * surface itself.
 *
 * The setup link is seeded direct-SQL (`seedLocalAdminSetupToken`) rather
 * than through the bootstrap-admin CLI/seed path, mirroring this
 * harness's own precedent for "the one thing the REST API cannot do" (see
 * `fixtures/db.ts`'s module docstring) — there is no admin endpoint that
 * mints a bootstrap admin by design.
 */
test.describe("local account bootstrap: setup link -> set password -> log in", () => {
  test("a real admin sets their password via the one-time link, then signs in and lands on /admin", async ({
    page,
  }) => {
    const { email, token, cleanup } = await seedLocalAdminSetupToken();
    const password = "a-long-enough-e2e-password-1";

    try {
      await page.goto(`/admin/setup/${token}`);
      await page.getByLabel("New password").fill(password);
      await page.getByLabel("Confirm password").fill(password);
      await page.getByRole("button", { name: "Set password" }).click();

      const signInLink = page.getByRole("link", { name: "Go to sign in" });
      await expect(signInLink).toBeVisible();
      await signInLink.click();

      await expect(page).toHaveURL(/\/admin\/login\/?$/);
      await page.getByLabel("Email").fill(email);
      await page.getByLabel("Password", { exact: true }).fill(password);
      await page.getByRole("button", { name: "Sign in", exact: true }).click();

      await expect(page).toHaveURL(/\/admin\/?$/);
      await expect(page.getByRole("heading", { name: "Overview" })).toBeVisible();
    } finally {
      await cleanup();
    }
  });

  test("re-using the same setup link a second time is rejected (single-use)", async ({ page }) => {
    const { token, cleanup } = await seedLocalAdminSetupToken();
    const password = "a-long-enough-e2e-password-2";

    try {
      await page.goto(`/admin/setup/${token}`);
      await page.getByLabel("New password").fill(password);
      await page.getByLabel("Confirm password").fill(password);
      await page.getByRole("button", { name: "Set password" }).click();
      await expect(page.getByRole("link", { name: "Go to sign in" })).toBeVisible();

      // Re-visit the exact same link and try again.
      await page.goto(`/admin/setup/${token}`);
      await page.getByLabel("New password").fill("a-different-password-999");
      await page.getByLabel("Confirm password").fill("a-different-password-999");
      await page.getByRole("button", { name: "Set password" }).click();

      await expect(page.getByText(/invalid or expired/i)).toBeVisible();
    } finally {
      await cleanup();
    }
  });
});

/**
 * The `auth_sources` admin
 * setting actually drives what the login page renders, and the guard
 * rails around changing it hold end to end. Complements the vitest
 * coverage in `apps/admin/app/admin/system/page.test.tsx` (mocked fetch)
 * with the one thing that layer can't reach: switching the REAL
 * tenant_config row through the REAL PATCH endpoint (or the REAL
 * AuthSourcesChange inline editor UI) and reloading the REAL login page
 * against a REAL backend.
 *
 * The restore step below reads/writes
 * `auth_sources` DIRECTLY via `psql`, not through the guarded API — the
 * whole point of restoring is returning the shared singleton row to
 * whatever it held before this test touched it, which must never itself
 * be blocked by (or silently swallow a 409 from) the very guard this test
 * exists to exercise.
 */
test.describe("auth_sources drives the login page's local form / SSO button", () => {
  test("switching both -> local hides the SSO button, keeping only the local form", async ({
    page,
  }) => {
    const client = adminApiClient();
    const originalAuthSources = psql("SELECT auth_sources FROM tenant_config LIMIT 1;");
    const password = "a-long-enough-e2e-password-3";
    const { token, cleanup: cleanupLocalAdmin } = await seedLocalAdminSetupToken({
      isBootstrapAdmin: true,
    });

    try {
      // Complete the setup link server-side (no full page navigation
      // needed here) so this account has a REAL password and genuinely
      // satisfies set_auth_sources's 'local' guard
      // (count_active_local_admins(require_password=True)).
      const setupResp = await page.request.post("/api/auth/local/setup", {
        data: { token, password },
      });
      expect(setupResp.ok()).toBe(true);

      // Start from 'both' — always allowed unconditionally, regardless of
      // OIDC/local-admin state (backend.services.tenant_config.set_auth_sources).
      await client.admin.patchAuthSources({ auth_sources: "both" });

      // 'local' is only allowed with an active local admin who has SET A
      // PASSWORD able to sign in — the completed setup above provides
      // exactly that.
      await client.admin.patchAuthSources({ auth_sources: "local" });

      await page.goto("/admin/login");

      await expect(page.getByLabel("Email")).toBeVisible();
      await expect(page.getByLabel("Password", { exact: true })).toBeVisible();
      await expect(page.getByRole("button", { name: "Sign in with SSO" })).toHaveCount(0);
    } finally {
      // Restore whatever the environment had before this test touched it —
      // tenant_config is a singleton row shared by the whole suite. Direct
      // SQL, not the guarded PATCH endpoint — and asserted, not
      // swallowed, so a restore failure is loud rather than silently
      // leaving every later spec on the wrong auth_sources value.
      if (originalAuthSources) {
        psql(`UPDATE tenant_config SET auth_sources = '${originalAuthSources}';`);
        const restored = psql("SELECT auth_sources FROM tenant_config LIMIT 1;");
        expect(restored).toBe(originalAuthSources);
      }
      await cleanupLocalAdmin();
    }
  });
});

/**
 * The tightened `oidc`
 * guard (needs a full OIDC config AND a working bootstrap admin) and the
 * admin-login-page recovery link, driven through the REAL AuthSourcesChange
 * inline editor UI on /admin/system, not a raw API call.
 */
test.describe("oidc guard + local-account recovery link", () => {
  test("switching to oidc via the inline editor requires a working bootstrap admin; the login page then offers a local-account fallback that signs the bootstrap admin in", async ({
    page,
  }) => {
    const client = adminApiClient();
    const originalAuthSources = psql("SELECT auth_sources FROM tenant_config LIMIT 1;");
    const password = "a-long-enough-e2e-password-4";
    const {
      email,
      token,
      cleanup: cleanupBootstrapAdmin,
    } = await seedLocalAdminSetupToken({
      isBootstrapAdmin: true,
    });

    try {
      const setupResp = await page.request.post("/api/auth/local/setup", {
        data: { token, password },
      });
      expect(setupResp.ok()).toBe(true);

      // A believable-looking (but non-functional — this test never drives
      // a real IdP round-trip) OIDC issuer/client_id pair, seeded direct-SQL
      // so it bypasses PATCH /api/admin/tenant/config's live discovery
      // check (there is no admin REST endpoint that sets these WITHOUT
      // that validation, by design — see fixtures/db.ts's own docstring
      // for this harness's precedent).
      psql(
        "UPDATE tenant_config SET oidc_issuer = 'https://e2e-fake-idp.invalid', " +
          "oidc_client_id = 'e2e-fake-client-id';"
      );
      await client.admin.patchAuthSources({ auth_sources: "both" }); // known starting value

      await page.goto("/admin/login");
      await page.getByRole("button", { name: "Sign in as dev admin" }).click();
      await page.getByRole("heading", { name: "Overview" }).waitFor();

      await page.goto("/admin/system");
      await page.getByRole("button", { name: "Identity & SSO" }).click();
      await page.locator('[data-agent-id="set-auth-sources-open"]').click();
      // `AuthSourcesChange` is built on the real shared `SegmentedControl`
      // primitive — options are
      // targeted by role + visible label, not a bespoke per-option id.
      const authOptions = page.getByRole("radiogroup", { name: "Authentication method" });
      await authOptions.getByRole("radio", { name: "SSO only" }).click();
      // Scoped to the InlineEditorBand's own "Inline editor" region, not
      // an unanchored "Save" role query — the page-level StickySaveBar
      // also renders a "Save" button for whichever OTHER tab field might
      // be dirty.
      const editorBand = page.getByRole("region", { name: "Inline editor" });
      await editorBand.getByRole("button", { name: "Save" }).click();

      await expect(page.getByText(/SSO only/i)).toBeVisible();
      await expect(authOptions).toHaveCount(0);

      // A fresh, unauthenticated visit to the login page.
      await page.evaluate(() => localStorage.clear());
      await page.goto("/admin/login");

      await expect(page.getByRole("button", { name: "Sign in with SSO" })).toBeVisible();
      await expect(page.getByLabel("Email")).toHaveCount(0);
      const localFallbackLink = page.getByRole("button", { name: "Sign in with a local account" });
      await expect(localFallbackLink).toBeVisible();

      await localFallbackLink.click();
      await page.getByLabel("Email").fill(email);
      await page.getByLabel("Password", { exact: true }).fill(password);
      await page.getByRole("button", { name: "Sign in", exact: true }).click();

      await expect(page).toHaveURL(/\/admin\/?$/);
      await expect(page.getByRole("heading", { name: "Overview" })).toBeVisible();
    } finally {
      if (originalAuthSources) {
        psql(`UPDATE tenant_config SET auth_sources = '${originalAuthSources}';`);
        const restored = psql("SELECT auth_sources FROM tenant_config LIMIT 1;");
        expect(restored).toBe(originalAuthSources);
      }
      psql("UPDATE tenant_config SET oidc_issuer = NULL, oidc_client_id = NULL;");
      await cleanupBootstrapAdmin();
    }
  });
});
