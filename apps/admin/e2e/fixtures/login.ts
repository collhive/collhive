import type { Page } from "@playwright/test";

/**
 * Signs in as the dev-admin user via the real UI — the harness never talks
 * to a real IdP ("via the dev bypass ... never a real
 * IdP"). Requires the backend to be running with `DEV_AUTH_BYPASS=true`
 * (asserted up front by `globalSetup.ts`).
 */
export async function loginAsDevAdmin(page: Page): Promise<void> {
  await page.goto("/admin/login");
  await page.getByRole("button", { name: "Sign in as dev admin" }).click();
  // The login button does `setToken("dev"); router.push("/admin")` — wait for
  // the real landing page content, not just the URL, since the layout renders
  // a "Loading…" placeholder for one tick while `useAuth` reads localStorage.
  await page.getByRole("heading", { name: "Overview" }).waitFor({ timeout: 60_000 });
}
