import { expect, test } from "@playwright/test";
import { MONITORING_NOTICE } from "../../../packages/chat-core/src/personaSelection";
import { adminApiClient } from "../../admin/e2e/fixtures/adminApi";
import { setUpMockLlmProvider } from "../../admin/e2e/fixtures/mockLlm";
import { loginAsDevAdmin, waitForChatReady } from "./fixtures/login";
import { seedConversation } from "./fixtures/seedConversation";
import { seedDeliveryForDevAdmin } from "./fixtures/seedDelivery";
import { seedPersonaForDevAdmin } from "./fixtures/seedPersonas";

/**
 * An automation's run log is the "Run log" row under that automation
 * on the persona card, not a row of Recent conversations; clicking it opens
 * the read-only conversation and the row shows selected; the automation's page
 * has a "View run log" link that opens the same conversation.
 */
test.describe("persona card: the run log under its automation", () => {
  test("the Run log row is under the automation, not in Recent conversations, and opens the read-only log", async ({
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
        label: "run-log-row",
      });
      seededDelivery = await seedDeliveryForDevAdmin(client, seededPersona.personaId, {
        label: "run-log-row",
        pinPersona: true,
        withRunLog: true,
      });
      seedConversation(me.id, {
        title: "run-log plain chat",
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

      // Recent conversations: the plain chat only - no run log, no result thread.
      const recent = page.getByTestId("workforce-recent-list");
      await expect(recent.getByText("run-log plain chat")).toBeVisible();
      await expect(recent.getByRole("img", { name: "Automation run log" })).toHaveCount(0);

      // Automations: the Run log row is inside the automation's block, after its thread.
      const block = page.getByTestId("workforce-automation");
      const logRow = block.getByTestId("automation-run-log-row");
      await expect(logRow).toHaveCount(1);
      await expect(logRow).toHaveText("Run log");
      await expect(block.getByTestId("automation-thread-row")).toHaveCount(1);
      await recent.getByText("run-log plain chat").click();
      await expect(logRow).not.toHaveAttribute("aria-current", "true");

      // Clicking it opens the read-only conversation and the row shows selected.
      await logRow.click();
      await expect(page.getByText("E2E seeded run log message")).toBeVisible();
      await expect(logRow).toHaveAttribute("aria-current", "true");
      await expect(page.getByPlaceholder(MONITORING_NOTICE)).toBeDisabled();

      // The automation's page links to the same log.
      await recent.getByText("run-log plain chat").click();
      await block
        .getByRole("button", { name: `Open automation ${seededDelivery.displayName}` })
        .click();
      await page.getByTestId("view-run-log").click();
      await expect(page.getByText("E2E seeded run log message")).toBeVisible();
    } finally {
      await client.deleteAllConversations().catch(() => {});
      await seededDelivery?.cleanup();
      await seededPersona?.cleanup();
      await mockLlm.cleanup();
    }
  });
});
