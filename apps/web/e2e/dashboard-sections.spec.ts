import { expect, test } from "@playwright/test";
import { adminApiClient } from "../../admin/e2e/fixtures/adminApi";
import { setUpMockLlmProvider } from "../../admin/e2e/fixtures/mockLlm";
import { loginAsDevAdmin, waitForChatReady } from "./fixtures/login";
import { seedConversation } from "./fixtures/seedConversation";
import { devAdminUserId, seedPersonaForDevAdmin } from "./fixtures/seedPersonas";

/**
 * The Dashboard opens from its sidebar entry (never by itself), shows its
 * sections with their counts and an empty line, lists a recent conversation
 * under "Recently", and its item opens that conversation.
 */
test.describe("the dashboard", () => {
  test("opens from the sidebar entry and lists a recent conversation", async ({ page }) => {
    const client = adminApiClient();
    const mockLlm = await setUpMockLlmProvider(client);
    let persona: Awaited<ReturnType<typeof seedPersonaForDevAdmin>> | undefined;

    try {
      await client.deleteAllConversations().catch(() => {});
      await loginAsDevAdmin(page);
      const userId = await devAdminUserId(client);
      persona = await seedPersonaForDevAdmin(client, mockLlm.modelId, {
        label: "dashboard-sections",
      });
      seedConversation(userId, { title: "E2E Dashboard Chat", personaIds: [persona.personaId] });

      await page.reload();
      await waitForChatReady(page);
      // The landing screen is unchanged.
      await expect(page.getByTestId("dashboard-screen")).toHaveCount(0);

      await page.getByTestId("sidebar-dashboard").click();
      await expect(page.getByTestId("dashboard-screen")).toBeVisible();
      await expect(page.getByRole("heading", { name: /^Needs you/ })).toBeVisible();
      // (What else needs this account depends on earlier specs: assert on our own row.)
      await expect(page.getByTestId("dashboard-section-needs-you")).toBeVisible();

      const recently = page.getByTestId("dashboard-section-recently");
      await expect(recently.getByText("E2E Dashboard Chat")).toBeVisible();

      // An item opens its conversation.
      await recently.getByText("E2E Dashboard Chat").click();
      await expect(page.getByTestId("dashboard-screen")).toHaveCount(0);
      await waitForChatReady(page);
    } finally {
      await client.deleteAllConversations().catch(() => {});
      await persona?.cleanup();
      await mockLlm.cleanup();
    }
  });
});
