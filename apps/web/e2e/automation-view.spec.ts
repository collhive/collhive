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
 * The new-automation screen and the automation instance view
 * end to end: enabling a published admin blueprint from the blueprint strip,
 * landing on its instance detail, running it, and the run showing up in
 * both the instance's own run history and the delivery list behind the
 * thread strip (closes the refetch that surfaces the delivery now
 * waits for the run to actually settle).
 *
 * Seeding: there is no admin blueprint-AUTHORING shortcut for "publish an
 * existing automation" (the composer only authors new ones from scratch), so this
 * builds the blueprint the same way `AutomationsScreen`'s own "+ New"
 * starter flow does — `POST /api/automations` with the SEEDED default
 * blocks (scheduled trigger -> the seeded "Daily Digest" free_prompt
 * ai_step -> chat delivery, see `backend/db/seed.py::seed_automation_blocks`)
 * — then promotes it to a shared blueprint and drops the auto-created
 * private instance directly via SQL, mirroring `seedDelivery.ts`'s own
 * "no API for this, seed directly" precedent. A `free_prompt` ai_step
 * needs no skill/RBAC seeding at all (no tools) and resolves its
 * model from the `supervisor` model list — the SAME setting
 * `pointModelAtMockLlm` here already points at the mock, so the run below
 * is a REAL dispatch through the real graph runner, not a simulation.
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

