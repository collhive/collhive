import { expect, test } from "@playwright/test";
import { adminApiClient } from "../../admin/e2e/fixtures/adminApi";
import { pointModelAtMockLlm } from "../../admin/e2e/fixtures/mockLlm";
import { loginAsDevAdmin, waitForChatReady } from "./fixtures/login";
import { getMockModelId } from "./fixtures/mockModel";
import { type SeededPersona, seedPersonaForDevAdmin } from "./fixtures/seedPersonas";
import { sendMessage } from "./fixtures/sendMessage";

/**
 * Reloading the page while a turn is answering: the turn is running
 * again, the text written so far shows at once, the rest streams in from there,
 * and the finished answer shows once (no text twice).
 *
 * The shared mock LLM streams a long answer slowly; the page is reloaded after
 * the first words, then watched to the end. Each test seeds and sweeps its own
 * entities (`E2E Chat ` prefix).
 */

test.describe("reload during a running turn", () => {
  test("reload mid-answer: the text so far shows, the rest follows, nothing twice", async ({
    page,
  }) => {
    const client = adminApiClient();
    const mockLlm = await pointModelAtMockLlm(client, ["supervisor"]);
    let seeded: SeededPersona | undefined;
    const suffix = `${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
    const head = `E2E Chat reattach ${suffix}:`;
    const answer = `${head} ${"the long answer keeps being written. ".repeat(24)}The end.`;
    try {
      const mockModelId = await getMockModelId(client);
      await loginAsDevAdmin(page);
      await client.deleteAllConversations().catch(() => {});
      seeded = await seedPersonaForDevAdmin(client, mockModelId, { label: "reattach" });
      await page.goto("/");
      await waitForChatReady(page);

      // ~20 s of streaming (10 characters every 150 ms): time to reload in the middle.
      mockLlm.script([{ type: "text", content: answer, chunkSize: 10, chunkDelayMs: 150 }]);
      const composer = page.getByPlaceholder("Message…");
      await sendMessage(page, composer, "Write the long answer.");
      await expect(page.getByText(head)).toBeVisible({ timeout: 20000 });
      // Some of the answer is on screen - a few seconds in, not at its end.
      await page.waitForTimeout(1500);
      await expect(page.getByText(/The end\./)).toHaveCount(0);

      await page.reload();
      await waitForChatReady(page);

      // The turn is running again (Stop, not Send) ...
      await expect(page.getByRole("button", { name: "Stop", exact: true })).toBeVisible({
        timeout: 15000,
      });
      // ... and the text written so far is already there: the bubble shows the
      // answer's first words while the end has not been written yet.
      await expect(page.getByTestId("assistant-bubble").getByText(head)).toBeVisible({
        timeout: 15000,
      });
      // It stays there and grows: a second read of the conversation must not
      // wipe it, and what streams in afterwards must not repeat it.
      const bubble = page.getByTestId("assistant-bubble");
      const first = await bubble.innerText();
      await page.waitForTimeout(1200);
      const second = await bubble.innerText();
      expect(second).toContain(head);
      expect(second.length).toBeGreaterThanOrEqual(first.length);
      // Mid-stream (the answer is not finished, so the closing answer has not
      // replaced anything): the text so far is a prefix of the answer, with the
      // head once - not the snapshot followed by the same text again.
      const written = second.slice(second.indexOf(head)).split("\n")[0].trim();
      expect(second.split(head).length - 1).toBe(1);
      expect(written.length).toBeGreaterThan(head.length);
      expect(answer.startsWith(written)).toBe(true);
      await expect(page.getByText(/The end\./)).toHaveCount(0);

      // It goes on from there, to the whole answer.
      await expect(page.getByText(/The end\./)).toBeVisible({ timeout: 60000 });
      await expect(page.getByRole("button", { name: "Stop", exact: true })).toHaveCount(0);
      await expect(page.getByTestId("assistant-bubble")).toHaveCount(1);
      // The text is there once: what streamed after the reload did not repeat what
      // the snapshot gave, and the closing answer replaced it.
      const text = await page.getByTestId("assistant-bubble").innerText();
      expect(text.split(head).length - 1).toBe(1);
      expect(text.split("The end.").length - 1).toBe(1);
      expect(text.split("the long answer keeps being written.").length - 1).toBe(24);
    } finally {
      await client.deleteAllConversations().catch(() => {});
      await seeded?.cleanup();
      await mockLlm.restore();
    }
  });
});
