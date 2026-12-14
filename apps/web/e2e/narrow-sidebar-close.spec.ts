import { expect, test } from "@playwright/test";
import { adminApiClient } from "../../admin/e2e/fixtures/adminApi";
import { setUpMockLlmProvider } from "../../admin/e2e/fixtures/mockLlm";
import { loginAsDevAdmin, waitForChatReady } from "./fixtures/login";
import { expandWorkforcePersona } from "./fixtures/personaPicker";
import { seedConversation } from "./fixtures/seedConversation";
import { devAdminUserId, seedPersonaForDevAdmin } from "./fixtures/seedPersonas";

/**
 * On a phone-width window, choosing a conversation in the sidebar
 * folds it to the 28px rail so the thread is what's on screen; `›` reopens it.
 * The fold is session-local: the stored `sidebarCollapsed` setting is not
 * written, so a reload at desktop width has the sidebar expanded again.
 */
const PHONE = { width: 390, height: 844 };
const DESKTOP = { width: 1280, height: 800 };

test.describe("narrow window folds the sidebar on choosing", () => {
  test("phone: › opens the sidebar, choosing a conversation folds it, the thread shows", async ({
    page,
  }) => {
    const client = adminApiClient();
    const mockLlm = await setUpMockLlmProvider(client);
    let persona: Awaited<ReturnType<typeof seedPersonaForDevAdmin>> | undefined;
    try {
      await client.deleteAllConversations().catch(() => {});
      await page.setViewportSize(DESKTOP);
      await loginAsDevAdmin(page);
      const userId = await devAdminUserId(client);
      persona = await seedPersonaForDevAdmin(client, mockLlm.modelId, { label: "narrow-a" });
      seedConversation(userId, { title: "Phone chat", personaIds: [persona.personaId] });

      await page.setViewportSize(PHONE);
      await page.reload();
      await waitForChatReady(page);
      // Collapsed on load at phone width (unchanged rule): open it.
      await page.getByTitle("Expand sidebar").click();
      await expandWorkforcePersona(page, persona.personaName);
      await page.getByText("Phone chat").click();

      // Folded to the rail; focus is on its button; the thread is on screen.
      await expect(page.getByTitle("Collapse sidebar")).toHaveCount(0);
      const rail = page.getByTitle("Expand sidebar");
      await expect(rail).toBeVisible();
      await expect(rail).toBeFocused();
      await expect(page.getByLabel("Message composer")).toBeVisible();
      expect((await rail.boundingBox())?.x).toBeLessThan(28);

      // › brings it back.
      await rail.click();
      await expect(page.getByTitle("Collapse sidebar")).toBeVisible();
    } finally {
      await client.deleteAllConversations().catch(() => {});
      await persona?.cleanup();
      await mockLlm.cleanup();
    }
  });

  test("the fold is not stored: a desktop reload still has the sidebar expanded", async ({
    page,
  }) => {
    const client = adminApiClient();
    const mockLlm = await setUpMockLlmProvider(client);
    let persona: Awaited<ReturnType<typeof seedPersonaForDevAdmin>> | undefined;
    try {
      await client.deleteAllConversations().catch(() => {});
      await page.setViewportSize(DESKTOP);
      await loginAsDevAdmin(page);
      const userId = await devAdminUserId(client);
      persona = await seedPersonaForDevAdmin(client, mockLlm.modelId, { label: "narrow-b" });
      seedConversation(userId, { title: "Desk chat", personaIds: [persona.personaId] });
      await page.reload();
      await waitForChatReady(page);
      await expandWorkforcePersona(page, persona.personaName);

      // Width is read at the moment of choosing: shrink, then choose.
      await page.setViewportSize(PHONE);
      await page.getByText("Desk chat").click();
      await expect(page.getByTitle("Expand sidebar")).toBeVisible();

      await page.setViewportSize(DESKTOP);
      await page.reload();
      await waitForChatReady(page);
      await expect(page.getByTitle("Collapse sidebar")).toBeVisible();
      await expect(page.getByTitle("Expand sidebar")).toHaveCount(0);
    } finally {
      await client.deleteAllConversations().catch(() => {});
      await persona?.cleanup();
      await mockLlm.cleanup();
    }
  });

  test("phone: opening with › stores nothing, a reload at phone width is the rail again", async ({
    page,
  }) => {
    const client = adminApiClient();
    const mockLlm = await setUpMockLlmProvider(client);
    let persona: Awaited<ReturnType<typeof seedPersonaForDevAdmin>> | undefined;
    try {
      await client.deleteAllConversations().catch(() => {});
      await page.setViewportSize(DESKTOP);
      await loginAsDevAdmin(page);
      const userId = await devAdminUserId(client);
      persona = await seedPersonaForDevAdmin(client, mockLlm.modelId, { label: "narrow-c" });
      seedConversation(userId, { title: "Reload chat", personaIds: [persona.personaId] });

      await page.setViewportSize(PHONE);
      await page.reload();
      await waitForChatReady(page);
      await page.getByTitle("Expand sidebar").click();
      await expandWorkforcePersona(page, persona.personaName);
      await page.getByText("Reload chat").click();
      await expect(page.getByTitle("Expand sidebar")).toBeVisible();

      await page.reload();
      await waitForChatReady(page);
      await expect(page.getByTitle("Expand sidebar")).toBeVisible();
      await expect(page.getByTitle("Collapse sidebar")).toHaveCount(0);
    } finally {
      await client.deleteAllConversations().catch(() => {});
      await persona?.cleanup();
      await mockLlm.cleanup();
    }
  });
});
