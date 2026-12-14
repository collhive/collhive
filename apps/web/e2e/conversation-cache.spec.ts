import { expect, test } from "@playwright/test";
import { adminApiClient } from "../../admin/e2e/fixtures/adminApi";
import { pointModelAtMockLlm } from "../../admin/e2e/fixtures/mockLlm";
import { loginAsDevAdmin, waitForChatReady } from "./fixtures/login";
import { getMockModelId } from "./fixtures/mockModel";
import { selectPersona } from "./fixtures/personaPicker";
import { type SeededPersona, seedPersonaForDevAdmin } from "./fixtures/seedPersonas";
import { sendMessage } from "./fixtures/sendMessage";

/**
 * Switching back to a conversation opened earlier in this page session
 * paints its messages at once (no "Loading conversation…" at any moment), then
 * the whole conversation is read again in the background and a reply added
 * meanwhile appears; Send is held until that read lands, with the typed text
 * kept.
 *
 * Two real conversations are made with real turns on the shared mock LLM, then
 * the page is reloaded so its in-memory cache starts empty: the most recent
 * conversation opens by itself (read 1), the other is opened (a miss), and the
 * first is opened again (a hit). Its second read is delayed, and a reply is
 * added to its body, by a route on the page - the "reply added while away".
 * Each test seeds and sweeps its own entities (`E2E Chat ` prefix).
 */
test.describe("a conversation opened before paints from the cache", () => {
  test("A, B, A again: no loading flash, the new reply appears after the re-read, Send waits", async ({
    page,
  }) => {
    const client = adminApiClient();
    const mockLlm = await pointModelAtMockLlm(client, ["supervisor"]);
    let seeded: SeededPersona | undefined;
    const suffix = `${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
    const replyA = `E2E Chat cache reply about alpha ${suffix}.`;
    const replyB = `E2E Chat cache reply about beta ${suffix}.`;
    const addedWhileAway = `E2E Chat cache reply added while away ${suffix}.`;
    try {
      const mockModelId = await getMockModelId(client);
      await loginAsDevAdmin(page);
      await client.deleteAllConversations().catch(() => {});
      seeded = await seedPersonaForDevAdmin(client, mockModelId, { label: "cache" });
      await page.goto("/");
      await waitForChatReady(page);

      // Conversation A (alpha), then conversation B (beta, the most recent).
      const composer = page.getByPlaceholder("Message…");
      await selectPersona(page, seeded.personaName);
      mockLlm.script([{ type: "text", content: replyA }]);
      await composer.fill("Tell me about alpha.");
      await composer.press("Enter");
      await expect(page.getByText(replyA)).toBeVisible({ timeout: 20000 });
      await page.getByRole("button", { name: "+ New", exact: true }).click();
      await selectPersona(page, seeded.personaName);
      mockLlm.script([{ type: "text", content: replyB }]);
      await sendMessage(page, page.getByPlaceholder("Message…"), "Tell me about beta.");
      await expect(page.getByText(replyB)).toBeVisible({ timeout: 20000 });

      const rows = await client.listConversations({ limit: 50 });
      const beta = rows[0];
      const alpha = rows[1];
      await client.patchConversation(alpha.id, { title: "cache Alpha" });
      await client.patchConversation(beta.id, { title: "cache Beta" });

      // A fresh page: the cache is empty. Beta opens by itself (read 1 of beta).
      await page.reload();
      await waitForChatReady(page);
      await expect(page.getByText(replyB)).toBeVisible({ timeout: 15000 });
      await page.getByText("cache Alpha").first().click();
      await expect(page.getByText(replyA)).toBeVisible({ timeout: 15000 });
      await expect(page.getByText(replyB)).toHaveCount(0);

      // Beta's next read is slow and its body gains a reply (the server moved on).
      const betaReads: number[] = [];
      await page.route(new RegExp(`/api/conversations/${beta.id}(\\?.*)?$`), async (route) => {
        if (route.request().method() !== "GET") return route.continue();
        betaReads.push(Date.now());
        const response = await route.fetch();
        const body = await response.json();
        await new Promise((r) => setTimeout(r, 2500));
        const last = body.messages[body.messages.length - 1];
        body.messages.push(
          {
            ...last,
            id: `${last.id}-new-u`,
            sequence: last.sequence + 1,
            role: "user",
            content: "And once more?",
          },
          { ...last, id: `${last.id}-new-a`, sequence: last.sequence + 2, content: addedWhileAway }
        );
        await route.fulfill({ response, json: body });
      });

      // Watch the DOM for the loading placeholder from now on.
      await page.evaluate(() => {
        (window as unknown as { __sawLoading: boolean }).__sawLoading = false;
        new MutationObserver(() => {
          if (document.body.innerText.includes("Loading conversation…")) {
            (window as unknown as { __sawLoading: boolean }).__sawLoading = true;
          }
        }).observe(document.body, { childList: true, subtree: true, characterData: true });
      });

      await page.getByText("cache Beta").first().click();
      // At once - well inside the 2.5 s the read is held for.
      await expect(page.getByText(replyB)).toBeVisible({ timeout: 1000 });
      await expect(page.getByText(addedWhileAway)).toHaveCount(0);
      await expect(page.getByText("Loading conversation…")).toHaveCount(0);

      // Send is held while the re-read runs: the text is kept, nothing goes out.
      const field = page.locator("textarea.chat-input");
      await field.fill("typed while waiting");
      const send = page.getByRole("button", { name: "Send", exact: true });
      await expect(send).toBeDisabled();
      await expect(send).toHaveAccessibleDescription(/Refreshing this conversation/);
      await field.press("Enter");
      await expect(field).toHaveValue("typed while waiting");

      // The re-read lands: the reply added while away appears, Send is free.
      await expect(page.getByText(addedWhileAway)).toBeVisible({ timeout: 10000 });
      await expect(page.getByText(replyB)).toBeVisible();
      await expect(send).toBeEnabled();
      await expect(field).toHaveValue("typed while waiting");
      expect(betaReads).toHaveLength(1);
      expect(
        await page.evaluate(() => (window as unknown as { __sawLoading: boolean }).__sawLoading)
      ).toBe(false);
    } finally {
      await page.unroute(/.*/).catch(() => {});
      await client.deleteAllConversations().catch(() => {});
      await seeded?.cleanup();
      await mockLlm.restore();
    }
  });
});
