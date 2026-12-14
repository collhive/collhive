import { expect, test } from "@playwright/test";
import { adminApiClient } from "../../admin/e2e/fixtures/adminApi";
import { setUpMockLlmProvider } from "../../admin/e2e/fixtures/mockLlm";
import { loginAsDevAdmin, waitForChatReady } from "./fixtures/login";
import { seedConversation } from "./fixtures/seedConversation";
import { seedDeliveryForDevAdmin } from "./fixtures/seedDelivery";
import { seedPersonaForDevAdmin } from "./fixtures/seedPersonas";

/**
 * The expanded Workforce persona card: header, Recent
 * conversations, Automations, Skills, in that order, all open by default; Skills
 * collapses and stays collapsed after a reload (remembered per persona in local
 * storage).
 */
test.describe("persona card order and collapsible sections", () => {
  test("order, defaults, and a Skills collapse that survives a reload", async ({ page }) => {
    const client = adminApiClient();
    const mockLlm = await setUpMockLlmProvider(client);
    let seededPersona: Awaited<ReturnType<typeof seedPersonaForDevAdmin>> | undefined;
    let seededDelivery: Awaited<ReturnType<typeof seedDeliveryForDevAdmin>> | undefined;

    try {
      await client.deleteAllConversations().catch(() => {});
      await loginAsDevAdmin(page);
      const me = await client.getMe();
      seededPersona = await seedPersonaForDevAdmin(client, mockLlm.modelId, {
        label: "persona-card-sections",
      });
      seededDelivery = await seedDeliveryForDevAdmin(client, seededPersona.personaId, {
        label: "persona-card-sections",
      });
      seedConversation(me.id, {
        title: "sections fresh chat",
        personaIds: [seededPersona.personaId],
        minutesAgo: 5,
      });
      seedConversation(me.id, {
        title: "sections old chat",
        personaIds: [seededPersona.personaId],
        minutesAgo: 60 * 24 * 5,
      });

      await page.reload();
      await waitForChatReady(page);
      const expand = page.getByRole("button", {
        name: `Expand persona ${seededPersona.personaName}`,
      });
      await expect(async () => {
        if (await expand.isVisible()) await expand.click({ timeout: 2000 });
        await expect(page.getByTestId("workforce-skills-toggle")).toBeVisible({ timeout: 2000 });
      }).toPass({ timeout: 15000 });

      // Order, top to bottom.
      const y = async (loc: ReturnType<typeof page.getByTestId>) =>
        (await loc.first().boundingBox())?.y ?? Number.NaN;
      const header = page.getByRole("button", {
        name: `Collapse persona ${seededPersona.personaName}`,
      });
      const ys = [
        await y(header),
        await y(page.getByTestId("workforce-recent")),
        await y(page.getByTestId("workforce-automations")),
        await y(page.getByTestId("workforce-skills")),
      ];
      expect(ys.every(Number.isFinite)).toBe(true);
      expect([...ys].sort((a, b) => a - b)).toEqual(ys);

      // Recent conversations lists both chats (no History); every
      // section is open by default.
      const recentList = page.getByTestId("workforce-recent");
      await expect(recentList.getByText("sections fresh chat")).toBeVisible();
      await expect(recentList.getByText("sections old chat")).toBeVisible();
      for (const id of ["workforce-recent", "workforce-automations", "workforce-skills"]) {
        await expect(page.getByTestId(`${id}-toggle`)).toHaveAttribute("aria-expanded", "true");
      }

      // Skills is open by default; collapse it, reload, it stays collapsed.
      const skills = page.getByTestId("workforce-skills-toggle");
      await expect(skills).toHaveAttribute("aria-expanded", "true");
      await skills.click();
      await expect(skills).toHaveAttribute("aria-expanded", "false");
      await expect(page.getByTestId("workforce-skills-list")).toBeHidden();
      await page.reload();
      await waitForChatReady(page);
      const expandAgain = page.getByRole("button", {
        name: `Expand persona ${seededPersona.personaName}`,
      });
      await expect(async () => {
        if (await expandAgain.isVisible()) await expandAgain.click({ timeout: 2000 });
        await expect(page.getByTestId("workforce-skills-toggle")).toBeVisible({ timeout: 2000 });
      }).toPass({ timeout: 15000 });
      await expect(page.getByTestId("workforce-skills-toggle")).toHaveAttribute(
        "aria-expanded",
        "false"
      );
      await expect(page.getByTestId("workforce-skills-list")).toBeHidden();
    } finally {
      await client.deleteAllConversations().catch(() => {});
      await seededDelivery?.cleanup();
      await seededPersona?.cleanup();
      await mockLlm.cleanup();
    }
  });
});
