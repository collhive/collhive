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
import { seedPersonaForDevAdmin } from "./fixtures/seedPersonas";

/**
 * Every automation step
 * runs as a persona, with its tools, its own run writing the output:
 *
 *   1. an admin blueprint's enabled instance runs ("Run now", the real graph
 *      runner, the mock LLM) as the persona offering it, and its delivery
 *      thread shows the PERSONA's own output;
 *   2. an employee's OWN automation (never persona-run before) runs
 *      its step as the employee's first connected persona, that persona's
 *      tool offered, its prompt in the one model call.
 *
 * Seeding mirrors `automation-view.spec.ts` (the seeded "Daily Digest"
 * free_prompt block; for 1, promoted to a shared, published blueprint via
 * SQL). The persona attaches a server (`attachServer`) and carries its own
 * prompt. Before this change the step was ONE tool-less call under the
 * free_prompt system prompt; now the one call is the persona's own run — its
 * prompt, its attached tool offered.
 */
interface CapturedRequest {
  tools?: unknown[];
  messages?: { role?: string; content?: unknown }[];
}

function offeredToolNames(request: CapturedRequest): string[] {
  return (request.tools ?? []).map(
    (t) => (t as { function?: { name?: string } }).function?.name ?? ""
  );
}

function systemText(request: CapturedRequest): string {
  return (request.messages ?? [])
    .filter((m) => m.role === "system")
    .map((m) => (typeof m.content === "string" ? m.content : JSON.stringify(m.content)))
    .join("\n");
}

async function getMockModelId(client: CollHiveClient): Promise<string> {
  const providers = await client.admin.listProviders();
  const provider = providers.find((p) => p.name === MOCK_PROVIDER_NAME);
  if (!provider) throw new Error(`mock provider ${MOCK_PROVIDER_NAME} not found`);
  const models = await client.admin.listModels(provider.id);
  const mockModel = models.find((m) => m.display_name === MOCK_MODEL_DISPLAY_NAME);
  if (!mockModel) throw new Error(`mock model ${MOCK_MODEL_DISPLAY_NAME} not found`);
  return mockModel.id;
}

