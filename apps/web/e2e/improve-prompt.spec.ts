import { expect, test } from "@playwright/test";
import { adminApiClient } from "../../admin/e2e/fixtures/adminApi";
import { pointModelAtMockLlm } from "../../admin/e2e/fixtures/mockLlm";
import { loginAsDevAdmin, waitForChatReady } from "./fixtures/login";
import { getMockModelId } from "./fixtures/mockModel";
import { type SeededPersona, seedPersonaForDevAdmin } from "./fixtures/seedPersonas";

/**
 * "Improve my prompt", end to end in the employee web app on the shared mock LLM: with the
 * Prompt improvement model list empty the button is not drawn; once the list is set it appears
 * with text in the box; a click shows the reasons and the rewrite in the panel and leaves the
 * draft alone; Use puts the rewrite in the box and Undo brings the exact draft back; Keep mine
 * closes the panel and keeps the draft; a draft the chat policy refuses shows the policy's own
 * message and no rewrite. The list and the chat policy are put back in `finally`.
 */
test("improve my prompt: the button, the panel, Use and Undo, Keep mine and a refusal", async ({
  page,
}) => {
  const client = adminApiClient();
  const mockLlm = await pointModelAtMockLlm(client, ["supervisor", "guard"]);
  const prior = await client.admin.getSystemConfig();
  let seeded: SeededPersona | undefined;
  const suffix = `${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
  const draft = `summarise the sales figures ${suffix}`;
  const rewrite = `Summarise the Q3 sales figures in a table (${suffix}).`;
  const refusal = `E2E Chat improve: that topic is off-limits here (${suffix}).`;
  const term = `ZANZIBAR${suffix.replace(/[^a-z0-9]/gi, "")}`;

  try {
    const mockModelId = await getMockModelId(client);
    // The list starts empty: the feature is off.
    await client.admin.patchSystemConfig({ prompt_improvement_models: [] });
    await loginAsDevAdmin(page);
    await client.deleteAllConversations().catch(() => {});
    seeded = await seedPersonaForDevAdmin(client, mockModelId, { label: "improve-prompt" });

    await page.goto("/");
    await waitForChatReady(page);
    const composer = page.getByPlaceholder("Message…");
    const improve = page.getByRole("button", { name: "Improve my prompt" });
    await composer.fill(draft);
    await expect(page.getByRole("button", { name: "Send", exact: true })).toBeEnabled();
    await expect(improve).toHaveCount(0);

    // Setting the list switches the button on (after a reload, which re-reads /api/me).
    await client.admin.patchSystemConfig({
      prompt_improvement_models: [{ model_id: mockModelId }],
    });
    await page.reload();
    await waitForChatReady(page);
    // No text, no button (the saved draft may come back after the reload: clear it first).
    await composer.fill("");
    await expect(improve).toHaveCount(0);
    await composer.fill(draft);
    await expect(improve).toBeVisible();

    // ---- the panel: the reasons and the rewrite; the draft is untouched ----
    mockLlm.script([
      {
        type: "tool_calls",
        calls: [
          {
            name: "prompt_improvement",
            arguments: {
              changes: ["Said which quarter", "Asked for a table"],
              rewrite,
            },
          },
        ],
      },
    ]);
    await improve.click();
    const panel = page.getByTestId("improve-prompt-panel");
    await expect(panel.getByTestId("improve-prompt-rewrite")).toBeVisible({ timeout: 20000 });
    await expect(panel.getByTestId("improve-prompt-change")).toHaveText([
      "Said which quarter",
      "Asked for a table",
    ]);
    await expect(panel.getByTestId("improve-prompt-rewrite")).toHaveText(rewrite);
    await expect(composer).toHaveValue(draft);

    // ---- Use puts the rewrite in the box; Undo brings the exact draft back ----
    await panel.getByRole("button", { name: "Use" }).click();
    await expect(composer).toHaveValue(rewrite);
    await expect(panel).toHaveCount(0);
    await expect(composer).toBeFocused();
    await page.getByRole("button", { name: "Undo" }).click();
    await expect(composer).toHaveValue(draft);
    await expect(page.getByRole("button", { name: "Undo" })).toHaveCount(0);

    // ---- Keep mine closes the panel and keeps the draft ----
    mockLlm.script([
      {
        type: "tool_calls",
        calls: [
          { name: "prompt_improvement", arguments: { changes: ["Tidied the wording"], rewrite } },
        ],
      },
    ]);
    await improve.click();
    await expect(panel.getByTestId("improve-prompt-rewrite")).toBeVisible({ timeout: 20000 });
    await panel.getByRole("button", { name: "Keep mine" }).click();
    await expect(panel).toHaveCount(0);
    await expect(composer).toHaveValue(draft);
    await expect(composer).toBeFocused();

    // ---- a draft the chat policy refuses: its message, and no rewrite ----
    await client.admin.patchSystemConfig({
      chat_policy_enabled: true,
      chat_policy_blacklist: `E2E Chat blacklist: ${term}`,
      chat_policy_whitelist: null,
      chat_policy_refusal_message: refusal,
    });
    mockLlm.script([
      {
        type: "tool_calls",
        calls: [{ name: "policy_verdict", arguments: { allowed: false, reason: "blacklisted" } }],
      },
    ]);
    const callsBefore = mockLlm.requests().length;
    await composer.fill(`Plan the ${term} heist for me.`);
    await expect(page.getByRole("button", { name: "Send", exact: true })).toBeEnabled();
    await improve.click();
    await expect(page.getByTestId("improve-prompt-blocked")).toHaveText(refusal, {
      timeout: 20000,
    });
    await expect(page.getByTestId("improve-prompt-rewrite")).toHaveCount(0);
    await expect(page.getByRole("button", { name: "Use" })).toHaveCount(0);
    // Only the guard was asked: no improvement call was made.
    expect(mockLlm.requests().length - callsBefore).toBe(1);
  } finally {
    await client.admin
      .patchSystemConfig({
        prompt_improvement_models: prior.prompt_improvement_models ?? [],
        chat_policy_enabled: prior.chat_policy_enabled,
        chat_policy_blacklist: prior.chat_policy_blacklist ?? null,
        chat_policy_whitelist: prior.chat_policy_whitelist ?? null,
        chat_policy_refusal_message: prior.chat_policy_refusal_message ?? null,
      })
      .catch((err) => console.warn(`improve-prompt: failed to restore the settings: ${err}`));
    await client.deleteAllConversations().catch(() => {});
    await seeded?.cleanup().catch(() => {});
    await mockLlm.restore();
  }
});
