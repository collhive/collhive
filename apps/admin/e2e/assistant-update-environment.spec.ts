import { expect, test } from "@playwright/test";
import { adminApiClient } from "./fixtures/adminApi";
import { loginAsDevAdmin } from "./fixtures/login";
import { pointAdminAgentModelAtMockLlm } from "./fixtures/mockLlm";

/**
 * An Admin Assistant turn updates the environment whose edit page is
 * ALREADY open. The tool navigates to that same route (a router no-op), so the
 * page must reload itself (`useAgentNavigateReload`) and re-seed its form: the
 * new name shows with no manual refresh. Same mock-LLM mechanism as
 * `assistant-create-blueprint.spec.ts`.
 */
test.describe("the open environment page shows the assistant's change", () => {
  test("update_environment -> Approve -> the edit page already open shows the new name", async ({
    page,
  }) => {
    const client = adminApiClient();
    const mockLlm = await pointAdminAgentModelAtMockLlm(client);
    const name = `E2E Env update ${Date.now()}`;
    const renamed = `${name} renamed`;
    let environmentId: string | null = null;

    try {
      await client.admin.resetAdminConversation();
      const created = await client.admin.createExecutionEnvironment({ display_name: name });
      environmentId = created.id;

      mockLlm.script([
        {
          type: "tool_calls",
          calls: [
            {
              name: "update_environment",
              arguments: { environment_id: created.id, display_name: renamed },
            },
          ],
        },
        { type: "text", content: "Renamed the environment." },
      ]);

      await loginAsDevAdmin(page);
      await page.goto(`/admin/tools/environments/${created.id}`);
      await expect(page.getByLabel("Display name", { exact: true })).toHaveValue(name);

      const textarea = page.getByPlaceholder("Ask the assistant…");
      await textarea.fill(`Rename the environment "${name}" to "${renamed}".`);
      await textarea.press("Enter");

      const approveButton = page.getByRole("button", { name: "Approve" });
      await expect(approveButton).toBeVisible({ timeout: 15000 });
      await approveButton.click();

      await expect(page.getByLabel("Display name", { exact: true })).toHaveValue(renamed, {
        timeout: 15000,
      });
      await expect(page).toHaveURL(new RegExp(`/admin/tools/environments/${created.id}$`));
    } finally {
      if (environmentId)
        await client.admin.deleteExecutionEnvironment(environmentId).catch(() => {});
      await mockLlm.restore();
    }
  });
});
