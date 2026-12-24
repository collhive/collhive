import { randomUUID } from "node:crypto";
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
import { seedDeliveryForDevAdmin } from "./fixtures/seedDelivery";
import { seedPersonaForDevAdmin } from "./fixtures/seedPersonas";

/**
 * Retry / Continue of a failed automation run, end to end in the web
 * app: a seeded FAILED run (with the state a real failure stores) shows both
 * the run's own listing flags (`can_retry`, `wrote`, no `can_continue` — the
 * seeded run has no stored tool calls) and, in its delivery thread under the
 * failure message, a ↻ Retry that — the run having already written — asks
 * "This run may already have run tools — retry anyway?" before anything runs.
 * Cancel starts nothing.
 *
 * Seeding is direct SQL like `seedDelivery.ts` (no endpoint mints a failed
 * run or its stored state; the real writers are the graph runner and its
 * failure path, covered in the backend integration suite). No run is started
 * here: starting one is covered by `test_automation_run_retry_continue.py`
 * against the real runner.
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

test.describe("Retry / Continue of a failed automation run", () => {
  test("a failed run offers Retry in its thread, asking first because it already wrote", async ({
    page,
  }) => {
    const client = adminApiClient();
    // Registers the mock provider and model the persona seed needs.
    const mockLlm = await pointModelAtMockLlm(client, ["supervisor"]);
    let seededPersona: Awaited<ReturnType<typeof seedPersonaForDevAdmin>> | undefined;
    let seededDelivery: Awaited<ReturnType<typeof seedDeliveryForDevAdmin>> | undefined;
    let decoyConversationId: string | undefined;

    try {
      const mockModelId = await getMockModelId(client);
      await loginAsDevAdmin(page);
      await client.deleteAllConversations().catch(() => {});
      const me = await client.getMe();

      seededPersona = await seedPersonaForDevAdmin(client, mockModelId, {
        label: "retry-continue-run",
      });
      seededDelivery = await seedDeliveryForDevAdmin(client, seededPersona.personaId, {
        label: "retry-continue-run",
        pinPersona: true,
        status: "error",
      });
      // What a retryable failure stores: the run's code, and its state row
      // (a write was made; nothing else is needed for Retry).
      psql(
        `UPDATE automation_runs SET error_code = 'internal_error', finished_at = now(), ` +
          `error = 'The automation hit an unexpected error.' WHERE id = '${seededDelivery.runId}';`
      );
      psql(
        `INSERT INTO automation_run_states (run_id, graph_fingerprint, wrote) ` +
          `VALUES ('${seededDelivery.runId}', 'e2e', true);`
      );

      // The listing the Recent runs row renders from.
      const runs = await client.listAutomationRuns(seededDelivery.automationId);
      const run = runs.find((r) => r.id === seededDelivery?.runId);
      expect(run).toMatchObject({ can_retry: true, can_continue: false, wrote: true });

      decoyConversationId = randomUUID();
      psql(
        `INSERT INTO conversations (id, user_id, last_message_at) ` +
          `VALUES ('${decoyConversationId}', '${me.id}', now() + interval '1 minute');`
      );
      await page.reload();
      await waitForChatReady(page);

      await expandWorkforcePersona(page, seededPersona.personaName);
      const deliveryRow = page.getByRole("button", {
        name: new RegExp(`^Open the thread of ${seededDelivery.displayName}`),
      });
      await expect(deliveryRow).toBeVisible();
      await deliveryRow.click();

      // Under the failure message: ↻ Retry only (no stored tool calls).
      await expect(page.getByText(/E2E seeded delivery message/)).toBeVisible();
      await expect(page.getByTestId("run-redo-controls")).toBeVisible();
      await expect(page.getByRole("button", { name: "Continue", exact: true })).toHaveCount(0);

      // The run already wrote: Retry asks first, naming the generic case.
      let retryCalls = 0;
      await page.route("**/runs/*/retry", (route) => {
        retryCalls += 1;
        return route.abort();
      });
      await page.getByRole("button", { name: "Retry", exact: true }).click();
      const confirm = page.getByTestId("retry-confirm");
      await expect(confirm).toBeVisible();
      await expect(confirm).toContainText("This run may already have run tools — retry anyway?");
      await confirm.getByRole("button", { name: "Cancel" }).click();
      await expect(page.getByTestId("retry-confirm")).toHaveCount(0);
      expect(retryCalls).toBe(0);
    } finally {
      if (decoyConversationId) {
        psql(`DELETE FROM conversations WHERE id = '${decoyConversationId}';`);
      }
      await client.deleteAllConversations().catch(() => {});
      await seededDelivery?.cleanup();
      await seededPersona?.cleanup();
      await mockLlm.restore();
    }
  });
});
