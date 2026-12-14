import { expect, test } from "@playwright/test";
import { adminApiClient } from "./fixtures/adminApi";
import { psql } from "./fixtures/db";
import { loginAsDevAdmin } from "./fixtures/login";

/**
 * The admin Users page disables Delete/Deactivate/"Change
 * role" for the row that is the ONLY admin able to sign in right now
 * (`UserListItem.is_last_admin`, computed server-side by the identical
 * predicate the mutation-time guard — `_would_remove_last_active_admin` —
 * already enforces), with the reason visible as each item's `title`
 * tooltip. Creating a second admin able to sign in re-enables them.
 *
 * The dev-bypass admin this suite signs in as (`loginAsDevAdmin`) is an
 * `oidc`-auth-source user with no OIDC issuer configured in this e2e
 * environment — it never counts as "able to sign in" under
 * `_admin_sign_in_condition`'s `oidc` branch, so it plays no part in the
 * counts below; only the LOCAL admin-role users this test creates do.
 * `client.admin.createUser` mints a fresh, unexpired, unused setup link
 * for each — itself a "way in" per the shared predicate (see
 * `backend/services/_auth_shared.py::_admin_sign_in_condition`) — so
 * neither created user needs to actually complete setup or sign in for
 * this test's counts to be real.
 *
 * A disabled item staying keyboard-reachable also gets its own dedicated Playwright coverage
 * here: jsdom's unit tests (`RowMenu.test.tsx`, `UsersPageInner.test.tsx`)
 * cannot prove a disabled item is still keyboard-reachable, because jsdom
 * happily focuses a NATIVE `disabled` button — a real browser never does.
 * Only a real, Chromium-driven Playwright run can show the APG fix
 * actually works: Arrow/Home/End must still visit a disabled item
 * (`aria-disabled`, not `disabled`), and Enter on the ENABLED item past it
 * must still open its own confirm.
 */