test.describe("the new-automation screen / the automation instance view", () => {
  test("enable a published blueprint from the strip -> instance view -> run now -> run appears in history and its thread shows the delivery strip", async ({
    page,
  }) => {
    const client = adminApiClient();
    const mockLlm = await pointModelAtMockLlm(client, ["supervisor"]);
    let seededPersona: Awaited<ReturnType<typeof seedPersonaForDevAdmin>> | undefined;
    let blueprintId: string | undefined;
    const displayName = `E2E Chat Blueprint ${Date.now()}`;
    const replyText = `E2E automation run reply ${Date.now()}`;

    try {
      const mockModelId = await getMockModelId(client);
      await loginAsDevAdmin(page);
      await client.deleteAllConversations().catch(() => {});

      seededPersona = await seedPersonaForDevAdmin(client, mockModelId, { label: "view-b" });

      // --- Seed the blueprint (see module docstring for why direct-API + SQL) ---
      // trigger_block_id/delivery_block_id are REQUIRED on AutomationCreate
      // (no backend seeded-default fallback any more), so
      // this resolves the seeded 'scheduled'/'chat' blocks the same way
      // `AutomationsScreen`'s own starter flow does.
      const actionBlocks = await client.listAutomationBlocks("action");
      const dailyDigestBlock = actionBlocks.find((b) => b.display_name === "Daily Digest");
      if (!dailyDigestBlock) {
        throw new Error("seeded 'Daily Digest' free_prompt ai_step block not found");
      }
      const triggerBlocks = await client.listAutomationBlocks("trigger");
      const scheduledTriggerBlock = triggerBlocks.find((b) => b.subtype === "scheduled");
      if (!scheduledTriggerBlock) {
        throw new Error("seeded 'scheduled' trigger block not found");
      }
      const deliveryBlocks = await client.listAutomationBlocks("delivery");
      const chatDeliveryBlock = deliveryBlocks.find((b) => b.subtype === "chat");
      if (!chatDeliveryBlock) {
        throw new Error("seeded 'chat' delivery block not found");
      }
      const created = await client.createAutomation({
        display_name: displayName,
        persona_id: seededPersona.personaId,
        trigger_block_id: scheduledTriggerBlock.id,
        action_block_id: dailyDigestBlock.id,
        action_params: {},
        schedule: { cron: "0 9 * * *" },
        delivery_block_id: chatDeliveryBlock.id,
      });
      blueprintId = created.id;
      psql(
        `UPDATE automations SET user_id = NULL, persona_id = NULL, published = true WHERE id = '${blueprintId}';`
      );
      psql(`DELETE FROM automation_instances WHERE blueprint_id = '${blueprintId}';`);
      // The dev admin sees and may enable it only through a
      // connected persona that offers it.
      await client.admin.attachAutomationToPersona(seededPersona.personaId, blueprintId);

      // --- the new-automation screen: reach it via any expanded persona's own
      // "+ New automation" entrypoint (not persona-scoped — the blueprint
      // strip lists every blueprint any connected persona offers).
      // ---
      await page.reload();
      await waitForChatReady(page);
      await expandWorkforcePersona(page, seededPersona.personaName);
      await page.getByRole("button", { name: /^New automation on / }).click();

      const pill = page.getByTestId(`blueprint-pill-${blueprintId}`);
      await expect(pill).toBeVisible();
      await expect(pill).toBeEnabled();
      await pill.click();

      // --- Enable flow: the params/schedule form. The seeded "Daily
      // Digest" block REQUIRES a non-empty `focus` (a real bug seen against the full stack:
      // the form pre-fills it empty, which the backend rejects as
      // missing — not a hand-built overlay bug, an actual required field
      // this spec must satisfy like any real user would). ---
      await expect(page.getByTestId("automation-params-form")).toBeVisible();
      await page.getByLabel("focus").fill("E2E automation focus");
      // The schedule editor re-opens the blueprint's
      // `0 9 * * *` as Daily; set Weekly weekdays in an explicit zone and
      // check the backend's own summary before enabling.
      await expect(page.getByLabel("Repeat", { exact: true })).toHaveValue("daily");
      await page.getByLabel("Repeat", { exact: true }).selectOption("weekly");
      await page.getByRole("button", { name: "Weekdays" }).click();
      await page.getByLabel("Time", { exact: true }).fill("09:00");
      await page.getByLabel("Timezone").fill("Europe/Berlin");
      await expect(page.getByTestId("schedule-preview-summary")).toHaveText(
        "Weekdays at 09:00 (Europe/Berlin)"
      );
      await page.getByRole("button", { name: "Enable" }).click();

      // --- Lands on the automation instance view (AutomationInstanceScreen). ---
      await expect(page.getByTestId("automation-status-pill")).toBeVisible();
      await expect(page.getByTestId("automation-status-pill")).toHaveText("active");
      const instance = await client.getInstance(blueprintId);
      const scheduled = instance.steps?.find((st) => st.role === "trigger");
      expect(scheduled?.params).toMatchObject({ cron: "0 9 * * 1-5", timezone: "Europe/Berlin" });
      await expect(page.getByText(displayName, { exact: true }).first()).toBeVisible();
      await expect(page.getByText("This automation hasn't run yet.")).toBeVisible();

      // --- Run now, over the real graph runner + mock LLM. free_prompt
      // makes exactly ONE model call (no chat policy configured in this
      // harness's database, so the guard short-circuits with zero calls
      // — see ai_step_dispatch.py::_screen_prompt_or_none). ---
      mockLlm.script([{ type: "text", content: replyText }]);
      await page.getByTestId("automation-run-now-button").click();

      // The run appears in history only once
      // pollAutomationRunUntilTerminal observes it as terminal — this IS
      // the behaviour under test, not an incidental wait.
      const openThread = page.getByText("open thread ›");
      await expect(openThread).toBeVisible({ timeout: 20000 });
      await expect(page.getByTestId(/^run-history-row-/)).toContainText("ok");

      // --- The delivery thread itself carries the delivered message. ---
      await openThread.click();
      await expect(page.getByText(replyText)).toBeVisible();

      // --- And the delivery list feeding the thread strip picked it up too
      // (closes — the refetch the pre- race missed): the strip only
      // shows for a thread present in that list. ---
      await expect(page.getByTestId("delivery-thread-strip")).toContainText(displayName);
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

  /**
   * The UI half — `WebhookCredentialsSection`
   * on the instance view. Builds a blueprint with TWO independent
   * `trigger/webhook -> ai_step -> delivery/chat` chains (no shared node
   * between them — sidesteps the graph validator's fan-in/`output_key`
   * rule entirely, which a single shared action or delivery step would
   * have triggered) so `enable_blueprint` mints TWO
   * `automation_trigger_webhooks` rows
   * (no single-trigger constraint): chain A is minted directly
   * by `createAutomation`'s own `trigger_block_id`, chain B is added via
   * a `saveAutomationGraph` PUT before promoting to a shared blueprint —
   * same "no admin authoring shortcut, build it the same way the app's
   * own client would" precedent as the test above. No mock-LLM script is
   * queued — this spec never runs the automation, only enables it and
   * exercises the credentials section, so no model call ever happens.
   */
  test("a blueprint with TWO webhook trigger steps: enabling mints two credentials, both rows render, and rotating one leaves the other's URL untouched", async ({
    page,
  }) => {
    const client = adminApiClient();
    const mockLlm = await pointModelAtMockLlm(client, ["supervisor"]);
    let seededPersona: Awaited<ReturnType<typeof seedPersonaForDevAdmin>> | undefined;
    let blueprintId: string | undefined;
    let webhookBlockAId: string | undefined;
    let webhookBlockBId: string | undefined;
    const displayName = `E2E Chat Two-Webhook Blueprint ${Date.now()}`;
    const suffix = `${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;

    try {
      const mockModelId = await getMockModelId(client);
      await loginAsDevAdmin(page);
      await client.deleteAllConversations().catch(() => {});

      seededPersona = await seedPersonaForDevAdmin(client, mockModelId, { label: "view-d" });

      // --- Two DISTINCT webhook trigger blocks, so each row's step_name
      // is independently identifiable in the DOM. ---
      const webhookBlockA = await client.admin.createAutomationBlock({
        kind: "trigger",
        subtype: "webhook",
        display_name: `E2E Chat Webhook Trigger A ${suffix}`,
        config: { auth_type: "token" },
        parameter_schema: {},
      });
      webhookBlockAId = webhookBlockA.id;
      const webhookBlockB = await client.admin.createAutomationBlock({
        kind: "trigger",
        subtype: "webhook",
        display_name: `E2E Chat Webhook Trigger B ${suffix}`,
        config: { auth_type: "token" },
        parameter_schema: {},
      });
      webhookBlockBId = webhookBlockB.id;

      const actionBlocks = await client.listAutomationBlocks("action");
      const dailyDigestBlock = actionBlocks.find((b) => b.display_name === "Daily Digest");
      if (!dailyDigestBlock) {
        throw new Error("seeded 'Daily Digest' free_prompt ai_step block not found");
      }
      // trigger_block_id/delivery_block_id are REQUIRED on AutomationCreate
      // (no backend seeded-default fallback any more).
      const deliveryBlocks = await client.listAutomationBlocks("delivery");
      const chatDeliveryBlock = deliveryBlocks.find((b) => b.subtype === "chat");
      if (!chatDeliveryBlock) {
        throw new Error("seeded 'chat' delivery block not found");
      }

      // --- Chain A, minted directly by create (mirrors the single-webhook
      // test above). ---
      const created = await client.createAutomation({
        display_name: displayName,
        persona_id: seededPersona.personaId,
        trigger_block_id: webhookBlockAId,
        action_block_id: dailyDigestBlock.id,
        action_params: { focus: "Chain A focus" },
        delivery_block_id: chatDeliveryBlock.id,
      });
      blueprintId = created.id;
      const triggerA = created.steps?.find((s) => s.role === "trigger");
      const actionA = created.steps?.find((s) => s.role === "action");
      const deliveryA = created.steps?.find((s) => s.role === "delivery");
      if (!triggerA || !actionA || !deliveryA) {
        throw new Error(
          "createAutomation did not return the expected trigger/action/delivery steps"
        );
      }

      // --- Chain B, added via a whole-graph save — a SECOND, fully
      // independent trigger/webhook -> ai_step -> delivery/chat chain, no
      // node shared with chain A (no fan-in, so no output_key needed on
      // either chain). ---
      const triggerBId = crypto.randomUUID();
      const actionBId = crypto.randomUUID();
      const deliveryBId = crypto.randomUUID();
      const saved = await client.saveAutomationGraph(blueprintId, {
        steps: [
          {
            id: triggerA.id,
            block_id: triggerA.block_id,
            role: triggerA.role,
            position: triggerA.position,
            params: triggerA.params ?? {},
            output_key: triggerA.output_key ?? null,
            container_step_id: null,
          },
          {
            id: actionA.id,
            block_id: actionA.block_id,
            role: actionA.role,
            position: actionA.position,
            params: actionA.params ?? {},
            output_key: actionA.output_key ?? null,
            container_step_id: null,
          },
          {
            id: deliveryA.id,
            block_id: deliveryA.block_id,
            role: deliveryA.role,
            position: deliveryA.position,
            params: deliveryA.params ?? {},
            output_key: deliveryA.output_key ?? null,
            container_step_id: null,
          },
          {
            id: triggerBId,
            block_id: webhookBlockBId,
            role: "trigger",
            position: 1,
            params: {},
            output_key: null,
            container_step_id: null,
          },
          {
            id: actionBId,
            block_id: dailyDigestBlock.id,
            role: "action",
            position: 1,
            params: { focus: "Chain B focus" },
            output_key: null,
            container_step_id: null,
          },
          {
            id: deliveryBId,
            block_id: deliveryA.block_id,
            role: "delivery",
            position: 1,
            params: {},
            output_key: null,
            container_step_id: null,
          },
        ],
        edges: [
          ...(created.edges ?? []).map((e) => ({
            from_step_id: e.from_step_id,
            to_step_id: e.to_step_id,
            outcome_key: e.outcome_key ?? null,
          })),
          { from_step_id: triggerBId, to_step_id: actionBId, outcome_key: null },
          { from_step_id: actionBId, to_step_id: deliveryBId, outcome_key: null },
        ],
        paths: [],
        version: created.updated_at,
      });
      expect(saved.webhooks?.length).toBe(1); // only chain B's trigger is NEW at save time

      psql(
        `UPDATE automations SET user_id = NULL, persona_id = NULL, published = true WHERE id = '${blueprintId}';`
      );
      psql(`DELETE FROM automation_instances WHERE blueprint_id = '${blueprintId}';`);
      // The dev admin sees and may enable it only through a
      // connected persona that offers it.
      await client.admin.attachAutomationToPersona(seededPersona.personaId, blueprintId);

      // --- Enable via the real UI (same entrypoint as the test above). ---
      await page.reload();
      await waitForChatReady(page);
      await expandWorkforcePersona(page, seededPersona.personaName);
      await page.getByRole("button", { name: /^New automation on / }).click();
      const pill = page.getByTestId(`blueprint-pill-${blueprintId}`);
      await expect(pill).toBeVisible();
      await pill.click();

      // Both action steps' `focus` params are already baked in above and
      // pre-filled by the form (`AutomationParamsForm` pre-fills every
      // field from the step's own current params) — Enable needs no
      // manual field entry.
      await expect(page.getByTestId("automation-params-form")).toBeVisible();
      await page.getByRole("button", { name: "Enable" }).click();
      await expect(page.getByTestId("automation-status-pill")).toBeVisible();

      // --- Both rows render. Resolve each row's real step_id via the
      // node-side admin client (same dev-admin identity as the browser
      // session) rather than a fragile text-scoped DOM query — the
      // component's rotate buttons are keyed by `step_id` exactly. ---
      const instance = await client.getInstance(blueprintId);
      expect(instance.webhooks?.length).toBe(2);
      const webhookA = instance.webhooks?.find((w) => w.step_id === triggerA.id);
      const webhookB = instance.webhooks?.find((w) => w.step_id === triggerBId);
      if (!webhookA || !webhookB) {
        throw new Error("expected one webhook credential per trigger/webhook step");
      }

      await expect(page.getByTestId("webhook-credentials")).toBeVisible();
      await expect(page.getByText(`E2E Chat Webhook Trigger A ${suffix}`)).toBeVisible();
      await expect(page.getByText(`E2E Chat Webhook Trigger B ${suffix}`)).toBeVisible();
      await expect(page.getByText(webhookA.url)).toBeVisible();
      const urlBBefore = webhookB.url;
      await expect(page.getByText(urlBBefore)).toBeVisible();

      // --- the REAL "untouched" property is B's
      // stored credential — its `secret_hash` — not merely its non-secret
      // URL (rotation is deliberately IN PLACE, same URL for the rotated
      // row too, so a URL-only check can't fail even if B were rotated as
      // well) and not `secret` (always NULL on every GET by construction,
      // so that assertion held even before this fix). Read straight off
      // the DB, before A's rotate, to compare against after. ---
      const secretHashBBefore = psql(
        `SELECT secret_hash FROM automation_trigger_webhooks WHERE step_id = '${triggerBId}';`
      );
      expect(secretHashBBefore).toBeTruthy();
      const secretHashABefore = psql(
        `SELECT secret_hash FROM automation_trigger_webhooks WHERE step_id = '${triggerA.id}';`
      );
      expect(secretHashABefore).toBeTruthy();

      // --- Rotate A's credential (by its own rotate_token).
      // B's row must render throughout, completely
      // untouched. ---
      await page.getByTestId(`webhook-rotate-${webhookA.rotate_token}`).click();
      await page.getByTestId(`webhook-rotate-confirm-${webhookA.rotate_token}`).click();
      await expect(page.getByRole("alert").filter({ hasText: /shown only once/i })).toBeVisible();
      // B's row is unaffected by A's reveal replacing A's own row content.
      await expect(page.getByText(`E2E Chat Webhook Trigger B ${suffix}`)).toBeVisible();
      await expect(page.getByText(urlBBefore)).toBeVisible();

      await page.getByRole("button", { name: "Done" }).click();
      await expect(page.getByRole("alert").filter({ hasText: /shown only once/i })).toHaveCount(0);

      // --- B's credential was never rotated — confirmed server-side by
      // its OWN secret_hash being byte-identical before/after, the
      // property that actually distinguishes "rotated" from "not
      // rotated". ---
      const secretHashBAfter = psql(
        `SELECT secret_hash FROM automation_trigger_webhooks WHERE step_id = '${triggerBId}';`
      );
      expect(secretHashBAfter).toBe(secretHashBBefore);

      const afterRotate = await client.getInstance(blueprintId);
      const webhookBAfter = afterRotate.webhooks?.find((w) => w.step_id === triggerBId);
      expect(webhookBAfter?.url).toBe(urlBBefore);
      expect(webhookBAfter?.secret).toBeNull();
      const webhookAAfter = afterRotate.webhooks?.find((w) => w.step_id === triggerA.id);
      expect(webhookAAfter?.url).toBe(webhookA.url); // rotation never changes the URL, only the secret
      // Sanity check the other half of the claim: A's OWN secret_hash
      // really did change (otherwise "B unchanged" would be a vacuously
      // true statement about a rotate that changed nothing at all).
      const secretHashAAfter = psql(
        `SELECT secret_hash FROM automation_trigger_webhooks WHERE step_id = '${triggerA.id}';`
      );
      expect(secretHashAAfter).not.toBe(secretHashABefore);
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
      if (webhookBlockAId)
        await client.admin.deleteAutomationBlock(webhookBlockAId).catch(() => {});
      if (webhookBlockBId)
        await client.admin.deleteAutomationBlock(webhookBlockBId).catch(() => {});
      await client.deleteAllConversations().catch(() => {});
      await seededPersona?.cleanup();
      await mockLlm.restore();
    }
  });
});
