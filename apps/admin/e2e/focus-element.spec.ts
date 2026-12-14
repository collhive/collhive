import { expect, test } from "@playwright/test";
import { adminApiClient } from "./fixtures/adminApi";
import { loginAsDevAdmin } from "./fixtures/login";
import { injectAdminAgentAction, installAdminAgentSocketCapture } from "./fixtures/wsAction";

/**
 * A `focus_element` action for a just-created row must actually
 * focus that row. No LLM involved (the Admin MCP Assistant is
 * out of scope) — the WS `action` frame the backend would emit is injected
 * directly onto the real client socket (see fixtures/wsAction.ts for why
 * that's the sanctioned approach here).
 *
 * This test covers only the FRONTEND half of the earlier bug: that a real
 * `focus_element` action frame actually focuses the row once it arrives —
 * it injects that frame itself (see fixtures/wsAction.ts), so it cannot
 * detect the backend emitting nothing. The half this test does NOT cover —
 * that the backend actually emits `FocusElement(selector=...)` for a
 * just-created row — is covered by
 * `backend/tests/integration/test_admin_control_tools.py`'s assertions on
 * `FocusElement(selector=f'[data-agent-id="{new_id}"]')`), which drive the real tool handler and assert on the action
 * it produces.
 *
 * The frontend half this test DOES detect: the row not carrying a bare
 * `data-agent-id` — the shape a pre-fix `apps/admin` build fails on,
 * since `BlockRow.tsx` only carried the prefixed `block-row-{id}` id before
 * the fix, never the bare `{id}` the backend's selector always targets.
 *
 * `assistant-create-block.spec.ts` now covers the WHOLE chain — a real
 * scripted assistant turn (via the shared mock LLM server)
 * through the real confirm gate to a real backend-emitted `navigate_to` +
 * `focus_element` — so this spec's frontend-only half is no longer the only
 * coverage; kept because it needs no LLM and pins the frontend half in
 * isolation.
 */
test.describe("focus_element focuses the created row", () => {
  test("a focus_element action for a freshly created block focuses its row", async ({ page }) => {
    const client = adminApiClient();
    const block = await client.admin.createAutomationBlock({
      kind: "condition",
      subtype: "expression",
      display_name: `E2E Focus Block ${Date.now()}`,
    });

    try {
      await installAdminAgentSocketCapture(page);
      await loginAsDevAdmin(page);
      await page.goto("/admin/automations/blocks");

      // Wait for the just-created row to actually be in the DOM before
      // injecting the action — this test is about focus targeting, not
      // about domFocus()'s MutationObserver retry (that is
      // already covered by the frontend's own vitest suite).
      const row = page.locator(`[data-agent-id="${block.id}"]`);
      await row.waitFor();

      await injectAdminAgentAction(page, {
        type: "action",
        action_type: "focus_element",
        selector: `[data-agent-id="${block.id}"]`,
      });

      await expect(row).toBeFocused();
    } finally {
      await client.admin.deleteAutomationBlock(block.id).catch(() => {});
    }
  });
});