test.describe("Users: last-admin-able-to-sign-in guard, surfaced in the row menu", () => {
  test("one admin able to sign in: Delete/Deactivate/Change role disabled with the reason (and still keyboard-reachable); a second admin re-enables them", async ({
    page,
  }) => {
    const client = adminApiClient();
    let firstAdminId: string | null = null;
    let secondAdminId: string | null = null;
    // Set inside the `finally` below and thrown AFTER it (not from
    // within it — biome's noUnsafeFinally rule, correctly: a `throw`
    // inside `finally` would silently swallow a real failure from the
    // `try` body above it instead of letting it propagate).
    let cleanupError: unknown = null;

    const reason = "The only admin able to sign in cannot be removed — add another admin first";

    try {
      const first = await client.admin.createUser({
        email: `e2e-last-admin-guard-first-${Date.now()}@example.com`,
        display_name: "E2E last-admin-guard First Admin",
        role: "admin",
      });
      firstAdminId = first.user.id;

      await loginAsDevAdmin(page);
      await page.goto("/admin/users");
      const firstRow = page.locator(`[data-agent-id="${firstAdminId}"]`);
      await expect(firstRow).toBeVisible();

      // ---- exactly one admin able to sign in -> disabled with the
      //      reason on Change role / Deactivate / Delete ----
      const kebab = firstRow.getByRole("button", { name: /Actions for/ });
      const changeRoleItem = page.locator(`[data-agent-id="user-change-role-${firstAdminId}"]`);
      const deactivateItem = page.locator(`[data-agent-id="user-deactivate-${firstAdminId}"]`);
      const deleteItem = page.locator(`[data-agent-id="user-delete-${firstAdminId}"]`);
      const resetItem = page.locator(`[data-agent-id="user-reset-credential-${firstAdminId}"]`);

      // Open with the KEYBOARD, not a click —
      // Enter on the trigger opens the menu and focuses its FIRST item,
      // "Change role", which is DISABLED here. In the pre-fix, native-
      // `disabled`-button version, a real browser would never let this
      // item receive focus at all — proving it does is the whole point.
      await kebab.focus();
      await page.keyboard.press("Enter");
      await expect(changeRoleItem).toBeFocused();
      await expect(changeRoleItem).toBeDisabled(); // aria-disabled="true" — Playwright's isDisabled() honours it
      await expect(changeRoleItem).toHaveAttribute("title", reason);
      await expect(deactivateItem).toBeDisabled();
      await expect(deactivateItem).toHaveAttribute("title", reason);
      await expect(deleteItem).toBeDisabled();
      await expect(deleteItem).toHaveAttribute("title", reason);
      // Reset credential is this account's own recovery path — never
      // gated on is_last_admin (see ARCHITECTURE.md's "Identity — Local
      // Accounts" section).
      await expect(resetItem).toBeEnabled();

      // Movement keys visit a disabled item exactly like any other one
      // — ArrowDown from the disabled "Change
      // role" reaches "Reset credential" (the next, ENABLED item), and
      // Enter there opens its own ConfirmModal normally.
      await page.keyboard.press("ArrowDown");
      await expect(resetItem).toBeFocused();
      await page.keyboard.press("Enter");
      const resetDialog = page.getByRole("dialog");
      await expect(resetDialog).toBeVisible();
      await expect(resetDialog.getByText("Reset credential")).toBeVisible();
      await resetDialog.getByRole("button", { name: "Cancel" }).click();
      await expect(resetDialog).toHaveCount(0);

      // ---- a second admin able to sign in appears -> the first admin's
      //      row is no longer the only one, so it's fully unrestricted
      //      again ----
      const second = await client.admin.createUser({
        email: `e2e-last-admin-guard-second-${Date.now()}@example.com`,
        display_name: "E2E last-admin-guard Second Admin",
        role: "admin",
      });
      secondAdminId = second.user.id;

      await page.reload();
      await expect(firstRow).toBeVisible();
      await firstRow.getByRole("button", { name: /Actions for/ }).click();

      await expect(changeRoleItem).toBeEnabled();
      await expect(deactivateItem).toBeEnabled();
      await expect(deleteItem).toBeEnabled();
    } finally {
      // Both fixtures are, by construction, the platform's only two
      // admins able to sign in — removing ONE via the guarded API is
      // always safe (2 -> 1 still nonzero), but the very guard
      // exists to enforce structurally REFUSES removing whichever one
      // is left standing alone: `deactivate_user`/`delete_user` both
      // refuse an action that would leave zero admins able to sign in
      // (`backend/services/admin_users.py::_would_remove_last_active_admin`)
      // — there is NO order of guarded calls that removes the true last
      // one. So: deactivate, then delete,
      // secondAdminId through the real guarded API — the order the
      // guard allows, asserted rather than swallowed so an unexpected
      // failure surfaces loudly, not as a silently stranded fixture —
      // and firstAdminId, the sole remaining admin no guarded call can
      // ever reach, is removed via the SAME direct-SQL escape hatch
      // `seedContrastWalkFixtures`'s own cleanup already uses for rows
      // the admin REST API structurally cannot reach (`./fixtures/db`).
      if (secondAdminId) {
        try {
          await client.admin.deactivateUser(secondAdminId);
          await client.admin.deleteUser(secondAdminId);
        } catch (err) {
          cleanupError = err;
        }
      }
      if (firstAdminId) {
        try {
          psql(`DELETE FROM users WHERE id = '${firstAdminId}';`);
          const stillThere = psql(`SELECT 1 FROM users WHERE id = '${firstAdminId}';`);
          if (stillThere) {
            cleanupError ??= new Error(
              `teardown: user ${firstAdminId} still exists after a direct SQL delete`
            );
          }
        } catch (err) {
          cleanupError ??= err;
        }
      }
    }
    if (cleanupError) throw cleanupError;
  });
});
