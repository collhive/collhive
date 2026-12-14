import { expect, type Page, test } from "@playwright/test";
import { adminApiClient } from "../../admin/e2e/fixtures/adminApi";
import { setUpMockLlmProvider } from "../../admin/e2e/fixtures/mockLlm";
import { loginAsDevAdmin, waitForChatReady } from "./fixtures/login";
import { expandWorkforcePersona } from "./fixtures/personaPicker";
import { seedConversation } from "./fixtures/seedConversation";
import { devAdminUserId, seedPersonaForDevAdmin } from "./fixtures/seedPersonas";

/**
 * Rename a conversation from its sidebar row. The pencil turns the
 * title into an inline field; Enter saves (and the new name survives a
 * reload, since it is stored server-side), Esc cancels, an empty name cannot
 * be saved. No modal.
 */
function rowOf(page: Page, title: string) {
  return page.getByRole("button", { name: new RegExp(title) }).locator("xpath=..");
}

test.describe("rename a conversation", () => {
  test("pencil, Enter saves, reload keeps it, Esc cancels, empty is refused", async ({ page }) => {
    const client = adminApiClient();
    const mockLlm = await setUpMockLlmProvider(client);
    let persona: Awaited<ReturnType<typeof seedPersonaForDevAdmin>> | undefined;

    try {
      await client.deleteAllConversations().catch(() => {});
      await loginAsDevAdmin(page);
      const userId = await devAdminUserId(client);
      persona = await seedPersonaForDevAdmin(client, mockLlm.modelId, {
        label: "rename-conversation",
      });
      seedConversation(userId, { title: "Before rename", personaIds: [persona.personaId] });
      seedConversation(userId, { title: "Untouched row", personaIds: [persona.personaId] });

      await page.reload();
      await waitForChatReady(page);
      await expandWorkforcePersona(page, persona.personaName);

      // Pencil -> inline field, text selected; Enter saves.
      let row = rowOf(page, "Before rename");
      await row.hover();
      await row.getByRole("button", { name: "Rename conversation" }).click();
      const field = page.getByRole("textbox", { name: "Conversation title" });
      await expect(field).toBeFocused();
      await expect(page.getByRole("dialog")).toHaveCount(0);
      await page.keyboard.type("  My quarterly plan  ");
      await page.keyboard.press("Enter");
      await expect(field).toHaveCount(0);
      await expect(page.getByText("My quarterly plan")).toBeVisible();
      await expect(page.getByText("Before rename")).toHaveCount(0);

      // Stored server-side, trimmed.
      await expect
        .poll(async () => (await client.listConversations({ limit: 50 })).map((c) => c.title))
        .toContain("My quarterly plan");

      // Survives a reload.
      await page.reload();
      await waitForChatReady(page);
      await expandWorkforcePersona(page, persona.personaName);
      await expect(page.getByText("My quarterly plan")).toBeVisible();

      // Esc cancels: the name is unchanged.
      row = rowOf(page, "Untouched row");
      await row.hover();
      await row.getByRole("button", { name: "Rename conversation" }).click();
      await page.keyboard.type("Should not stick");
      await page.keyboard.press("Escape");
      await expect(page.getByRole("textbox", { name: "Conversation title" })).toHaveCount(0);
      await expect(page.getByText("Untouched row")).toBeVisible();
      await expect(page.getByText("Should not stick")).toHaveCount(0);

      // An empty name cannot be saved.
      row = rowOf(page, "Untouched row");
      await row.hover();
      await row.getByRole("button", { name: "Rename conversation" }).click();
      await page.keyboard.press("Backspace");
      await expect(page.getByRole("button", { name: "Save name" })).toBeDisabled();
      await page.keyboard.press("Escape");
      await expect(page.getByText("Untouched row")).toBeVisible();
    } finally {
      await client.deleteAllConversations().catch(() => {});
      await persona?.cleanup();
      await mockLlm.cleanup();
    }
  });
});