test.describe("an automation step runs as the offering persona", () => {
  test("Run now on a blueprint: the persona's run, with its tools, writes the delivered output", async ({
    page,
  }) => {
    const client = adminApiClient();
    const mockLlm = await pointModelAtMockLlm(client, ["supervisor"]);
    let seededPersona: Awaited<ReturnType<typeof seedPersonaForDevAdmin>> | undefined;
    let blueprintId: string | undefined;
    const displayName = `E2E Chat persona-run Blueprint ${Date.now()}`;
    const replyText = `E2E automation-persona-run persona output ${Date.now()}`;
    const personaPrompt = `You are the E2E automation-persona-run persona ${Date.now()}.`;

    try {
      const mockModelId = await getMockModelId(client);
      await loginAsDevAdmin(page);
      await client.deleteAllConversations().catch(() => {});

      seededPersona = await seedPersonaForDevAdmin(client, mockModelId, {
        label: "automation-persona-run",
        tools: ["e2e_blueprint_lookup"],
        attachServer: true,
      });
      await client.admin.patchPersona(seededPersona.personaId, { prompt: personaPrompt });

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
        persona_id: seededPersona.personaId,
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
      await client.admin.attachAutomationToPersona(seededPersona.personaId, blueprintId);

      // --- Enable it from the strip (as automation-view.spec.ts does), then Run now. ---
      await page.reload();
      await waitForChatReady(page);
      await expandWorkforcePersona(page, seededPersona.personaName);
      await page.getByRole("button", { name: /^New automation on / }).click();
      await page.getByTestId(`blueprint-pill-${blueprintId}`).click();
      await expect(page.getByTestId("automation-params-form")).toBeVisible();
      await page.getByLabel("focus").fill("E2E automation-persona-run focus");
      await page.getByRole("button", { name: "Enable" }).click();
      await expect(page.getByTestId("automation-status-pill")).toHaveText("active");

      mockLlm.script([{ type: "text", content: replyText }]);
      await page.getByTestId("automation-run-now-button").click();
      const openThread = page.getByText("open thread ›");
      await expect(openThread).toBeVisible({ timeout: 20000 });
      await expect(page.getByTestId(/^run-history-row-/)).toContainText("ok");

      // --- The one model call was the persona's own run. ---
      const requests = [...mockLlm.requests()] as CapturedRequest[];
      expect(requests).toHaveLength(1);
      expect(offeredToolNames(requests[0])).toContain("e2e_blueprint_lookup");
      expect(systemText(requests[0])).toContain(personaPrompt);
      expect(systemText(requests[0])).not.toContain("You are completing one automated step");

      // --- And its text is what the delivery thread carries. ---
      await openThread.click();
      await expect(page.getByText(replyText)).toBeVisible();
    } finally {
      if (blueprintId) {
        psql(
          `DELETE FROM automation_run_deliveries WHERE step_id IN ` +
            `(SELECT id FROM automation_steps WHERE automation_id = '${blueprintId}');`
        );
        psql(
          `DELETE FROM automation_runs WHERE instance_id IN ` +
            `(SELECT id FROM automation_instances WHERE blueprint_id = '${blueprintId}');`
        );
        psql(`DELETE FROM automation_instances WHERE blueprint_id = '${blueprintId}';`);
        psql(`DELETE FROM automations WHERE id = '${blueprintId}';`);
      }
      await client.deleteAllConversations().catch(() => {});
      await seededPersona?.cleanup();
      await mockLlm.restore();
    }
  });

  test("an employee's own automation runs as their persona, with its tools", async ({ page }) => {
    const client = adminApiClient();
    const mockLlm = await pointModelAtMockLlm(client, ["supervisor"]);
    let seededPersona: Awaited<ReturnType<typeof seedPersonaForDevAdmin>> | undefined;
    let automationId: string | undefined;
    const displayName = `E2E Chat persona-run Own ${Date.now()}`;
    const replyText = `E2E automation-persona-run own output ${Date.now()}`;
    const personaPrompt = `You are the E2E automation-persona-run persona ${Date.now()}.`;

    try {
      const mockModelId = await getMockModelId(client);
      // Dev-bypass login creates the dev admin the persona connects to.
      await loginAsDevAdmin(page);
      seededPersona = await seedPersonaForDevAdmin(client, mockModelId, {
        label: "automation-persona-run",
        tools: ["e2e_own_lookup"],
        attachServer: true,
      });
      await client.admin.patchPersona(seededPersona.personaId, { prompt: personaPrompt });

      const actionBlocks = await client.listAutomationBlocks("action");
      const dailyDigestBlock = actionBlocks.find((b) => b.display_name === "Daily Digest");
      if (!dailyDigestBlock) throw new Error("seeded 'Daily Digest' ai_step block not found");
      const triggerBlocks = await client.listAutomationBlocks("trigger");
      const scheduled = triggerBlocks.find((b) => b.subtype === "scheduled");
      if (!scheduled) throw new Error("seeded 'scheduled' trigger block not found");
      const deliveryBlocks = await client.listAutomationBlocks("delivery");
      const chatDelivery = deliveryBlocks.find((b) => b.subtype === "chat");
      if (!chatDelivery) throw new Error("seeded 'chat' delivery block not found");
      // The employee's OWN automation — never promoted to a blueprint.
      const created = await client.createAutomation({
        display_name: displayName,
        persona_id: seededPersona.personaId,
        trigger_block_id: scheduled.id,
        action_block_id: dailyDigestBlock.id,
        action_params: { focus: "E2E automation-persona-run focus" },
        schedule: { cron: "0 9 * * *" },
        delivery_block_id: chatDelivery.id,
      });
      automationId = created.id;

      mockLlm.script([{ type: "text", content: replyText }]);
      await client.runAutomation(automationId);
      let status = "running";
      for (let i = 0; i < 40 && (status === "running" || status === "queued"); i++) {
        await new Promise((r) => setTimeout(r, 500));
        const runs = await client.listAutomationRuns(automationId, { limit: 1 });
        status = runs[0]?.status ?? "running";
      }
      expect(status).toBe("success");

      const requests = [...mockLlm.requests()] as CapturedRequest[];
      expect(requests).toHaveLength(1);
      expect(offeredToolNames(requests[0])).toContain("e2e_own_lookup");
      expect(systemText(requests[0])).toContain(personaPrompt);
      expect(systemText(requests[0])).not.toContain("You are completing one automated step");
    } finally {
      if (automationId) {
        psql(
          `DELETE FROM automation_run_deliveries WHERE step_id IN ` +
            `(SELECT id FROM automation_steps WHERE automation_id = '${automationId}');`
        );
        psql(
          `DELETE FROM automation_runs WHERE instance_id IN ` +
            `(SELECT id FROM automation_instances WHERE blueprint_id = '${automationId}');`
        );
        psql(`DELETE FROM automation_instances WHERE blueprint_id = '${automationId}';`);
        psql(`DELETE FROM automations WHERE id = '${automationId}';`);
      }
      await client.deleteAllConversations().catch(() => {});
      await seededPersona?.cleanup();
      await mockLlm.restore();
    }
  });
});
