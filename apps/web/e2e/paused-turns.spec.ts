import { expect, test } from "@playwright/test";
import { adminApiClient } from "../../admin/e2e/fixtures/adminApi";
import { pointModelAtMockLlm } from "../../admin/e2e/fixtures/mockLlm";
import { loginAsDevAdmin, waitForChatReady } from "./fixtures/login";
import { getMockModelId } from "./fixtures/mockModel";
import { type SeededPersona, seedPersonaForDevAdmin } from "./fixtures/seedPersonas";
import { sendMessage } from "./fixtures/sendMessage";

/**
 * A turn that reaches its persona's soft tool-call limit
 * PAUSES and holds no task on the server; its question is stored with it, and
 * is answered like any other, end to end in the employee web app on the shared
 * mock LLM.
 *
 * The persona attaches a built-in tool and has a soft limit of 1 call. The
 * scripted model calls the tool twice: the second call is the one beyond the
 * limit, so the turn pauses with "The assistant has made 1 tool call … Continue?".
 * A RELOAD shows the same question (read back from the database - the page has
 * no memory of it), with Stop in the composer. Continue resumes the turn as a
 * new attempt of the same prompt: the model carries on from the stored call
 * and answers, and the answer survives another reload.
 *
 * Each test seeds and sweeps its own entities (`E2E Chat ` prefix).
 */

test.describe("paused chat turns", () => {
  test("the soft-limit question survives a reload and Continue resumes the turn", async ({
    page,
  }) => {
    const client = adminApiClient();
    const mockLlm = await pointModelAtMockLlm(client, ["supervisor"]);
    let seeded: SeededPersona | undefined;
    const suffix = `${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
    const reply = `E2E Chat paused reply ${suffix}: here is what I found.`;
    const question = /The assistant has made 1 tool call for this answer\. Continue\?/;

    try {
      const mockModelId = await getMockModelId(client);
      await loginAsDevAdmin(page);
      await client.deleteAllConversations().catch(() => {});
      seeded = await seedPersonaForDevAdmin(client, mockModelId, { label: "paused" });
      const builtin = await client.admin.getBuiltinTools();
      await client.admin.setPersonaServer(seeded.personaId, builtin.server_id, {
        tool_names: ["list_my_skills"],
      });
      await client.admin.patchPersona(seeded.personaId, {
        tool_call_soft_limit: 1,
        tool_call_hard_limit: 8,
      });

      await page.goto("/");
      await waitForChatReady(page);

      // --- 1. the second tool call is beyond the soft limit: the turn pauses ----------
      mockLlm.script([
        { type: "tool_calls", calls: [{ name: "list_my_skills", arguments: {} }] },
        { type: "tool_calls", calls: [{ name: "list_my_skills", arguments: { again: true } }] },
      ]);
      const composer = page.getByPlaceholder("Message…");
      await sendMessage(page, composer, "List my skills twice.");
      await expect(page.getByTestId("tool-limit-prompt")).toBeVisible({ timeout: 30000 });
      await expect(page.getByText(question)).toBeVisible();
      await expect(page.getByRole("button", { name: "Continue", exact: true })).toBeVisible();
      await expect(page.getByRole("button", { name: "Stop here" })).toBeVisible();
      // The turn is paused, not working: Stop is in the composer in Send's place.
      await expect(page.getByRole("button", { name: "Stop", exact: true })).toBeVisible();

      // --- 2. a reload shows the same stored question -----------------------------------
      await page.reload();
      await waitForChatReady(page);
      await expect(page.getByTestId("tool-limit-prompt")).toBeVisible({ timeout: 20000 });
      await expect(page.getByText(question)).toBeVisible();
      await expect(page.getByRole("button", { name: "Stop", exact: true })).toBeVisible();
      await expect(page.getByRole("button", { name: "Retry" })).toHaveCount(0);

      // --- 3. Continue: a new attempt carries on from the stored call --------------------
      mockLlm.script([{ type: "text", content: reply, chunkSize: 12 }]);
      await page.getByRole("button", { name: "Continue", exact: true }).click();
      await expect(page.getByText(reply)).toBeVisible({ timeout: 30000 });
      await expect(page.getByTestId("tool-limit-prompt")).toHaveCount(0);
      await expect(page.getByRole("button", { name: "Send", exact: true })).toBeVisible();

      // It is stored: the answer survives a reload, with nothing left to answer.
      await page.reload();
      await waitForChatReady(page);
      await expect(page.getByText(reply)).toBeVisible({ timeout: 15000 });
      await expect(page.getByTestId("tool-limit-prompt")).toHaveCount(0);
      await expect(page.getByRole("button", { name: "Retry" })).toHaveCount(0);
    } finally {
      await client.deleteAllConversations().catch(() => {});
      await seeded?.cleanup();
      await mockLlm.restore();
    }
  });
});
