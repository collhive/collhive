import { expect, test } from "@playwright/test";
import { adminApiClient } from "./fixtures/adminApi";
import { loginAsDevAdmin } from "./fixtures/login";
import { pointAdminAgentModelAtMockLlm } from "./fixtures/mockLlm";

/**
 * A real Admin MCP Assistant turn, end to end, with no LLM
 * cost: the shared mock LLM server (`e2e/mock-llm/`)
 * is registered as a real `llm_provider`/`llm_model` and
 * the `admin_agent` model list is pointed at it, so the backend
 * resolves and calls it exactly as it would a real provider — the
 * assistant's tool loop, the confirm gate, and the `navigate_to`/
 * `focus_element` actions it triggers are all real, over the real
 * `/ws/admin/agent` socket, driven by a real (scripted) model response.
 *
 * This replaces the focus-element spec's frame injection (which cannot see the
 * BACKEND emit an action — see that spec's own docstring) with a whole-
 * chain test: prompt -> tool call -> confirm_request -> Approve ->
 * `create_automation_block` executes -> `navigate_to` + `focus_element` ->
 * the new row is focused. `focus-element.spec.ts` still covers the
 * frontend half in isolation (no LLM needed there) and is kept.
 */
test.describe("a scripted admin-assistant turn creates a block via the real confirm gate", () => {
  test("tool call -> confirm gate -> Approve -> the real backend navigates and focuses the new row", async ({
    page,
  }) => {
    const client = adminApiClient();
    const mockLlm = await pointAdminAgentModelAtMockLlm(client);
    const blockName = `E2E Assistant Block ${Date.now()}`;
    let createdBlockId: string | undefined;

    try {
      // Isolate from any conversation history a previous spec left behind —
      // the admin chat conversation is one row per (fixed) dev-admin actor.
      await client.admin.resetAdminConversation();

      mockLlm.script([
        {
          type: "tool_calls",
          calls: [
            {
              name: "create_automation_block",
              arguments: { kind: "trigger", subtype: "scheduled", display_name: blockName },
            },
          ],
        },
        { type: "text", content: "Created the block." },
      ]);

      await loginAsDevAdmin(page);

      const textarea = page.getByPlaceholder("Ask the assistant…");
      await textarea.fill(`Create a scheduled trigger block named "${blockName}".`);
      await textarea.press("Enter");

      // The REAL confirm gate (ConfirmPrompt), rendered from a REAL
      // confirm_request frame the backend sent mid-turn — not injected.
      // Generous timeout: the very first turn on a freshly (re)connected
      // admin-agent WS can be slower than the 5s default (socket handshake
      // + conversation-history load + the mock's own scripted round trip).
      const approveButton = page.getByRole("button", { name: "Approve" });
      await expect(approveButton).toBeVisible({ timeout: 15000 });
      await expect(page.getByText("create_automation_block")).toBeVisible();

      await approveButton.click();

      // The real backend's on_success_ui resolves BOTH navigate_to and
      // focus_element (the chain, backend-emitted this time).
      await page.waitForURL("**/admin/automations/blocks");

      const blocks = await client.admin.listAutomationBlocks();
      const created = blocks.find((b) => b.display_name === blockName);
      if (!created) throw new Error(`block "${blockName}" was not created`);
      createdBlockId = created.id;

      const row = page.locator(`[data-agent-id="${createdBlockId}"]`);
      // Generous timeout: the frontend's domFocus retries via a
      // MutationObserver for up to ~5s while the blocks list loads (see
      // useAgentActions.focus.test.tsx and its fix).
      await expect(row).toBeFocused({ timeout: 10000 });

      // Proves the mock saw a REAL tool-calling request — the backend
      // actually offered its Admin Control tool set, it wasn't just handed
      // a scripted reply with nothing behind it.
      const requests = mockLlm.requests();
      expect(requests.length).toBeGreaterThanOrEqual(1);
      const toolNames = (requests[0].tools ?? []).map(
        (t) => (t as { function?: { name?: string } }).function?.name
      );
      expect(toolNames).toContain("create_automation_block");
    } finally {
      if (createdBlockId) {
        await client.admin.deleteAutomationBlock(createdBlockId).catch(() => {});
      }
      await mockLlm.restore();
    }
  });

  test("negative control — a text-only reply never opens the confirm gate and creates nothing", async ({
    page,
  }) => {
    const client = adminApiClient();
    const mockLlm = await pointAdminAgentModelAtMockLlm(client);
    const blockName = `E2E Assistant NoBlock ${Date.now()}`;

    try {
      await client.admin.resetAdminConversation();
      mockLlm.script([{ type: "text", content: "I won't create anything right now." }]);

      await loginAsDevAdmin(page);

      const textarea = page.getByPlaceholder("Ask the assistant…");
      await textarea.fill(`Create a scheduled trigger block named "${blockName}".`);
      await textarea.press("Enter");

      await expect(page.getByText("I won't create anything right now.")).toBeVisible();
      // No tool call was made, so the confirm gate never opens.
      await expect(page.getByRole("button", { name: "Approve" })).toHaveCount(0);

      const blocks = await client.admin.listAutomationBlocks();
      expect(blocks.find((b) => b.display_name === blockName)).toBeUndefined();
    } finally {
      await mockLlm.restore();
    }
  });
});
