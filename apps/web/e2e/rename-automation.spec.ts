import { expect, test } from "@playwright/test";
import { adminApiClient } from "../../admin/e2e/fixtures/adminApi";
import { psql } from "../../admin/e2e/fixtures/db";
import { setUpMockLlmProvider } from "../../admin/e2e/fixtures/mockLlm";
import { loginAsDevAdmin, waitForChatReady } from "./fixtures/login";
import { seedPersonaForDevAdmin } from "./fixtures/seedPersonas";

/**
 * Renaming an automation: an own automation from the Automations list, and the
 * employee's instance of an admin blueprint from its page. The new names show in the
 * list and the Workforce sidebar's Running rows without a reload; the shared blueprint
 * keeps its name; a name another automation already has is refused with the reason.
 *
 * Seeding as in automation-view.spec.ts: the blueprint is an automation made through
 * the API and promoted to a shared one by SQL, then enabled through the client.
 */
test.describe("rename an automation", () => {
  test("own automation (list) and a blueprint instance (page): new names in the list and the sidebar", async ({
    page,
  }) => {
    const client = adminApiClient();
    const mockLlm = await setUpMockLlmProvider(client);
    let seededPersona: Awaited<ReturnType<typeof seedPersonaForDevAdmin>> | undefined;
    const created: string[] = [];
    let blueprintId: string | undefined;
    const stamp = Date.now();
    const ownName = `Own rename ${stamp}`;
    const blueprintName = `Blueprint rename ${stamp}`;

    try {
      await client.deleteAllConversations().catch(() => {});
      await loginAsDevAdmin(page);
      seededPersona = await seedPersonaForDevAdmin(client, mockLlm.modelId, {
        label: "rename-automation",
      });
      const digest = (await client.listAutomationBlocks("action")).find(
        (b) => b.display_name === "Daily Digest"
      );
      const scheduled = (await client.listAutomationBlocks("trigger")).find(
        (b) => b.subtype === "scheduled"
      );
      const chat = (await client.listAutomationBlocks("delivery")).find(
        (b) => b.subtype === "chat"
      );
      if (!digest || !scheduled || !chat) throw new Error("seeded automation blocks not found");
      const body = {
        persona_id: seededPersona.personaId,
        trigger_block_id: scheduled.id,
        action_block_id: digest.id,
        action_params: {},
        schedule: { cron: "30 8 * * *" },
        delivery_block_id: chat.id,
      };
      const own = await client.createAutomation({ ...body, display_name: ownName });
      created.push(own.id);
      const shared = await client.createAutomation({ ...body, display_name: blueprintName });
      blueprintId = shared.id;
      created.push(shared.id);
      const actionStep = shared.steps?.find((s) => s.role === "action");
      psql(
        `UPDATE automations SET user_id = NULL, persona_id = NULL, published = true WHERE id = '${blueprintId}';`
      );
      psql(`DELETE FROM automation_instances WHERE blueprint_id = '${blueprintId}';`);
      await client.admin.attachAutomationToPersona(seededPersona.personaId, blueprintId);
      await client.enableBlueprint(blueprintId, {
        params: actionStep ? { [actionStep.id]: { focus: "e2e focus" } } : {},
      });

      await page.reload();
      await waitForChatReady(page);
      const expand = page.getByRole("button", {
        name: `Expand persona ${seededPersona.personaName}`,
      });
      await expect(async () => {
        if (await expand.isVisible()) await expand.click({ timeout: 2000 });
        await expect(page.getByTestId("workforce-automations-toggle")).toBeVisible({
          timeout: 2000,
        });
      }).toPass({ timeout: 15000 });
      const running = page.getByTestId("workforce-automations-list");
      await expect(
        running.getByRole("button", { name: `Open automation ${ownName}` })
      ).toBeVisible();
      await expect(
        running.getByRole("button", { name: `Open automation ${blueprintName}` })
      ).toBeVisible();

      // --- Own automation, from the Automations list. ---
      const renamedOwn = `Renamed own ${stamp}`;
      await page.getByRole("button", { name: /dev/i }).first().click();
      await page.getByRole("menuitem", { name: "Automations" }).click();
      const row = page.getByRole("button", { name: "Rename automation" }).first();
      await row.click();
      const field = page.getByRole("textbox", { name: "Automation name" });
      await field.fill(`  ${renamedOwn}  `);
      await field.press("Enter");
      await expect(
        page.getByTestId("chat-panel-screen").getByText(renamedOwn, { exact: true })
      ).toBeVisible();
      expect((await client.getAutomation(own.id)).display_name).toBe(renamedOwn);
      await page.getByRole("button", { name: /Back to chat/ }).click();
      // The sidebar shows it without a reload.
      await expect(
        running.getByRole("button", { name: `Open automation ${renamedOwn}` })
      ).toBeVisible();
      await expect(running.getByRole("button", { name: `Open automation ${ownName}` })).toHaveCount(
        0
      );

      // --- The blueprint's instance, from its page. ---
      await running.getByRole("button", { name: `Open automation ${blueprintName}` }).click();
      await expect(page.getByTestId("automation-name")).toHaveText(blueprintName);
      await page.getByRole("button", { name: "Rename automation" }).click();
      const instanceField = page.getByRole("textbox", { name: "Automation name" });

      // A name another of the employee's automations has is refused, with the reason.
      await instanceField.fill(renamedOwn.toUpperCase());
      await instanceField.press("Enter");
      await expect(
        page.getByRole("group", { name: "Rename automation" }).getByRole("alert")
      ).toContainText(`You already have an automation named "${renamedOwn}"`);
      expect((await client.getInstance(blueprintId)).display_name).toBe(blueprintName);

      const mine = `My copy ${stamp}`;
      await instanceField.fill(mine);
      await instanceField.press("Enter");
      await expect(page.getByTestId("automation-name")).toHaveText(mine);
      await expect(running.getByRole("button", { name: `Open automation ${mine}` })).toBeVisible();
      await expect(
        running.getByRole("button", { name: `Open automation ${blueprintName}` })
      ).toHaveCount(0);

      // The shared blueprint kept its name; only this employee's instance changed.
      expect((await client.getInstance(blueprintId)).display_name).toBe(mine);
      const library = await client.admin.listBlueprints();
      expect(library.find((b) => b.id === blueprintId)?.display_name).toBe(blueprintName);

      // Survives a reload.
      await page.reload();
      await waitForChatReady(page);
      await expect(page.getByText(mine, { exact: true }).first()).toBeVisible();
    } finally {
      for (const id of created) {
        psql(
          `DELETE FROM automation_run_deliveries WHERE step_id IN ` +
            `(SELECT id FROM automation_steps WHERE automation_id = '${id}');`
        );
        psql(
          `DELETE FROM automation_runs WHERE instance_id IN ` +
            `(SELECT id FROM automation_instances WHERE blueprint_id = '${id}');`
        );
        psql(`DELETE FROM automation_instances WHERE blueprint_id = '${id}';`);
        psql(`DELETE FROM automations WHERE id = '${id}';`);
      }
      await client.deleteAllConversations().catch(() => {});
      await seededPersona?.cleanup();
      await mockLlm.cleanup();
    }
  });
});
