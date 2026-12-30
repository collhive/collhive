import { expect, test } from "@playwright/test";
import { adminApiClient } from "../../admin/e2e/fixtures/adminApi";
import { psql } from "../../admin/e2e/fixtures/db";
import { pointModelAtMockLlm } from "../../admin/e2e/fixtures/mockLlm";
import { loginAsDevAdmin, waitForChatReady } from "./fixtures/login";
import { getMockModelId } from "./fixtures/mockModel";
import { selectPersona } from "./fixtures/personaPicker";
import { type SeededPersona, seedPersonaForDevAdmin } from "./fixtures/seedPersonas";
import { sendMessage } from "./fixtures/sendMessage";

/**
 * A conversation with stored messages the server cannot decrypt still
 * opens: the readable messages show, each unreadable one shows one quiet
 * "This message can't be read." line, and no ↻ Retry is offered on the unreadable latest prompt.
 *
 * Two real turns are made on the shared mock LLM (the second fails, so Retry
 * is offered). The first answer and the second prompt are then re-encrypted
 * under a different key by the harness's own SQL seam (the throwaway e2e
 * database only), and the page is reloaded.
 */
test.describe("an unreadable stored message does not stop the conversation", () => {
  test("opens with the note, and offers no Retry on an unreadable prompt", async ({ page }) => {
    const client = adminApiClient();
    const mockLlm = await pointModelAtMockLlm(client, ["supervisor"]);
    let seeded: SeededPersona | undefined;
    const suffix = `${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
    const firstReply = `E2E Chat unreadable first reply ${suffix}.`;
    try {
      const mockModelId = await getMockModelId(client);
      await loginAsDevAdmin(page);
      await client.deleteAllConversations().catch(() => {});
      seeded = await seedPersonaForDevAdmin(client, mockModelId, { label: "unread" });
      await page.goto("/");
      await waitForChatReady(page);

      const composer = page.getByPlaceholder("Message…");
      await selectPersona(page, seeded.personaName);
      mockLlm.script([{ type: "text", content: firstReply }]);
      await sendMessage(page, composer, "First readable question");
      await expect(page.getByText(firstReply)).toBeVisible({ timeout: 20000 });

      mockLlm.script([
        { type: "error", status: 400, message: "mock provider refused the request" },
      ]);
      await sendMessage(page, composer, "Second question");
      await expect(page.getByRole("button", { name: "Retry" })).toBeVisible({ timeout: 30000 });

      // Damage the first answer (sequence 2) and the second prompt (sequence 3):
      // re-encrypted under a key that is not the owner's.
      const [conversationId] = (await client.listConversations({ limit: 5 })).map((c) => c.id);
      await client.patchConversation(conversationId, { title: "Unreadable chat" });
      psql(
        `UPDATE messages SET content = pgp_sym_encrypt('unreadable', 'not-the-owners-key') ` +
          `WHERE conversation_id = '${conversationId}' AND sequence IN (2, 3) AND role IN ('assistant','user');`
      );

      await page.reload();
      await waitForChatReady(page);
      const row = page.getByText("Unreadable chat").first();
      await expect(row).toBeVisible({ timeout: 15000 });
      await row.click();
      await expect(page.getByText("First readable question")).toBeVisible({ timeout: 15000 });
      await expect(page.getByTestId("unreadable-note")).toHaveCount(2);
      await expect(page.getByText("This message can't be read.").first()).toBeVisible();
      await expect(page.getByText(firstReply)).toHaveCount(0);

      // The latest prompt cannot be read: no ↻ Retry is offered on it (the server
      // would refuse it - covered by the backend frame tests).
      await expect(page.getByRole("button", { name: "Retry" })).toHaveCount(0);
      await expect(page.getByTestId("unreadable-note")).toHaveCount(2);
    } finally {
      await client.deleteAllConversations().catch(() => {});
      if (seeded) await seeded.cleanup().catch(() => {});
      await mockLlm.restore().catch(() => {});
    }
  });
});
