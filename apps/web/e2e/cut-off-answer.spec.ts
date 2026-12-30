import { expect, test } from "@playwright/test";
import { adminApiClient } from "../../admin/e2e/fixtures/adminApi";
import { pointModelAtMockLlm } from "../../admin/e2e/fixtures/mockLlm";
import { loginAsDevAdmin, waitForChatReady } from "./fixtures/login";
import { getMockModelId } from "./fixtures/mockModel";
import { type SeededPersona, seedPersonaForDevAdmin } from "./fixtures/seedPersonas";
import { sendMessage } from "./fixtures/sendMessage";

/**
 * An answer cut off by the model's output limit,
 * end to end in the employee web app on the shared mock LLM.
 *
 * The mock replies with `finish_reason: "length"` after some text. The text is
 * kept as the answer, the bubble says "This answer was cut off — the model
 * reached its length limit." with Continue and Retry. Continue asks the model to
 * carry on and appends to the SAME bubble (one combined answer, which survives
 * a reload); a continuation that is cut off again keeps the note; Retry re-runs
 * the prompt, the partial staying above as the record.
 *
 * Each test seeds and sweeps its own entities (`E2E Chat ` prefix).
 */

const NOTE = "This answer was cut off — the model reached its length limit.";

type Sent = { role?: string; content?: unknown }[];

test.describe("an answer cut off by the model's output limit", () => {
  test("note, Continue appends to the same bubble, a reload keeps it; cut off again; Retry", async ({
    page,
  }) => {
    const client = adminApiClient();
    const mockLlm = await pointModelAtMockLlm(client, ["supervisor"]);
    let seeded: SeededPersona | undefined;
    const suffix = `${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
    const partial = `E2E Chat cut-off ${suffix}: the report covers revenue, costs and`;
    const rest = " the outlook for next year.";

    try {
      const mockModelId = await getMockModelId(client);
      await loginAsDevAdmin(page);
      await client.deleteAllConversations().catch(() => {});
      seeded = await seedPersonaForDevAdmin(client, mockModelId, { label: "cutoff" });

      await page.goto("/");
      await waitForChatReady(page);

      // --- 1. the cut-off answer: kept as written, with the note -------------------
      mockLlm.script([{ type: "text", content: partial, chunkSize: 12, finishReason: "length" }]);
      const composer = page.getByPlaceholder("Message…");
      await sendMessage(page, composer, "Summarise the report.");
      await expect(page.getByText(partial)).toBeVisible({ timeout: 20000 });
      await expect(page.getByText(NOTE)).toBeVisible();
      const continueButton = page.getByRole("button", { name: "Continue" });
      await expect(continueButton).toBeVisible();
      await expect(page.getByRole("button", { name: "Retry" })).toBeVisible();

      // --- 2. Continue: the model carries on; one bubble, one combined answer -------
      mockLlm.script([{ type: "text", content: rest, chunkSize: 10, finishReason: "stop" }]);
      await continueButton.click();
      await expect(page.getByText(`${partial}${rest}`)).toBeVisible({ timeout: 20000 });
      await expect(page.getByText(NOTE)).toHaveCount(0);
      await expect(page.getByTestId("assistant-bubble")).toHaveCount(1);
      await expect(page.getByRole("button", { name: "Continue" })).toHaveCount(0);

      // What the model was sent: the conversation with its own partial last, then the
      // carry-on request, under the carry-on instruction — and no tool.
      const requests = [...mockLlm.requests()] as {
        messages?: Sent;
        tools?: unknown[];
      }[];
      const continueRequest = requests[requests.length - 1];
      const messages = continueRequest.messages ?? [];
      expect(messages.at(-1)).toMatchObject({
        role: "user",
        content: "Continue exactly where you stopped.",
      });
      expect(messages.at(-2)).toMatchObject({ role: "assistant", content: partial });
      const system = messages.find((m) => m.role === "system" || m.role === "developer");
      expect(String(system?.content)).toContain("cut off because you reached your length limit");
      expect(String(system?.content)).toContain("Never invent facts, figures");
      expect(continueRequest.tools ?? []).toHaveLength(0);

      // --- 3. a reload shows the one combined answer, no note ---------------------
      await page.reload();
      await waitForChatReady(page);
      await expect(page.getByText(`${partial}${rest}`)).toBeVisible({ timeout: 15000 });
      await expect(page.getByTestId("assistant-bubble")).toHaveCount(1);
      await expect(page.getByText(NOTE)).toHaveCount(0);

      // --- 4. a second prompt cut off: the note survives a reload ------------------
      const second = `E2E Chat cut-off second ${suffix}: step one is to`;
      mockLlm.script([{ type: "text", content: second, finishReason: "length" }]);
      const composer2 = page.getByPlaceholder("Message…");
      await sendMessage(page, composer2, "Plan the rollout.");
      await expect(page.getByText(second)).toBeVisible({ timeout: 20000 });
      await expect(page.getByText(NOTE)).toBeVisible();
      await page.reload();
      await waitForChatReady(page);
      await expect(page.getByText(second)).toBeVisible({ timeout: 15000 });
      await expect(page.getByText(NOTE)).toBeVisible();
      await expect(page.getByRole("button", { name: "Continue" })).toBeVisible();

      // --- 5. cut off AGAIN: the note and Continue return ----------------------------
      // The continuation starts a new word WITHOUT its leading space: the join puts one in.
      mockLlm.script([{ type: "text", content: "gather the data", finishReason: "length" }]);
      await page.getByRole("button", { name: "Continue" }).click();
      await expect(page.getByText(`${second} gather the data`)).toBeVisible({ timeout: 20000 });
      await expect(page.getByText(NOTE)).toBeVisible();
      await expect(page.getByRole("button", { name: "Continue" })).toBeVisible();
      // The partial grew in place: still one bubble for this prompt.
      await expect(page.getByTestId("assistant-bubble")).toHaveCount(2);
      await page.reload();
      await waitForChatReady(page);
      await expect(page.getByText(`${second} gather the data`)).toBeVisible({ timeout: 15000 });

      // --- 6. Retry re-runs the prompt; the partial stays above as the record --------
      const retried = `E2E Chat cut-off retried ${suffix}: a complete plan.`;
      mockLlm.script([{ type: "text", content: retried, finishReason: "stop" }]);
      await page.getByRole("button", { name: "Retry" }).click();
      await expect(page.getByText(retried)).toBeVisible({ timeout: 20000 });
      await expect(page.getByText(`${second} gather the data`)).toBeVisible();
      await expect(page.getByTestId("assistant-bubble")).toHaveCount(3);
      // The old partial keeps its note but no longer offers the controls.
      await expect(page.getByText(NOTE)).toHaveCount(1);
      await expect(page.getByRole("button", { name: "Continue" })).toHaveCount(0);
      await expect(page.getByRole("button", { name: "Retry" })).toHaveCount(0);
    } finally {
      await client.deleteAllConversations().catch(() => {});
      await seeded?.cleanup();
      await mockLlm.restore();
    }
  });
});
