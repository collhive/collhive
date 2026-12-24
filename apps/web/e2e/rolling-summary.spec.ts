import { expect, test } from "@playwright/test";
import { adminApiClient } from "../../admin/e2e/fixtures/adminApi";
import { pointModelAtMockLlm } from "../../admin/e2e/fixtures/mockLlm";
import { loginAsDevAdmin, waitForChatReady } from "./fixtures/login";
import { getMockModelId } from "./fixtures/mockModel";
import { type SeededPersona, seedPersonaForDevAdmin } from "./fixtures/seedPersonas";
import { sendMessage } from "./fixtures/sendMessage";

/**
 * The rolling conversation summary, end to end in the employee web app on
 * the shared mock LLM.
 *
 * A long conversation over a small history cap: the turn whose history would
 * leave messages out first asks the "Conversation summary" model (here the mock)
 * to summarise them, the thread draws "Earlier messages were summarised to keep
 * this conversation going" at that prompt, "Show summary" reveals the summary,
 * and the NEXT request to the model carries the summary as one block marked as
 * an automatic summary. A later update rewrites the summary without drawing the
 * line again.
 *
 * The mock serves the persona's answer and the summariser from the same queue, in
 * the order the requests arrive: the summary request first, then the answer.
 */

const BLOCK_HEAD = "An automatic summary of the earlier messages in this conversation";

type Sent = { role?: string; content?: unknown }[];

function userContents(request: unknown): string[] {
  const messages = ((request as { messages?: Sent }).messages ?? []) as Sent;
  return messages.filter((m) => m.role === "user").map((m) => String(m.content));
}

test.describe("a rolling summary keeps the start of a long chat", () => {
  test("summarises what no longer fits, shows the line once, sends the summary block", async ({
    page,
  }) => {
    const client = adminApiClient();
    const mockLlm = await pointModelAtMockLlm(client, ["supervisor", "summary"]);
    const priorCap = (await client.admin.getSystemConfig()).history_max_tokens;
    let seeded: SeededPersona | undefined;
    const suffix = `${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
    // ~150 tokens each at the default 4 characters per token.
    const filler = " lorem ipsum dolor sit amet".repeat(22);
    const answer = (n: number) => `E2E Chat summary answer ${n} ${suffix}.${filler}`;
    const summary1 = `E2E Chat summary FIRST SUMMARY ${suffix}: the user is planning a launch.`;
    const summary2 = `E2E Chat summary SECOND SUMMARY ${suffix}: the launch plan now has a budget.`;

    try {
      // Small enough that two answers overflow it, large enough that one turn fits.
      await client.admin.patchSystemConfig({ history_max_tokens: 250 });
      const mockModelId = await getMockModelId(client);
      await loginAsDevAdmin(page);
      await client.deleteAllConversations().catch(() => {});
      seeded = await seedPersonaForDevAdmin(client, mockModelId, { label: "summary" });

      await page.goto("/");
      await waitForChatReady(page);
      const composer = () => page.getByPlaceholder("Message…");
      const ask = async (text: string) => {
        // Send is enabled only once the previous turn has closed.
        await sendMessage(page, composer(), text);
      };

      // --- 1. two turns that fit: no summary yet --------------------------------------
      mockLlm.script([{ type: "text", content: answer(1), chunkSize: 400 }]);
      await ask("summary question one");
      await expect(page.getByText(`answer 1 ${suffix}`)).toBeVisible({ timeout: 20000 });
      mockLlm.script([{ type: "text", content: answer(2), chunkSize: 400 }]);
      await ask("summary question two");
      await expect(page.getByText(`answer 2 ${suffix}`)).toBeVisible({ timeout: 20000 });
      await expect(page.getByTestId("summary-note")).toHaveCount(0);
      const before = mockLlm.requests().length;

      // --- 2. the third turn's history no longer fits: summarise, then answer ----------
      mockLlm.script([
        { type: "text", content: summary1 },
        { type: "text", content: answer(3), chunkSize: 400 },
      ]);
      await ask("summary question three");
      await expect(page.getByText(`answer 3 ${suffix}`)).toBeVisible({ timeout: 30000 });
      const note = page.getByTestId("summary-note");
      await expect(note).toHaveCount(1);
      await expect(note).toContainText(
        "Earlier messages were summarised to keep this conversation going"
      );
      // The line sits at the prompt that triggered it, between it and its answer.
      const turnThree = page.getByText("summary question three");
      const order = await page.evaluate(
        ([promptText]) => {
          const text = document.body.innerText;
          return [
            text.indexOf(promptText),
            text.indexOf("Earlier messages were summarised"),
            text.indexOf("answer 3"),
          ];
        },
        ["summary question three"]
      );
      await expect(turnThree).toBeVisible();
      expect(order[0]).toBeGreaterThan(-1);
      expect(order[1]).toBeGreaterThan(order[0]);
      expect(order[2]).toBeGreaterThan(order[1]);

      // Two model requests were made: the summary, then the answer with it.
      const requests = mockLlm.requests().slice(before);
      expect(requests).toHaveLength(2);
      const [summaryRequest, answerRequest] = requests;
      const summaryPrompt = userContents(summaryRequest).join("\n");
      expect(summaryPrompt).toContain("Current summary:");
      expect(summaryPrompt).toContain("summary question one");
      const blocks = userContents(answerRequest).filter((c) => c.startsWith(BLOCK_HEAD));
      expect(blocks).toHaveLength(1);
      expect(blocks[0]).toContain(summary1);

      // --- 3. Show summary reveals the text ---------------------------------------------
      await note.getByRole("button", { name: "Show summary" }).click();
      await expect(page.getByTestId("summary-text")).toHaveText(summary1);

      // --- 4. a reload keeps the line, once, and the same text ---------------------------
      await page.reload();
      await waitForChatReady(page);
      await expect(page.getByText(`answer 3 ${suffix}`)).toBeVisible({ timeout: 15000 });
      await expect(page.getByTestId("summary-note")).toHaveCount(1);
      await page.getByRole("button", { name: "Show summary" }).click();
      await expect(page.getByTestId("summary-text")).toHaveText(summary1);

      // --- 5. a later update rewrites the summary; the line is not drawn again -------------
      mockLlm.script([
        { type: "text", content: summary2 },
        { type: "text", content: answer(4), chunkSize: 400 },
      ]);
      const mark = mockLlm.requests().length;
      await ask("summary question four");
      await expect(page.getByText(`answer 4 ${suffix}`)).toBeVisible({ timeout: 30000 });
      await expect(page.getByTestId("summary-note")).toHaveCount(1);
      const later = mockLlm.requests().slice(mark);
      expect(later).toHaveLength(2);
      // The second update starts from the first summary.
      expect(userContents(later[0]).join("\n")).toContain(summary1);
      const rewritten = userContents(later[1]).filter((c) => c.startsWith(BLOCK_HEAD));
      expect(rewritten).toHaveLength(1);
      expect(rewritten[0]).toContain(summary2);
      expect(rewritten[0]).not.toContain(summary1);
      // An open "Show summary" reads the rewritten text.
      await expect(page.getByTestId("summary-text")).toHaveText(summary2);
    } finally {
      await client.deleteAllConversations().catch(() => {});
      await client.admin.patchSystemConfig({ history_max_tokens: priorCap }).catch(() => {});
      await seeded?.cleanup();
      await mockLlm.restore();
    }
  });
});
