import { expect, test } from "@playwright/test";
import { adminApiClient } from "../../admin/e2e/fixtures/adminApi";
import { setUpMockLlmProvider } from "../../admin/e2e/fixtures/mockLlm";
import { loginAsDevAdmin, waitForChatReady } from "./fixtures/login";
import { seedConversation } from "./fixtures/seedConversation";
import { seedDeliveryForDevAdmin } from "./fixtures/seedDelivery";
import { seedPersonaForDevAdmin } from "./fixtures/seedPersonas";

/**
 * The expanded persona card's Automations section: a delivered run's
 * result thread is listed under its automation and NOT under Recent
 * conversations; clicking the thread opens it and the row is shown selected;
 * clicking the automation's name opens its page, even with its own thread
 * already open (it used to look like nothing happened).
 */
test.describe("persona card: automations with their result threads", () => {
  test("the thread sits under its automation, not in Recent conversations; the name opens the page", async ({
    page,
  }) => {
    const client = adminApiClient();
    const mockLlm = await setUpMockLlmProvider(client);
    let seededPersona: Awaited<ReturnType<typeof seedPersonaForDevAdmin>> | undefined;
    let seededDelivery: Awaited<ReturnType<typeof seedDeliveryForDevAdmin>> | undefined;

    try {
      await client.deleteAllConversations().catch(() => {});
      await loginAsDevAdmin(page);
      const me = await client.getMe();
      seededPersona = await seedPersonaForDevAdmin(client, mockLlm.modelId, {
        label: "persona-card-automations",
      });
      // A delivered run (success) whose thread belongs to the persona.
      seededDelivery = await seedDeliveryForDevAdmin(client, seededPersona.personaId, {
        label: "persona-card-automations",
        pinPersona: true,
      });
      seedConversation(me.id, {
        title: "card plain chat",
        personaIds: [seededPersona.personaId],
        minutesAgo: 30,
      });

      await page.reload();
      await waitForChatReady(page);
      const expand = page.getByRole("button", {
        name: `Expand persona ${seededPersona.personaName}`,
      });
      await expect(async () => {
        if (await expand.isVisible()) await expand.click({ timeout: 2000 });
        await expect(page.getByTestId("workforce-automations-toggle")).toBeVisible({
          timeout: 2000,
        });
      }).toPass({ timeout: 15000 });

      // Recent conversations: the plain chat, not the delivery thread (an
      // untitled conversation reads "Conversation from ...").
      const recent = page.getByTestId("workforce-recent-list");
      await expect(recent.getByText("card plain chat")).toBeVisible();
      await expect(recent.getByText(/^Conversation from /)).toHaveCount(0);

      // Automations: the automation row, with its thread row indented below.
      const automations = page.getByTestId("workforce-automations-list");
      const nameRow = automations.getByRole("button", {
        name: `Open automation ${seededDelivery.displayName}`,
      });
      await expect(nameRow).toBeVisible();
      const threadRow = automations.getByTestId("automation-thread-row");
      await expect(threadRow).toHaveCount(1);
      // The newest conversation may be open on load: open the plain chat first.
      await recent.getByText("card plain chat").click();
      await expect(threadRow).not.toHaveAttribute("aria-current", "true");

      // Clicking the thread opens it, and the row shows selected.
      await threadRow.click();
      await expect(page.getByText("E2E seeded delivery message")).toBeVisible();
      await expect(threadRow).toHaveAttribute("aria-current", "true");

      // The name opens the automation's page, though its thread is open.
      await nameRow.click();
      await expect(page.getByTestId("automation-run-now-button")).toBeVisible();
      await expect(page.getByTestId("automation-edit-button")).toBeVisible();
    } finally {
      await client.deleteAllConversations().catch(() => {});
      await seededDelivery?.cleanup();
      await seededPersona?.cleanup();
      await mockLlm.cleanup();
    }
  });
});
