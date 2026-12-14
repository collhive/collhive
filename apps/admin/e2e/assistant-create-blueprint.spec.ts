import { expect, test } from "@playwright/test";
import { adminApiClient } from "./fixtures/adminApi";
import { loginAsDevAdmin } from "./fixtures/login";
import { pointAdminAgentModelAtMockLlm } from "./fixtures/mockLlm";

/**
 * A real Admin MCP Assistant turn creates an admin
 * automation blueprint via the `create_blueprint` tool and the real
 * confirm gate, end to end — mirrors `assistant-create-block.spec.ts`
 * exactly (see that spec's own docstring for the shared mock-LLM mechanism):
 * prompt -> tool call -> confirm_request -> Approve -> `create_blueprint`
 * executes -> the real backend's `navigate_to`/`focus_element` fire ->
 * the new row is focused on `/admin/automations/workflows`.
 *
 * `/admin/automations/workflows` is the real admin blueprint library
 * `DataTable` — this spec asserts the navigate/focus
 * chain lands there and focuses the created row's own focus target.
 * Existence is ALSO confirmed via the admin REST API, independent of the
 * UI assertion below.
 */
test.describe("a scripted admin-assistant turn creates a blueprint via the real confirm gate", () => {
  test("tool call -> confirm gate -> Approve -> the real backend creates the blueprint and navigates", async ({
    page,
  }) => {
    const client = adminApiClient();
    const mockLlm = await pointAdminAgentModelAtMockLlm(client);
    const blueprintName = `E2E Assistant Blueprint ${Date.now()}`;
    let createdBlueprintId: string | undefined;

    try {
      // Isolate from any conversation history a previous spec left behind —
      // the admin chat conversation is one row per (fixed) dev-admin actor.
      await client.admin.resetAdminConversation();

      mockLlm.script([
        {
          type: "tool_calls",
          calls: [
            {
              name: "create_blueprint",
              arguments: { display_name: blueprintName },
            },
          ],
        },
        { type: "text", content: "Created the blueprint." },
      ]);

      await loginAsDevAdmin(page);

      const textarea = page.getByPlaceholder("Ask the assistant…");
      await textarea.fill(`Create an automation blueprint named "${blueprintName}".`);
      await textarea.press("Enter");

      // The REAL confirm gate (ConfirmPrompt), rendered from a REAL
      // confirm_request frame the backend sent mid-turn — not injected.
      const approveButton = page.getByRole("button", { name: "Approve" });
      await expect(approveButton).toBeVisible({ timeout: 15000 });
      await expect(page.getByText("create_blueprint")).toBeVisible();

      await approveButton.click();

      // The real backend's on_success_ui resolves BOTH navigate_to and
      // focus_element for create_blueprint (see automation_blueprints_write.py).
      await page.waitForURL("**/admin/automations/workflows");

      const blueprints = await client.admin.listBlueprints();
      const created = blueprints.find((b) => b.display_name === blueprintName);
      if (!created) throw new Error(`blueprint "${blueprintName}" was not created`);
      createdBlueprintId = created.id;
      expect(created.published).toBe(false);
      expect(created.instance_count).toBe(0);

      // `WorkflowsPageInner`'s "Blueprint" `DataTable` column carries the
      // bare `data-agent-id={blueprint.id}` `focus_element` target on its
      // own open-button (NOT on DataTable's own row `<tr>`, which carries
      // no `tabIndex` and so is not a real `.focus()` target;
      // see that file's own comment).
      const row = page.locator(`[data-agent-id="${createdBlueprintId}"]`);
      await expect(row).toBeAttached({ timeout: 6000 });
      await expect(row).toBeFocused();

      // Proves the mock saw a REAL tool-calling request — the backend
      // actually offered its Admin Control tool set, it wasn't just handed
      // a scripted reply with nothing behind it.
      const requests = mockLlm.requests();
      expect(requests.length).toBeGreaterThanOrEqual(1);
      const toolNames = (requests[0].tools ?? []).map(
        (t) => (t as { function?: { name?: string } }).function?.name
      );
      expect(toolNames).toContain("create_blueprint");
    } finally {
      if (createdBlueprintId) {
        await client.admin.deleteBlueprint(createdBlueprintId).catch(() => {});
      }
      await mockLlm.restore();
    }
  });
});
