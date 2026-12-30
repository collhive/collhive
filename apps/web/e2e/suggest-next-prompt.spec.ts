import { expect, test } from "@playwright/test";
import { adminApiClient } from "../../admin/e2e/fixtures/adminApi";
import { pointModelAtMockLlm } from "../../admin/e2e/fixtures/mockLlm";
import { loginAsDevAdmin, waitForChatReady } from "./fixtures/login";
import { getMockModelId } from "./fixtures/mockModel";
import { type SeededPersona, seedPersonaForDevAdmin } from "./fixtures/seedPersonas";
import { sendMessage } from "./fixtures/sendMessage";

/**
 * The built-in (decision 2026-10-21) `suggest_next_prompt` tool, end to
 * end in the employee web app on the shared mock LLM.
 *
 * A persona with the tool attached is offered it; the scripted model calls it
 * twice (the last call wins). After the answer the empty composer shows the
 * suggestion as ghost text; Enter on the empty composer sends nothing; Tab puts
 * it into the field as real text (still unsent); a reload shows the stored
 * suggestion again; sending anything clears it.
 *
 * Each test seeds and sweeps its own entities (`E2E Chat ` prefix).
 */

test.describe("the model suggests the employee's next message", () => {
  test("ghost text in the empty composer; Tab fills it; a reload keeps it; sending clears it", async ({
    page,
  }) => {
    const client = adminApiClient();
    const mockLlm = await pointModelAtMockLlm(client, ["supervisor"]);
    let seeded: SeededPersona | undefined;
    const suffix = `${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
    const reply = `E2E Chat next-prompt reply ${suffix}: here is the plan.`;
    const second = `E2E Chat next-prompt second reply ${suffix}.`;
    const suggestion = `Now turn it into a checklist ${suffix}`;

    try {
      const mockModelId = await getMockModelId(client);
      await loginAsDevAdmin(page);
      await client.deleteAllConversations().catch(() => {});
      seeded = await seedPersonaForDevAdmin(client, mockModelId, { label: "suggest" });
      const builtin = await client.admin.getBuiltinTools();
      await client.admin.setPersonaServer(seeded.personaId, builtin.server_id, {
        tool_names: ["suggest_next_prompt"],
      });

      await page.goto("/");
      await waitForChatReady(page);

      mockLlm.script([
        {
          type: "tool_calls",
          calls: [
            { name: "suggest_next_prompt", arguments: { prompt: "A first idea that is replaced" } },
            // Newlines are collapsed; the last call wins.
            { name: "suggest_next_prompt", arguments: { prompt: `  ${suggestion}\n` } },
          ],
        },
        { type: "text", content: reply },
      ]);
      const composer = page.getByPlaceholder("Message…");
      await sendMessage(composer, "Plan my week.");
      await expect(page.getByText(reply)).toBeVisible({ timeout: 20000 });

      // The model was offered the tool.
      const requests = [...mockLlm.requests()] as { tools?: { function?: { name?: string } }[] }[];
      expect((requests[0].tools ?? []).map((t) => t.function?.name)).toEqual([
        "suggest_next_prompt",
      ]);

      // The ghost: the empty composer's placeholder, with the Tab key hint.
      const field = page.locator("textarea.chat-input");
      await expect(field).toHaveAttribute("placeholder", suggestion);
      await expect(field).toHaveValue("");
      await expect(page.getByTestId("suggestion-key-hint")).toBeVisible();

      // Enter on the empty composer does nothing: no new message goes out.
      const userBubbles = page.getByText("Plan my week.");
      await field.press("Enter");
      await expect(userBubbles).toHaveCount(1);
      await expect(field).toHaveValue("");

      // Tab puts it into the field as real text, and still does not send.
      await field.press("Tab");
      await expect(field).toHaveValue(suggestion);
      await expect(page.getByTestId("suggestion-key-hint")).toHaveCount(0);
      await expect(page.locator(".chat-ububble")).toHaveCount(1); // only the first prompt

      // Clear it again: the ghost returns (the offer is still current).
      await field.fill("");
      await expect(field).toHaveAttribute("placeholder", suggestion);

      // A reload shows the stored suggestion again (the answer is still the
      // conversation's latest message).
      await page.reload();
      // Not waitForChatReady: the composer's placeholder is the stored suggestion
      // as soon as it loads, which that helper does not list, so the helper
      // would only time out. The placeholder assertion below is the readiness check.
      await expect(page.getByText(reply)).toBeVisible({ timeout: 15000 });
      await expect(page.locator("textarea.chat-input")).toHaveAttribute("placeholder", suggestion, {
        timeout: 15000,
      });

      // Escape dismisses the ghost for the rest of this offer, even across a reload
      // the stored offer is a fresh page state, so it returns there.
      await page.locator("textarea.chat-input").press("Escape");
      await expect(page.locator("textarea.chat-input")).toHaveAttribute("placeholder", "Message…");
      await expect(page.getByTestId("suggestion-key-hint")).toHaveCount(0);
      await page.reload();
      // Not waitForChatReady: the composer's placeholder is the stored suggestion
      // as soon as it loads, which that helper does not list, so the helper
      // would only time out. The placeholder assertion below is the readiness check.
      await expect(page.getByText(reply)).toBeVisible({ timeout: 15000 });
      await expect(page.locator("textarea.chat-input")).toHaveAttribute("placeholder", suggestion, {
        timeout: 15000,
      });

      // Right arrow in the empty field accepts it too; sending clears the offer.
      const afterReload = page.locator("textarea.chat-input");
      await afterReload.press("ArrowRight");
      await expect(afterReload).toHaveValue(suggestion);
      mockLlm.script([{ type: "text", content: second }]);
      await expect(page.getByRole("button", { name: "Send", exact: true })).toBeEnabled();
      await afterReload.press("Enter");
      await expect(page.getByText(second)).toBeVisible({ timeout: 20000 });
      await expect(page.locator("textarea.chat-input")).toHaveAttribute("placeholder", "Message…");
      await expect(page.getByTestId("suggestion-key-hint")).toHaveCount(0);

      // Stale for good: a reload now shows no ghost (the latest answer made none).
      await page.reload();
      await waitForChatReady(page);
      await expect(page.getByText(second)).toBeVisible({ timeout: 15000 });
      await expect(page.locator("textarea.chat-input")).toHaveAttribute("placeholder", "Message…");
    } finally {
      await client.deleteAllConversations().catch(() => {});
      await seeded?.cleanup();
      await mockLlm.restore();
    }
  });

  test("at phone width a long suggestion is cut to one line with an ellipsis", async ({ page }) => {
    const client = adminApiClient();
    const mockLlm = await pointModelAtMockLlm(client, ["supervisor"]);
    let seeded: SeededPersona | undefined;
    const suffix = `${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
    const reply = `E2E Chat next-prompt phone reply ${suffix}.`;
    const suggestion =
      "Please summarise the three biggest risks you found and propose one concrete mitigation " +
      `for each, in a short table I can paste into the weekly update ${suffix}`;
    try {
      await page.setViewportSize({ width: 390, height: 844 });
      const mockModelId = await getMockModelId(client);
      await loginAsDevAdmin(page);
      await client.deleteAllConversations().catch(() => {});
      seeded = await seedPersonaForDevAdmin(client, mockModelId, { label: "phone" });
      const builtin = await client.admin.getBuiltinTools();
      await client.admin.setPersonaServer(seeded.personaId, builtin.server_id, {
        tool_names: ["suggest_next_prompt"],
      });
      await page.goto("/");
      await waitForChatReady(page);
      mockLlm.script([
        {
          type: "tool_calls",
          calls: [{ name: "suggest_next_prompt", arguments: { prompt: suggestion } }],
        },
        { type: "text", content: reply },
      ]);
      const composer = page.getByPlaceholder("Message…");
      await sendMessage(composer, "Review the plan.");
      await expect(page.getByText(reply)).toBeVisible({ timeout: 20000 });

      const field = page.locator("textarea.chat-input");
      // One line, cut with an ellipsis: the visible ghost is a shortened start
      // of the suggestion, and Tab still fills the whole text.
      await expect
        .poll(async () => (await field.getAttribute("placeholder")) ?? "")
        .toMatch(/^Please summarise.*…$/);
      await expect(page.locator("#chat-suggestion-hint")).toContainText(suggestion);
      const box = await field.boundingBox();
      expect(box?.width ?? 0).toBeGreaterThan(100);
      const shot = process.env.E2E_PHONE_SHOT;
      if (shot) await page.screenshot({ path: shot });
      await field.press("Tab");
      await expect(field).toHaveValue(suggestion);
    } finally {
      await client.deleteAllConversations().catch(() => {});
      await seeded?.cleanup();
      await mockLlm.restore();
    }
  });
});
