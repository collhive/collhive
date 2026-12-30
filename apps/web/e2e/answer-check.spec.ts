import { expect, test } from "@playwright/test";
import { adminApiClient } from "../../admin/e2e/fixtures/adminApi";
import { pointModelAtMockLlm } from "../../admin/e2e/fixtures/mockLlm";
import { loginAsDevAdmin, waitForChatReady } from "./fixtures/login";
import { getMockModelId } from "./fixtures/mockModel";
import { type SeededPersona, seedPersonaForDevAdmin } from "./fixtures/seedPersonas";
import { sendMessage } from "./fixtures/sendMessage";

/**
 * The Answer check, end to end in the employee web app on the shared mock LLM: a persona
 * with no Answer check list offers no button; once the list is set the button appears under
 * the answer, the check runs (the mock model answers as the reviewer), the verdict icon opens
 * the issues most severe first, a quote selects its words in the answer, Esc closes the
 * panel, and after a reload the verdict is still there and the button is not offered again.
 */
test("check an answer: the button, the verdict, the issues and the reload", async ({ page }) => {
  const client = adminApiClient();
  const mockLlm = await pointModelAtMockLlm(client, ["supervisor"]);
  let seeded: SeededPersona | undefined;
  const suffix = `${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
  const answer = `The capital of Australia is Sydney ${suffix}.`;

  try {
    const mockModelId = await getMockModelId(client);
    await loginAsDevAdmin(page);
    await client.deleteAllConversations().catch(() => {});
    seeded = await seedPersonaForDevAdmin(client, mockModelId, { label: "check" });

    await page.goto("/");
    await waitForChatReady(page);
    mockLlm.script([{ type: "text", content: answer }]);
    const composer = page.getByPlaceholder("Message…");
    await sendMessage(page, composer, "What is the capital of Australia?");
    const bubble = page.getByTestId("assistant-bubble");
    await expect(bubble.getByText(answer)).toBeVisible({ timeout: 20000 });

    // No Answer check list on the persona: no button.
    await page.reload();
    await waitForChatReady(page);
    await expect(bubble.getByText(answer)).toBeVisible({ timeout: 20000 });
    await expect(page.getByRole("button", { name: "Check this answer" })).toHaveCount(0);

    // The persona's own Answer check list switches it on.
    await client.admin.patchPersona(seeded.personaId, {
      check_models: [{ model_id: mockModelId }],
    });
    await page.reload();
    await waitForChatReady(page);
    await expect(bubble.getByText(answer)).toBeVisible({ timeout: 20000 });
    const button = page.getByRole("button", { name: "Check this answer" });
    await expect(button).toBeVisible();

    mockLlm.script([
      {
        type: "tool_calls",
        calls: [
          {
            name: "answer_review",
            arguments: {
              verdict: "likely_wrong",
              issues: [
                { severity: "minor", quote: "capital", problem: "Vague wording." },
                { severity: "critical", quote: "Sydney", problem: "The capital is Canberra." },
              ],
            },
          },
        ],
      },
    ]);
    await button.click();
    const verdict = page.getByRole("button", { name: "Answer check: Likely wrong" });
    await expect(verdict).toBeVisible({ timeout: 20000 });

    // The issues, most severe first.
    const issues = page.getByTestId("answer-check-issue");
    await expect(issues).toHaveCount(2);
    await expect(issues.nth(0)).toContainText("The capital is Canberra.");
    await expect(issues.nth(1)).toContainText("Vague wording.");

    // A quote selects its words in the answer.
    await issues.nth(0).getByRole("button").click();
    expect(await page.evaluate(() => window.getSelection()?.toString())).toBe("Sydney");

    // Esc closes the panel and focus returns to the icon.
    await page.keyboard.press("Escape");
    await expect(page.getByTestId("answer-check-panel")).toHaveCount(0);
    await expect(verdict).toBeFocused();

    // The verdict outlives a reload and the check is not offered again.
    await page.reload();
    await waitForChatReady(page);
    await expect(page.getByRole("button", { name: "Answer check: Likely wrong" })).toBeVisible({
      timeout: 20000,
    });
    await expect(page.getByRole("button", { name: "Check this answer" })).toHaveCount(0);
  } finally {
    await seeded?.cleanup().catch(() => {});
    await mockLlm.restore();
  }
});
