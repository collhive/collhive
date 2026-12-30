import { expect, test } from "@playwright/test";
import { getMockModelId } from "../../web/e2e/fixtures/mockModel";
import { adminApiClient } from "./fixtures/adminApi";
import { loginAsDevAdmin } from "./fixtures/login";
import { pointAdminAgentModelAtMockLlm } from "./fixtures/mockLlm";

/**
 * "Improve my prompt" in the Studio Assistant's composer, end to end on the shared mock LLM:
 * with the Prompt improvement model list empty there is no button; once it is set the button
 * appears with text in the box; a click shows the reasons and the rewrite and leaves the draft
 * alone, and the request names the page the admin is on; Use puts the rewrite in the box and
 * Undo brings the exact draft back; Keep mine closes the panel. The list is put back in
 * `finally`.
 */
test("the Assistant's composer: improve my prompt, Use and Undo, Keep mine", async ({ page }) => {
  const client = adminApiClient();
  const mockLlm = await pointAdminAgentModelAtMockLlm(client);
  const prior = await client.admin.getSystemConfig();
  const draft = "list the models nobody uses";
  const rewrite = "On the Models page, list the models that no persona or setting uses.";

  try {
    const mockModelId = await getMockModelId(client);
    await client.admin.patchSystemConfig({ prompt_improvement_models: [] });
    await client.admin.resetAdminConversation();
    await loginAsDevAdmin(page);
    await page.goto("/admin/models");

    const box = page.getByPlaceholder("Ask the assistant…");
    const improve = page.getByRole("button", { name: "Improve my prompt" });
    await expect(box).toHaveAttribute("data-ready", "true");
    await box.fill(draft);
    await expect(page.getByRole("button", { name: "Send", exact: true })).toBeEnabled();
    await expect(improve).toHaveCount(0);

    // Setting the list switches it on.
    await client.admin.patchSystemConfig({
      prompt_improvement_models: [{ model_id: mockModelId }],
    });
    await page.reload();
    await expect(box).toHaveAttribute("data-ready", "true");
    await box.fill("");
    await expect(improve).toHaveCount(0); // no text, no button
    await box.fill(draft);
    await expect(improve).toBeVisible();

    // ---- the panel; the draft is untouched ----
    const script = (changes: string[]) =>
      mockLlm.script([
        {
          type: "tool_calls",
          calls: [{ name: "prompt_improvement", arguments: { changes, rewrite } }],
        },
      ]);
    script(["Named the page", "Said what counts as unused"]);
    const requestsBefore = mockLlm.requests().length;
    await improve.click();
    const panel = page.getByTestId("improve-prompt-panel");
    await expect(panel.getByTestId("improve-prompt-rewrite")).toBeVisible({ timeout: 20000 });
    await expect(panel.getByTestId("improve-prompt-change")).toHaveText([
      "Named the page",
      "Said what counts as unused",
    ]);
    await expect(panel.getByTestId("improve-prompt-rewrite")).toHaveText(rewrite);
    await expect(box).toHaveValue(draft);
    // The page the admin is on reached the model.
    const asked = mockLlm.requests().slice(requestsBefore);
    expect(asked).toHaveLength(1);
    expect(JSON.stringify(asked[0].messages)).toContain("/admin/models");

    // ---- Use, then Undo ----
    await panel.getByRole("button", { name: "Use" }).click();
    await expect(box).toHaveValue(rewrite);
    await expect(panel).toHaveCount(0);
    await page.getByRole("button", { name: "Undo" }).click();
    await expect(box).toHaveValue(draft);
    await expect(page.getByRole("button", { name: "Undo" })).toHaveCount(0);

    // ---- Keep mine ----
    script(["Tidied the wording"]);
    await improve.click();
    await expect(panel.getByTestId("improve-prompt-rewrite")).toBeVisible({ timeout: 20000 });
    await panel.getByRole("button", { name: "Keep mine" }).click();
    await expect(panel).toHaveCount(0);
    await expect(box).toHaveValue(draft);
  } finally {
    await client.admin
      .patchSystemConfig({ prompt_improvement_models: prior.prompt_improvement_models ?? [] })
      .catch((err) => console.warn(`improve-prompt: failed to restore the list: ${err}`));
    await client.admin.resetAdminConversation().catch(() => {});
    await mockLlm.restore();
  }
});
