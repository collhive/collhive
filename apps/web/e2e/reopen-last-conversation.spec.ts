import { expect, type Page, test } from "@playwright/test";
import { adminApiClient } from "../../admin/e2e/fixtures/adminApi";
import { pointModelAtMockLlm } from "../../admin/e2e/fixtures/mockLlm";
import { loginAsDevAdmin, waitForChatReady } from "./fixtures/login";
import { getMockModelId } from "./fixtures/mockModel";
import { selectPersona } from "./fixtures/personaPicker";
import { type SeededPersona, seedPersonaForDevAdmin } from "./fixtures/seedPersonas";
import { sendMessage } from "./fixtures/sendMessage";

/**
 * A reload reopens the conversation the user was last in (per device),
 * not always the most recent one: the remembered conversation wins; one that
 * was deleted meanwhile falls back to the most recent; a blank New chat is
 * remembered too. Two real conversations are made with real turns on the shared
 * mock LLM (alpha first, beta the most recent), then the page is reloaded.
 * Each test seeds and sweeps its own entities (`E2E Chat ` prefix).
 */
async function withTwoConversations(
  page: Page,
  body: (ctx: {
    replyAlpha: string;
    replyBeta: string;
    alphaId: string;
    betaId: string;
  }) => Promise<void>
) {
  const client = adminApiClient();
  const mockLlm = await pointModelAtMockLlm(client, ["supervisor"]);
  let seeded: SeededPersona | undefined;
  const suffix = `${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
  const replyAlpha = `E2E Chat reopen reply about alpha ${suffix}.`;
  const replyBeta = `E2E Chat reopen reply about beta ${suffix}.`;
  try {
    const mockModelId = await getMockModelId(client);
    await loginAsDevAdmin(page);
    await client.deleteAllConversations().catch(() => {});
    seeded = await seedPersonaForDevAdmin(client, mockModelId, { label: "reopen" });
    await page.goto("/");
    await waitForChatReady(page);

    await selectPersona(page, seeded.personaName);
    mockLlm.script([{ type: "text", content: replyAlpha }]);
    await page.getByPlaceholder("Message…").fill("Tell me about alpha.");
    await page.getByPlaceholder("Message…").press("Enter");
    await expect(page.getByText(replyAlpha)).toBeVisible({ timeout: 20000 });
    await page.getByRole("button", { name: "+ New", exact: true }).click();
    await selectPersona(page, seeded.personaName);
    mockLlm.script([{ type: "text", content: replyBeta }]);
    await sendMessage(page, page.getByPlaceholder("Message…"), "Tell me about beta.");
    await expect(page.getByText(replyBeta)).toBeVisible({ timeout: 20000 });

    const rows = await client.listConversations({ limit: 50 });
    const beta = rows[0];
    const alpha = rows[1];
    await client.patchConversation(alpha.id, { title: "reopen Alpha" });
    await client.patchConversation(beta.id, { title: "reopen Beta" });
    await body({ replyAlpha, replyBeta, alphaId: alpha.id, betaId: beta.id });
  } finally {
    await client.deleteAllConversations().catch(() => {});
    await seeded?.cleanup();
    await mockLlm.restore();
  }
}

test.describe("a reload reopens the conversation the user was last in", () => {
  test("opens the older conversation, reloads, and sees it (not the most recent)", async ({
    page,
  }) => {
    await withTwoConversations(page, async ({ replyAlpha, replyBeta }) => {
      await page.reload();
      await waitForChatReady(page);
      // Alpha is remembered only after a switch; beta is where the page is.
      await page.getByText("reopen Alpha").first().click();
      await expect(page.getByText(replyAlpha)).toBeVisible({ timeout: 15000 });
      await page.reload();
      await waitForChatReady(page);
      await expect(page.getByText(replyAlpha)).toBeVisible({ timeout: 15000 });
      await expect(page.getByText(replyBeta)).toHaveCount(0);
    });
  });

  test("a conversation deleted in the meantime falls back to the most recent", async ({ page }) => {
    const client = adminApiClient();
    await withTwoConversations(page, async ({ replyAlpha, replyBeta, alphaId }) => {
      await page.reload();
      await waitForChatReady(page);
      await page.getByText("reopen Alpha").first().click();
      await expect(page.getByText(replyAlpha)).toBeVisible({ timeout: 15000 });
      // Deleted while this device is not looking (an open page would itself
      // move to New chat on the delete frame, and remember that).
      await page.goto("about:blank");
      await client.deleteConversation(alphaId);
      await page.goto("/");
      await waitForChatReady(page);
      await expect(page.getByText(replyBeta)).toBeVisible({ timeout: 15000 });
      await expect(page.getByText(replyAlpha)).toHaveCount(0);
    });
  });

  test("a blank New chat is remembered: the reload reopens New chat", async ({ page }) => {
    await withTwoConversations(page, async ({ replyAlpha, replyBeta }) => {
      await page.reload();
      await waitForChatReady(page);
      await expect(page.getByText(replyBeta)).toBeVisible({ timeout: 15000 });
      await page.getByRole("button", { name: "+ New", exact: true }).click();
      await expect(page.getByTestId("persona-selector")).toBeVisible();
      await page.reload();
      await waitForChatReady(page);
      await expect(page.getByTestId("persona-selector")).toBeVisible({ timeout: 15000 });
      await expect(page.getByText(replyBeta)).toHaveCount(0);
      await expect(page.getByText(replyAlpha)).toHaveCount(0);
    });
  });
});
