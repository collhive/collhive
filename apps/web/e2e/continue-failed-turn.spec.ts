import { expect, test } from "@playwright/test";
import { adminApiClient } from "../../admin/e2e/fixtures/adminApi";
import { pointModelAtMockLlm } from "../../admin/e2e/fixtures/mockLlm";
import { loginAsDevAdmin, waitForChatReady } from "./fixtures/login";
import { getMockModelId } from "./fixtures/mockModel";
import { type SeededPersona, seedPersonaForDevAdmin } from "./fixtures/seedPersonas";
import { sendMessage } from "./fixtures/sendMessage";
import { setToolsDontAsk } from "./fixtures/toolAsk";

/**
 * Continue a failed turn from where it stopped, end to end in the
 * employee web app on the shared mock LLM.
 *
 * The persona attaches two built-in tools. The scripted model calls both (the
 * second CREATES a personal skill), then the provider answers HTTP 400 on the
 * next model call: the turn fails after two tool calls. The bubble then offers
 * Continue before Retry (also after a reload); Continue replays the two calls
 * to the model as tool messages without running them again (the skill exists
 * once), the model carries on and answers in a new attempt under the same
 * prompt. A Continue that fails again offers Continue again. A prompt that
 * failed before any tool call offers Retry alone.
 *
 * Each test seeds and sweeps its own entities (`E2E Chat ` prefix).
 */

type OpenAiToolCall = { id?: string; function?: { name?: string; arguments?: string } };
type OpenAiMessage = {
  role?: string;
  content?: unknown;
  tool_calls?: OpenAiToolCall[];
  tool_call_id?: string;
};
type Captured = { messages?: OpenAiMessage[]; tools?: { function?: { name?: string } }[] };

test.describe("Continue a failed turn from where it stopped", () => {
  test("Continue replays the tool calls without running them again, survives a reload, and can fail and be retried", async ({
    page,
  }) => {
    const client = adminApiClient();
    const mockLlm = await pointModelAtMockLlm(client, ["supervisor"]);
    let seeded: SeededPersona | undefined;
    let restoreAsk: (() => Promise<void>) | undefined;
    const suffix = `${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
    const skillName = `E2E Chat continue Digest ${suffix}`;
    const reply = `E2E Chat continue reply ${suffix}: your digest skill is ready.`;
    const failure = {
      type: "error" as const,
      status: 400,
      message: "mock provider refused the request",
    };

    try {
      const mockModelId = await getMockModelId(client);
      await loginAsDevAdmin(page);
      await client.deleteAllConversations().catch(() => {});
      seeded = await seedPersonaForDevAdmin(client, mockModelId, { label: "resume" });
      const builtin = await client.admin.getBuiltinTools();
      // Not about the approval card: skip the write-tool ask so the call runs.
      restoreAsk = await setToolsDontAsk(client, builtin.server_id, ["create_my_skill"]);
      await client.admin.setPersonaServer(seeded.personaId, builtin.server_id, {
        tool_names: ["list_my_skills", "create_my_skill"],
      });

      await page.goto("/");
      await waitForChatReady(page);

      // --- 1. two tool calls, then the model call fails ------------------------------
      mockLlm.script([
        { type: "tool_calls", calls: [{ name: "list_my_skills", arguments: {} }] },
        {
          type: "tool_calls",
          calls: [
            {
              name: "create_my_skill",
              arguments: {
                name: skillName,
                description: "E2E: summarise the week, renewals first.",
              },
            },
          ],
        },
        failure,
      ]);
      const composer = page.getByPlaceholder("Message…");
      await sendMessage(page, composer, "Make me a weekly digest skill.");
      const continueButton = page.getByRole("button", { name: "Continue", exact: true });
      await expect(continueButton).toBeVisible({ timeout: 30000 });
      await expect(page.getByRole("button", { name: "Retry", exact: true })).toBeVisible();
      // Continue comes first, then Retry.
      await expect(page.getByTestId("failed-turn-actions").locator("button")).toHaveText([
        /Continue/,
        /Retry/,
      ]);
      expect((await client.listSkills()).filter((s) => s.display_name === skillName)).toHaveLength(
        1
      );

      // --- 2. a reload offers both again (hydrated from the read API) ----------------
      await page.reload();
      await waitForChatReady(page);
      await expect(page.getByRole("button", { name: "Continue", exact: true })).toBeVisible({
        timeout: 15000,
      });
      await expect(page.getByRole("button", { name: "Retry", exact: true })).toBeVisible();

      // --- 3. Continue: replayed calls, one more model call, the answer ------------
      mockLlm.script([failure]);
      await page.getByRole("button", { name: "Continue", exact: true }).click();
      // It fails again: still offered, now from the combined set.
      await expect(page.getByRole("button", { name: "Continue", exact: true })).toBeVisible({
        timeout: 30000,
      });
      await expect(page.getByTestId("assistant-bubble")).toHaveCount(2);

      mockLlm.script([{ type: "text", content: reply, chunkSize: 12 }]);
      await page.getByRole("button", { name: "Continue", exact: true }).click();
      await expect(page.getByText(reply)).toBeVisible({ timeout: 30000 });
      await expect(page.getByRole("button", { name: "Continue", exact: true })).toHaveCount(0);
      await expect(page.getByRole("button", { name: "Retry", exact: true })).toHaveCount(0);
      // One user bubble for the prompt; the failed attempts stay above as the record.
      await expect(page.getByText("Make me a weekly digest skill.")).toHaveCount(1);
      await expect(page.getByTestId("assistant-bubble")).toHaveCount(3);

      // The calls were NOT run again: the skill exists once.
      expect((await client.listSkills()).filter((s) => s.display_name === skillName)).toHaveLength(
        1
      );

      // What the model was sent on the last request: the prompt, both calls
      // as assistant tool calls each followed by its tool result, then the
      // carry-on instruction; and the persona's tools are still offered.
      const requests = [...mockLlm.requests()] as Captured[];
      const last = requests[requests.length - 1];
      const messages = last.messages ?? [];
      const calls = messages.flatMap((m) =>
        (m.tool_calls ?? []).map((c) => c.function?.name ?? "")
      );
      expect(calls).toEqual(["list_my_skills", "create_my_skill"]);
      const returns = messages.filter((m) => m.role === "tool");
      expect(returns).toHaveLength(2);
      expect(String(returns[1].content)).toContain(skillName);
      expect(messages.at(-1)).toMatchObject({ role: "user" });
      expect(String(messages.at(-1)?.content)).toContain("do not call them again");
      expect((last.tools ?? []).map((t) => t.function?.name).sort()).toEqual([
        "create_my_skill",
        "list_my_skills",
      ]);

      // --- 4. the answer survives a reload ---------------------------------------------
      await page.reload();
      await waitForChatReady(page);
      await expect(page.getByText(reply)).toBeVisible({ timeout: 15000 });
      await expect(page.getByRole("button", { name: "Continue", exact: true })).toHaveCount(0);

      // --- 5. a prompt that failed before any tool call offers Retry alone -------------
      mockLlm.script([failure]);
      const composer2 = page.getByPlaceholder("Message…");
      await sendMessage(page, composer2, "Anything else?");
      await expect(page.getByRole("button", { name: "Retry", exact: true })).toBeVisible({
        timeout: 30000,
      });
      await expect(page.getByRole("button", { name: "Continue", exact: true })).toHaveCount(0);
    } finally {
      await client.deleteAllConversations().catch(() => {});
      await seeded?.cleanup();
      await restoreAsk?.();
      await mockLlm.restore();
    }
  });
});
