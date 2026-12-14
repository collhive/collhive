import { expect, test } from "@playwright/test";
import { adminApiClient } from "./fixtures/adminApi";
import { loginAsDevAdmin } from "./fixtures/login";

/**
 * The dashboard's "Chat runners" panel shows what
 * `GET /api/admin/chat-runners` says: each runner with its slots in use out of its
 * cap, the queued turns and the oldest wait - and, with no runner alive, "No chat
 * runner is running - prompts are waiting". Works on either environment: the
 * default one (the `all` backend runs an in-process runner, so the panel lists it)
 * or a split one (`E2E_BACKEND_PROCESS_ROLE=web`, no worker: the warning shows).
 */
test.describe("the Chat runners dashboard panel", () => {
  test("lists the runners the API reports, or says prompts are waiting when none is alive", async ({
    page,
  }) => {
    await loginAsDevAdmin(page);
    const overview = await adminApiClient().admin.getChatRunners();

    await page.goto("/admin");
    const panel = page.getByTestId("chat-runners-panel");
    await expect(panel).toBeVisible({ timeout: 20000 });
    await expect(panel.getByText("Chat runners")).toBeVisible();

    if (overview.alive_runners === 0) {
      await expect(panel.getByTestId("chat-runners-none")).toHaveText(
        "No chat runner is running — prompts are waiting"
      );
    } else {
      await expect(panel.getByTestId("chat-runners-none")).toHaveCount(0);
      const rows = panel.getByTestId("chat-runner-row");
      await expect(rows.first()).toBeVisible();
      const alive = overview.runners.filter((r) => r.alive);
      // Its label (host:pid) and its slots out of its cap, as the API has them.
      await expect(rows.first()).toContainText(alive[0].label);
      await expect(rows.first()).toContainText(`/ ${alive[0].cap}`);
      await expect(panel.getByTestId("chat-runners-summary")).toContainText(
        `/${overview.capacity} slots`
      );
    }
    await expect(panel.getByTestId("chat-runners-queue")).toContainText("queued");
  });
});
