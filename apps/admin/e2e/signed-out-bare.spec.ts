import { expect, test } from "@playwright/test";
import { loginAsDevAdmin } from "./fixtures/login";

/**
 * Signed out, Studio shows only the sign-in card, like the employee chat: no
 * navigation, no top bar, no Assistant panel. Signing in
 * brings the chrome back without a reload.
 */
test("the sign-in page is only its card, and sign-in brings the chrome back", async ({ page }) => {
  const sockets: string[] = [];
  page.on("websocket", (ws) => sockets.push(ws.url()));

  await loginAsDevAdmin(page);
  await expect(page.getByRole("navigation")).toBeVisible();
  await expect(page.locator(".admin-agent-panel")).toBeVisible();

  await page.getByRole("button", { name: "Sign out" }).click();
  await page.waitForURL(/\/admin\/login/);
  await expect(page.getByRole("button", { name: "Sign in as dev admin" })).toBeVisible();
  await expect(page.getByRole("navigation")).toHaveCount(0);
  await expect(page.getByTestId("topbar-breadcrumb")).toHaveCount(0);
  await expect(page.locator(".admin-agent-panel")).toHaveCount(0);
  await expect(page.getByText("Studio Assistant")).toHaveCount(0);

  // A fresh load looks the same. The panel is not mounted here; the socket is
  // already refused without a token, so the socket check below is a backstop.
  sockets.length = 0;
  await page.goto("/admin/login");
  await expect(page.getByRole("button", { name: "Sign in as dev admin" })).toBeVisible();
  await expect(page.getByRole("navigation")).toHaveCount(0);
  await expect(page.locator(".admin-agent-panel")).toHaveCount(0);
  await page.waitForTimeout(1000);
  expect(sockets.filter((u) => u.includes("/ws/admin/agent"))).toEqual([]);

  // Sign in again: client-side navigation, so a marker on window survives.
  await page.evaluate(() => {
    (window as unknown as { __noReload: boolean }).__noReload = true;
  });
  await page.getByRole("button", { name: "Sign in as dev admin" }).click();
  await page.getByRole("heading", { name: "Overview" }).waitFor({ timeout: 60_000 });
  await expect(page.getByRole("navigation")).toBeVisible();
  await expect(page.locator(".admin-agent-panel")).toBeVisible();
  expect(
    await page.evaluate(() => (window as unknown as { __noReload?: boolean }).__noReload)
  ).toBe(true);
});
