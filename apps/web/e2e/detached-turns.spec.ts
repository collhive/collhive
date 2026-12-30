import { expect, test } from "@playwright/test";
import { adminApiClient } from "../../admin/e2e/fixtures/adminApi";
import { pointModelAtMockLlm } from "../../admin/e2e/fixtures/mockLlm";
import { loginAsDevAdmin, waitForChatReady } from "./fixtures/login";
import { getMockModelId } from "./fixtures/mockModel";
import { type SeededPersona, seedPersonaForDevAdmin } from "./fixtures/seedPersonas";
import { sendMessage } from "./fixtures/sendMessage";

/**
 * A chat turn belongs to the server, not to the tab, end to
 * end in the employee web app on the shared mock LLM.
 *
 * 1. Send, close the page while the answer is still being written, open the
 *    conversation in a NEW page: it shows the turn still working (Stop instead
 *    of Send), follows it live, and ends with the full answer - which was
 *    saved while nobody was watching.
 * 2. Send, press Stop while the answer is streaming: the text so far is kept as
 *    a stopped answer ("You stopped this answer") with Continue and Retry;
 *    Continue finishes it (its `continue_of` link) and the answer is whole after a
 *    reload.
 *
 * Each test seeds and sweeps its own entities (`E2E Chat ` prefix).
 */

const STOPPED_NOTE = "You stopped this answer";

test.describe("detached chat turns", () => {
  test("closing the page mid-turn does not stop it: reopening shows it working, then the answer", async ({
    page,
    context,
  }) => {
    const client = adminApiClient();
    const mockLlm = await pointModelAtMockLlm(client, ["supervisor"]);
    let seeded: SeededPersona | undefined;
    const suffix = `${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
    // ~7 s of streaming: long enough to close the page and open another one in it.
    const answer = `E2E Chat detached ${suffix}: ${"the long answer keeps being written while the tab is gone. ".repeat(6)}The end.`;

    try {
      const mockModelId = await getMockModelId(client);
      await loginAsDevAdmin(page);
      await client.deleteAllConversations().catch(() => {});
      seeded = await seedPersonaForDevAdmin(client, mockModelId, { label: "detached" });

      await page.goto("/");
      await waitForChatReady(page);

      mockLlm.script([{ type: "text", content: answer, chunkSize: 10, chunkDelayMs: 150 }]);
      const composer = page.getByPlaceholder("Message…");
      await sendMessage(page, composer, "Write the long answer.");
      // The answer has started to arrive, and Stop is offered in Send's place.
      await expect(page.getByText(/E2E Chat detached/)).toBeVisible({ timeout: 20000 });
      await expect(page.getByRole("button", { name: "Stop", exact: true })).toBeVisible();
      await expect(page.getByRole("button", { name: "Send", exact: true })).toHaveCount(0);

      // The tab closes mid-turn.
      await page.close();

      // A new page in the same browser session: the turn is still running.
      const reopened = await context.newPage();
      await reopened.goto("/");
      await waitForChatReady(reopened);
      await expect(reopened.getByText("Write the long answer.")).toBeVisible({ timeout: 15000 });
      await expect(reopened.getByRole("button", { name: "Stop", exact: true })).toBeVisible({
        timeout: 15000,
      });

      // It ends with the whole answer, followed live (the last words only exist at the end).
      await expect(reopened.getByText(/The end\./)).toBeVisible({ timeout: 60000 });
      await expect(reopened.getByRole("button", { name: "Stop", exact: true })).toHaveCount(0);
      await expect(reopened.getByRole("button", { name: "Send", exact: true })).toBeVisible();
      await expect(reopened.getByTestId("assistant-bubble")).toHaveCount(1);

      // And it was saved: a reload shows the same answer, with no Retry (nothing failed).
      await reopened.reload();
      await waitForChatReady(reopened);
      await expect(reopened.getByText(/The end\./)).toBeVisible({ timeout: 15000 });
      await expect(reopened.getByRole("button", { name: "Retry" })).toHaveCount(0);
      await expect(reopened.getByRole("button", { name: "Continue" })).toHaveCount(0);
    } finally {
      await client.deleteAllConversations().catch(() => {});
      await seeded?.cleanup();
      await mockLlm.restore();
    }
  });

  test("Stop keeps the partial answer as a stopped answer; Continue finishes it", async ({
    page,
  }) => {
    const client = adminApiClient();
    const mockLlm = await pointModelAtMockLlm(client, ["supervisor"]);
    let seeded: SeededPersona | undefined;
    const suffix = `${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
    const lead = `E2E Chat detached stop ${suffix}: `;
    const answer = `${lead}${"this answer is long enough to be stopped while it streams. ".repeat(10)}`;
    const rest = " and here is how it ends.";

    try {
      const mockModelId = await getMockModelId(client);
      await loginAsDevAdmin(page);
      await client.deleteAllConversations().catch(() => {});
      seeded = await seedPersonaForDevAdmin(client, mockModelId, { label: "stop" });

      await page.goto("/");
      await waitForChatReady(page);

      // --- 1. Stop while the answer is being written -----------------------------------
      mockLlm.script([{ type: "text", content: answer, chunkSize: 10, chunkDelayMs: 200 }]);
      const composer = page.getByPlaceholder("Message…");
      await sendMessage(page, composer, "Write the long answer.");
      await expect(page.getByText(lead, { exact: false })).toBeVisible({ timeout: 20000 });
      await page.getByRole("button", { name: "Stop", exact: true }).click();

      // The text so far stays, with the stopped note, Continue and Retry; Send is back.
      await expect(page.getByText(STOPPED_NOTE)).toBeVisible({ timeout: 15000 });
      await expect(page.getByRole("button", { name: "Continue" })).toBeVisible();
      await expect(page.getByRole("button", { name: "Retry" })).toBeVisible();
      await expect(page.getByRole("button", { name: "Send", exact: true })).toBeVisible();
      const bubble = page.getByTestId("assistant-bubble");
      await expect(bubble).toHaveCount(1);
      const kept = (await bubble.textContent()) ?? "";
      expect(kept).toContain(lead);
      expect(kept.length).toBeLessThan(answer.length);

      // --- 2. it is stored that way: a reload shows the same note -----------------------
      await page.reload();
      await waitForChatReady(page);
      await expect(page.getByText(STOPPED_NOTE)).toBeVisible({ timeout: 15000 });
      await expect(page.getByRole("button", { name: "Continue" })).toBeVisible();

      // --- 3. Continue: the model carries on; one bubble, no note ------------------------
      mockLlm.script([{ type: "text", content: rest, chunkSize: 10 }]);
      await page.getByRole("button", { name: "Continue" }).click();
      await expect(page.getByText(rest.trim(), { exact: false })).toBeVisible({ timeout: 30000 });
      await expect(page.getByText(STOPPED_NOTE)).toHaveCount(0);
      await expect(page.getByTestId("assistant-bubble")).toHaveCount(1);
      await expect(page.getByRole("button", { name: "Continue" })).toHaveCount(0);

      // The whole answer is stored: it survives a reload, still one bubble.
      await page.reload();
      await waitForChatReady(page);
      await expect(page.getByText(rest.trim(), { exact: false })).toBeVisible({ timeout: 15000 });
      await expect(page.getByTestId("assistant-bubble")).toHaveCount(1);
      await expect(page.getByText(STOPPED_NOTE)).toHaveCount(0);
    } finally {
      await client.deleteAllConversations().catch(() => {});
      await seeded?.cleanup();
      await mockLlm.restore();
    }
  });
});
