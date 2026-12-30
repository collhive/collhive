import { expect, test } from "@playwright/test";
import { adminApiClient } from "../../admin/e2e/fixtures/adminApi";
import { pointModelAtMockLlm } from "../../admin/e2e/fixtures/mockLlm";
import { loginAsDevAdmin, waitForChatReady } from "./fixtures/login";
import { getMockModelId } from "./fixtures/mockModel";
import { type SeededPersona, seedPersonaForDevAdmin } from "./fixtures/seedPersonas";
import { sendMessage } from "./fixtures/sendMessage";

/**
 * The composer's prompt history, end to end in the employee web app on the
 * shared mock LLM: send two prompts, walk back with ArrowUp (and forward, restoring what
 * was typed), then open the search with Ctrl+K, filter and pick the older prompt.
 *
 * Each test seeds and sweeps its own entities (`E2E Chat ` prefix).
 */

test.describe("prompt history in the composer", () => {
  test("↑ walks back, ↓ forward and restores; Ctrl+K searches and picks", async ({ page }) => {
    const client = adminApiClient();
    const mockLlm = await pointModelAtMockLlm(client, ["supervisor"]);
    let seeded: SeededPersona | undefined;
    const suffix = `${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
    const first = `E2E Chat history alpha question ${suffix}`;
    const second = `E2E Chat history beta question ${suffix}`;

    try {
      const mockModelId = await getMockModelId(client);
      await loginAsDevAdmin(page);
      await client.deleteAllConversations().catch(() => {});
      seeded = await seedPersonaForDevAdmin(client, mockModelId, { label: "history" });

      await page.goto("/");
      await waitForChatReady(page);

      const field = page.locator("textarea.chat-input");
      for (const [prompt, reply] of [
        [first, `E2E Chat history reply one ${suffix}`],
        [second, `E2E Chat history reply two ${suffix}`],
      ]) {
        mockLlm.script([{ type: "text", content: reply }]);
        await sendMessage(page, field, prompt);
        await expect(page.getByText(reply)).toBeVisible({ timeout: 20000 });
      }

      // The walk: ArrowUp puts the newest prompt in the box, again the one before.
      await field.fill("half typed");
      await field.press("ArrowUp");
      await expect(field).toHaveValue(second);
      await field.press("ArrowUp");
      await expect(field).toHaveValue(first);
      // Forward again, and past the newest the typed text comes back.
      await field.press("ArrowDown");
      await expect(field).toHaveValue(second);
      await field.press("ArrowDown");
      await expect(field).toHaveValue("half typed");

      // The search: Ctrl+K opens the listbox, typing filters, Enter picks.
      await field.fill("");
      await field.press("Control+k");
      const search = page.getByTestId("prompt-history-search");
      await expect(search).toBeFocused();
      const list = page.getByRole("listbox", { name: "Prompts you sent before" });
      await expect(list.getByRole("option")).toHaveCount(2);
      await search.fill("alpha");
      await expect(list.getByRole("option")).toHaveCount(1);
      await expect(page.getByTestId("prompt-history-status")).toHaveText("1 prompt");
      await search.press("Enter");
      await expect(page.getByTestId("prompt-history")).toHaveCount(0);
      await expect(field).toHaveValue(first);
      await expect(field).toBeFocused();
      // Picking sent nothing.
      await expect(page.locator(".chat-ububble")).toHaveCount(2);
    } finally {
      await client.deleteAllConversations().catch(() => {});
      await seeded?.cleanup();
      await mockLlm.restore();
    }
  });
});
