import type { CollHiveClient } from "@collhive/api-client";
import { expect, test } from "@playwright/test";
import { adminApiClient } from "../../admin/e2e/fixtures/adminApi";
import { psql } from "../../admin/e2e/fixtures/db";
import {
  MOCK_MODEL_DISPLAY_NAME,
  MOCK_PROVIDER_NAME,
  pointModelAtMockLlm,
} from "../../admin/e2e/fixtures/mockLlm";
import { loginAsDevAdmin, waitForChatReady } from "./fixtures/login";
import { expandWorkforcePersona } from "./fixtures/personaPicker";
import { connectDevAdmin, seedPersonaForDevAdmin } from "./fixtures/seedPersonas";

/**
 * Personas govern automations. A published admin blueprint
 * attached to a persona the dev admin is NOT connected to is absent from
 * the blueprint strip the Workforce panel's "+ New automation" opens; once
 * the admin connects them to that persona it appears there (under the
 * persona's own Workforce card) and enabling it works.
 *
 * Seeding mirrors `automation-view.spec.ts`: the blueprint is built
 * through `POST /api/automations` with the seeded default blocks, then
 * promoted to a shared, published blueprint via SQL (no admin shortcut
 * publishes an existing automation). Enabling needs no model call; the
 * mock model only backs the two seeded personas.
 */
async function getMockModelId(client: CollHiveClient): Promise<string> {
  const providers = await client.admin.listProviders();
  const provider = providers.find((p) => p.name === MOCK_PROVIDER_NAME);
  if (!provider) throw new Error(`mock provider ${MOCK_PROVIDER_NAME} not found`);
  const models = await client.admin.listModels(provider.id);
  const mockModel = models.find((m) => m.display_name === MOCK_MODEL_DISPLAY_NAME);
  if (!mockModel) throw new Error(`mock model ${MOCK_MODEL_DISPLAY_NAME} not found`);
  return mockModel.id;
}

test.describe("a persona governs which blueprints an employee sees and enables", () => {
  test("a blueprint appears in the Workforce panel's strip only after its persona is connected, and enabling works then", async ({
    page,
  }) => {
    const client = adminApiClient();
    const mockLlm = await pointModelAtMockLlm(client, ["supervisor"]);
    let entry: Awaited<ReturnType<typeof seedPersonaForDevAdmin>> | undefined;
    let offering: Awaited<ReturnType<typeof seedPersonaForDevAdmin>> | undefined;
    let blueprintId: string | undefined;
    const displayName = `E2E persona-governs-automation Blueprint ${Date.now()}`;

    try {
      const mockModelId = await getMockModelId(client);
      await loginAsDevAdmin(page);

      // A connected persona to open the Workforce panel from, and the
      // offering persona — deliberately NOT connected yet.
      entry = await seedPersonaForDevAdmin(client, mockModelId, { label: "governs-a" });
      offering = await seedPersonaForDevAdmin(client, mockModelId, {
        label: "governs-b",
        connect: false,
      });

      const actionBlocks = await client.listAutomationBlocks("action");
      const dailyDigestBlock = actionBlocks.find((b) => b.display_name === "Daily Digest");
      if (!dailyDigestBlock) throw new Error("seeded 'Daily Digest' ai_step block not found");
      const triggerBlocks = await client.listAutomationBlocks("trigger");
      const scheduled = triggerBlocks.find((b) => b.subtype === "scheduled");
      if (!scheduled) throw new Error("seeded 'scheduled' trigger block not found");
      const deliveryBlocks = await client.listAutomationBlocks("delivery");
      const chatDelivery = deliveryBlocks.find((b) => b.subtype === "chat");
      if (!chatDelivery) throw new Error("seeded 'chat' delivery block not found");
      const created = await client.createAutomation({
        display_name: displayName,
        // Created on a persona the caller can use, then promoted
        // to a blueprint (persona_id NULL) below.
        persona_id: entry.personaId,
        trigger_block_id: scheduled.id,
        action_block_id: dailyDigestBlock.id,
        action_params: {},
        schedule: { cron: "0 9 * * *" },
        delivery_block_id: chatDelivery.id,
      });
      blueprintId = created.id;
      psql(
        `UPDATE automations SET user_id = NULL, persona_id = NULL, published = true WHERE id = '${blueprintId}';`
      );
      psql(`DELETE FROM automation_instances WHERE blueprint_id = '${blueprintId}';`);
      await client.admin.attachAutomationToPersona(offering.personaId, blueprintId);

      // --- Not connected: the strip does not offer it. ---
      await page.reload();
      await waitForChatReady(page);
      await expandWorkforcePersona(page, entry.personaName);
      await page.getByRole("button", { name: /^New automation on / }).click();
      await expect(page.getByTestId("automation-build-own")).toBeVisible();
      await expect(page.getByTestId(`blueprint-pill-${blueprintId}`)).toHaveCount(0);

      // --- The admin connects the dev admin to the offering persona. ---
      await connectDevAdmin(client, offering.personaId);
      await page.reload();
      await waitForChatReady(page);
      await expandWorkforcePersona(page, offering.personaName);
      await page.getByRole("button", { name: /^New automation on / }).click();

      const pill = page.getByTestId(`blueprint-pill-${blueprintId}`);
      await expect(pill).toBeVisible();
      await expect(pill).not.toHaveAttribute("aria-disabled", "true");
      await pill.click();

      // The seeded "Daily Digest" block requires a non-empty `focus`.
      await expect(page.getByTestId("automation-params-form")).toBeVisible();
      await page.getByLabel("focus").fill("E2E persona-governs-automation focus");
      await page.getByRole("button", { name: "Enable" }).click();

      await expect(page.getByTestId("automation-status-pill")).toHaveText("active");
      await expect(page.getByText(displayName, { exact: true }).first()).toBeVisible();
    } finally {
      if (blueprintId) {
        psql(`DELETE FROM automation_instances WHERE blueprint_id = '${blueprintId}';`);
        psql(`DELETE FROM automations WHERE id = '${blueprintId}';`);
      }
      await offering?.cleanup();
      await entry?.cleanup();
      await mockLlm.restore();
    }
  });
});
