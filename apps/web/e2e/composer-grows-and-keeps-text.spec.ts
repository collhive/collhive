import { expect, test } from "@playwright/test";
import { adminApiClient } from "../../admin/e2e/fixtures/adminApi";
import { setUpMockLlmProvider } from "../../admin/e2e/fixtures/mockLlm";
import { loginAsDevAdmin, waitForChatReady } from "./fixtures/login";
import { expandWorkforcePersona } from "./fixtures/personaPicker";
import { seedConversation } from "./fixtures/seedConversation";
import { devAdminUserId, seedPersonaForDevAdmin } from "./fixtures/seedPersonas";

/**
 * The composer's field grows with the draft up to ~6 lines (120px),
 * then scrolls; its text is kept per conversation in this
 * browser: a switch and back, and a reload, bring it back.
 */
test.describe("composer grows and keeps its text", () => {
  test("grows with a multi-line draft, caps at 138px; the text survives a switch and a reload", async ({
    page,
  }) => {
    const client = adminApiClient();
    const mockLlm = await setUpMockLlmProvider(client);
    let persona: Awaited<ReturnType<typeof seedPersonaForDevAdmin>> | undefined;
    try {
      await client.deleteAllConversations().catch(() => {});
      await page.setViewportSize({ width: 1280, height: 800 });
      await loginAsDevAdmin(page);
      const userId = await devAdminUserId(client);
      persona = await seedPersonaForDevAdmin(client, mockLlm.modelId, {
        label: "composer-grows-and-keeps-text",
      });
      seedConversation(userId, {
        title: "Conversation Alpha",
        personaIds: [persona.personaId],
        minutesAgo: 2,
      });
      seedConversation(userId, {
        title: "Conversation Beta",
        personaIds: [persona.personaId],
        minutesAgo: 1,
      });
      await page.reload();
      await waitForChatReady(page);
      await expandWorkforcePersona(page, persona.personaName);

      const field = page.locator("textarea.chat-input");
      await page.getByText("Conversation Alpha").click();
      await expect(field).toBeEnabled();
      const oneLine = (await field.boundingBox())?.height ?? 0;
      expect(oneLine).toBeGreaterThan(30);

      // Three lines: taller than one, under the cap, nothing scrolls yet.
      await field.click();
      await field.pressSequentially("alpha one");
      await field.press("Shift+Enter");
      await field.pressSequentially("alpha two");
      await field.press("Shift+Enter");
      await field.pressSequentially("alpha three");
      const three = (await field.boundingBox())?.height ?? 0;
      expect(three).toBeGreaterThan(oneLine + 20);
      expect(three).toBeLessThanOrEqual(138);

      // A fourth line grows it; deleting that line (not all the text) shrinks it back.
      await field.press("Shift+Enter");
      await field.pressSequentially("alpha 4");
      const four = (await field.boundingBox())?.height ?? 0;
      expect(four).toBeGreaterThan(three + 10);
      for (let i = 0; i < "\nalpha 4".length; i++) await field.press("Backspace");
      expect(Math.round((await field.boundingBox())?.height ?? 0)).toBe(Math.round(three));

      // Past six lines: capped at 138px (120px of text plus padding and border), and it scrolls with the caret kept in view.
      for (let i = 4; i <= 12; i++) {
        await field.press("Shift+Enter");
        await field.pressSequentially(`alpha ${i}`);
      }
      const capped = (await field.boundingBox())?.height ?? 0;
      expect(Math.round(capped)).toBe(138);
      expect(await field.evaluate((el) => el.scrollHeight > el.clientHeight)).toBe(true);
      expect(
        await field.evaluate((el) => el.scrollTop + el.clientHeight >= el.scrollHeight - 2)
      ).toBe(true);

      // Another conversation has its own (empty) one-line composer; Alpha's is kept.
      await page.getByText("Conversation Beta").click();
      await expect(field).toHaveValue("");
      expect(Math.round((await field.boundingBox())?.height ?? 0)).toBe(Math.round(oneLine));
      await field.fill("beta draft");
      await page.getByText("Conversation Alpha").click();
      await expect(field).toHaveValue(/^alpha one\nalpha two\nalpha three\n/);
      expect(Math.round((await field.boundingBox())?.height ?? 0)).toBe(138);

      // A reload keeps both.
      await page.reload();
      await waitForChatReady(page);
      await expandWorkforcePersona(page, persona.personaName);
      await page.getByText("Conversation Alpha").click();
      await expect(field).toHaveValue(/^alpha one\nalpha two\nalpha three\n/);
      await page.getByText("Conversation Beta").click();
      await expect(field).toHaveValue("beta draft");

      // Clearing returns it to one line and removes the stored entry.
      await field.fill("");
      expect(Math.round((await field.boundingBox())?.height ?? 0)).toBe(Math.round(oneLine));
      const stored = await page.evaluate(
        () => JSON.parse(localStorage.getItem("collhive.user-settings") ?? "{}").composerText ?? {}
      );
      expect(Object.values(stored)).not.toContain("beta draft");
    } finally {
      await client.deleteAllConversations().catch(() => {});
      await persona?.cleanup();
      await mockLlm.cleanup();
    }
  });
});
