import { expect, test } from "@playwright/test";
import { adminApiClient } from "../../admin/e2e/fixtures/adminApi";
import { pointModelAtMockLlm } from "../../admin/e2e/fixtures/mockLlm";
import { loginAsDevAdmin, waitForChatReady } from "./fixtures/login";
import { getMockModelId } from "./fixtures/mockModel";
import { selectPersona } from "./fixtures/personaPicker";
import { type SeededPersona, seedPersonaForDevAdmin } from "./fixtures/seedPersonas";
import { sendMessage } from "./fixtures/sendMessage";

/**
 * "Save as draft": the composer's text saved on the server. The
 * pill survives a reload (part 1's browser-local text is cleared first, so only
 * the server can bring it back), a click loads it, a send removes it for good,
 * and its x discards it. New chat offers no save. Each test seeds and sweeps
 * its own entities.
 */
test.describe("a draft saved on the server", () => {
  test("save, reload, load, send; and discard", async ({ page }) => {
    const client = adminApiClient();
    const mockLlm = await pointModelAtMockLlm(client, ["supervisor"]);
    let seeded: SeededPersona | undefined;
    const suffix = `${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
    const reply = `E2E Chat draft first reply ${suffix}.`;
    const reply2 = `E2E Chat draft second reply ${suffix}.`;
    try {
      const mockModelId = await getMockModelId(client);
      await loginAsDevAdmin(page);
      await client.deleteAllConversations().catch(() => {});
      seeded = await seedPersonaForDevAdmin(client, mockModelId, { label: "draft" });
      await page.goto("/");
      await waitForChatReady(page);

      const field = page.locator("textarea.chat-input");
      const save = page.getByRole("button", { name: "Save as draft", exact: true });
      const pill = page.getByTestId("draft-pill");

      // New chat: text can be typed but there is nothing to save to.
      await selectPersona(page, seeded.personaName);
      await field.fill("typed in new chat");
      await expect(save).toHaveCount(0);

      // A real conversation to put the draft in.
      mockLlm.script([{ type: "text", content: reply }]);
      await field.fill("Start a conversation.");
      await field.press("Enter");
      await expect(page.getByText(reply)).toBeVisible({ timeout: 20000 });

      // Nothing typed: no button. Typed: the button, the pill, the announcement.
      await expect(save).toHaveCount(0);
      await field.fill("remember to ask about the budget for next quarter and the hiring plan");
      await expect(save).toBeVisible();
      await save.click();
      await expect(pill).toBeVisible();
      await expect(pill).toContainText("Draft: remember to ask about the budget for nex");
      await expect(pill).toContainText("…");
      await expect(page.getByRole("status").filter({ hasText: "Draft saved" })).toHaveCount(1);
      // A successful save clears the composer: the text is the draft now.
      await expect(field).toHaveValue("");
      await expect(save).toHaveCount(0);

      // Reload: only the server can bring the pill back.
      await page.reload();
      await waitForChatReady(page);
      // The most recent conversation opens by itself.
      await expect(page.getByText(reply)).toBeVisible({ timeout: 20000 });
      await expect(pill).toBeVisible();
      await expect(field).toHaveValue("");

      // Clicking the pill puts the text back in the composer (replacing what is there).
      await field.fill("something else");
      await page.getByTestId("draft-pill-load").click();
      await expect(field).toHaveValue(
        "remember to ask about the budget for next quarter and the hiring plan"
      );
      await expect(pill).toBeVisible();

      // Ctrl+S saves again (over the same draft) without the browser's dialog.
      await field.fill("second thought, saved with the keyboard");
      await field.press("Control+s");
      await expect(pill).toContainText("Draft: second thought, saved with the keyboard");
      await expect(field).toHaveValue("");

      // A send removes the draft, here and after a reload.
      mockLlm.script([{ type: "text", content: reply2 }]);
      await sendMessage(page, field, "Now the real message.");
      await expect(pill).toHaveCount(0);
      await expect(page.getByText(reply2)).toBeVisible({ timeout: 20000 });
      await page.reload();
      await waitForChatReady(page);
      await expect(page.getByText(reply2)).toBeVisible({ timeout: 20000 });
      await expect(pill).toHaveCount(0);

      // The x discards a draft, and it stays gone after a reload.
      await field.fill("a draft to throw away");
      await save.click();
      await expect(pill).toBeVisible();
      await page.getByRole("button", { name: "Discard draft", exact: true }).click();
      await expect(pill).toHaveCount(0);
      // ... with "Draft discarded · Undo" in its place; Undo brings the pill back.
      const notice = page.getByTestId("draft-discarded");
      await expect(notice).toContainText("Draft discarded");
      const undo = page.getByRole("button", { name: "Undo discard draft", exact: true });
      await expect(undo).toBeFocused();
      await undo.click();
      await expect(page.getByTestId("draft-pill-load")).toBeFocused();
      await expect(pill).toContainText("Draft: a draft to throw away");
      await expect(notice).toHaveCount(0);
      await page.reload();
      await waitForChatReady(page);
      await expect(page.getByText(reply2)).toBeVisible({ timeout: 20000 });
      await expect(pill).toContainText("Draft: a draft to throw away");
      // Discarded for good (no Undo): gone after a reload.
      await page.getByRole("button", { name: "Discard draft", exact: true }).click();
      await expect(pill).toHaveCount(0);
      await page.reload();
      await waitForChatReady(page);
      await expect(page.getByText(reply2)).toBeVisible({ timeout: 20000 });
      await expect(pill).toHaveCount(0);
    } finally {
      await client.deleteAllConversations().catch(() => {});
      await seeded?.cleanup();
      await mockLlm.restore();
    }
  });
});
