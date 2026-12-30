import { expect, test } from "@playwright/test";
import { adminApiClient } from "../../admin/e2e/fixtures/adminApi";
import { pointModelAtMockLlm } from "../../admin/e2e/fixtures/mockLlm";
import { loginAsDevAdmin, waitForChatReady } from "./fixtures/login";
import { getMockModelId } from "./fixtures/mockModel";
import { type SeededPersona, seedPersonaForDevAdmin } from "./fixtures/seedPersonas";
import { sendMessage } from "./fixtures/sendMessage";

/**
 * The ⋯ menu under each message, end to end in the employee web app on the shared
 * mock LLM: hovering shows it, Copy puts the raw Markdown of an answer (and the
 * text of the employee's own message) on the clipboard, and Branch opens a new
 * conversation holding the history, with its "(branch)" title and the sidebar
 * breadcrumb while the original stays as it was. Set `E2E_SHOTS_DIR` to also
 * write screenshots of both menus open, in both themes.
 */
for (const theme of ["light", "dark"] as const) {
  test(`copy and branch from the message menus (${theme})`, async ({ page, context }) => {
    await context.grantPermissions(["clipboard-read", "clipboard-write"]);
    await page.addInitScript((t) => localStorage.setItem("collhive_web_theme", t), theme);
    const shots = process.env.E2E_SHOTS_DIR;
    const client = adminApiClient();
    const mockLlm = await pointModelAtMockLlm(client, ["supervisor"]);
    let seeded: SeededPersona | undefined;
    const suffix = `${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
    const answer = `## Plan ${suffix}\n\n- **first** item\n- second item`;
    const question = `What is **due** ${suffix}?`;

    try {
      const mockModelId = await getMockModelId(client);
      await loginAsDevAdmin(page);
      await client.deleteAllConversations().catch(() => {});
      seeded = await seedPersonaForDevAdmin(client, mockModelId, { label: "menu" });

      await page.goto("/");
      await waitForChatReady(page);
      mockLlm.script([{ type: "text", content: answer, chunkSize: 24 }]);
      const composer = page.getByPlaceholder("Message…");
      await sendMessage(page, composer, question);

      const bubble = page.getByTestId("assistant-bubble");
      await expect(bubble.getByRole("heading", { name: `Plan ${suffix}` })).toBeVisible({
        timeout: 20000,
      });

      // Give the conversation its name (the generated one comes later), so the
      // branch's title and breadcrumb read from a real one.
      const title = `Quarterly plan ${suffix}`;
      const [source] = await client.listConversations();
      await client.patchConversation(source.id, { title });
      await page.reload();
      await waitForChatReady(page);
      await expect(bubble.getByRole("heading", { name: `Plan ${suffix}` })).toBeVisible({
        timeout: 20000,
      });

      const answerMenu = page.getByTestId("answer-menu");
      const userMenu = page.getByTestId("user-message-menu");
      const answerTrigger = answerMenu.getByRole("button", { name: "Message options" });
      const userTrigger = userMenu.getByRole("button", { name: "Message options" });

      // Faded out until the pointer is over the message.
      await page.mouse.move(2, 2);
      await expect(answerTrigger).toHaveCSS("opacity", "0");
      await bubble.hover();
      await expect(answerTrigger).toHaveCSS("opacity", "1");

      // The answer's menu: Copy, then Branch; Copy puts the raw Markdown on the clipboard.
      await answerTrigger.click();
      await expect(page.getByRole("menuitem")).toHaveText(["Copy", "Branch"]);
      await expect(page.getByRole("menuitem", { name: "Copy" })).toBeFocused();
      if (shots) await page.screenshot({ path: `${shots}/${theme}-answer-menu.png` });
      await page.getByRole("menuitem", { name: "Copy" }).click();
      await expect(answerTrigger).toBeFocused();
      expect(await page.evaluate(() => navigator.clipboard.readText())).toBe(answer);

      // The user's own message: Copy alone, its text as typed.
      await page.getByText(question).hover();
      await userTrigger.click();
      await expect(page.getByRole("menuitem")).toHaveText(["Copy"]);
      if (shots) await page.screenshot({ path: `${shots}/${theme}-user-menu.png` });
      await page.getByRole("menuitem", { name: "Copy" }).click();
      expect(await page.evaluate(() => navigator.clipboard.readText())).toBe(question);

      // Branch: the new conversation opens with the history, its title and breadcrumb.
      await bubble.hover();
      await answerTrigger.click();
      await page.getByRole("menuitem", { name: "Branch" }).click();
      await expect(page.getByText(`${title} (branch)`)).toBeVisible({ timeout: 15000 });
      await expect(page.getByText(`Branched from ${title}`)).toBeVisible();
      await expect(page.getByText(question)).toBeVisible();
      await expect(page.getByTestId("assistant-bubble").getByRole("heading")).toHaveText(
        `Plan ${suffix}`
      );
      if (shots) await page.screenshot({ path: `${shots}/${theme}-branch-opened.png` });

      // The original is untouched: still there, not marked, with the same answer.
      const conversations = await client.listConversations();
      expect(conversations).toHaveLength(2);
      const original = conversations.find((c) => !c.branched_from_conversation_id);
      const branch = conversations.find((c) => c.branched_from_conversation_id);
      expect(branch?.branched_from_conversation_id).toBe(original?.id);
      expect(original?.message_count).toBe(2);
      expect(branch?.message_count).toBe(2);
    } finally {
      await client.deleteAllConversations().catch(() => {});
      await seeded?.cleanup();
      await mockLlm.restore();
    }
  });
}
