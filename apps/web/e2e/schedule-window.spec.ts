import { expect, test } from "@playwright/test";
import { adminApiClient } from "../../admin/e2e/fixtures/adminApi";
import { psql } from "../../admin/e2e/fixtures/db";
import { setUpMockLlmProvider } from "../../admin/e2e/fixtures/mockLlm";
import { loginAsDevAdmin, waitForChatReady } from "./fixtures/login";
import { expandWorkforcePersona } from "./fixtures/personaPicker";
import { seedPersonaForDevAdmin } from "./fixtures/seedPersonas";

/**
 * An automation that runs at a random time inside a window. Through the
 * enable flow's schedule editor: tick "Run at a random time in a window", see the
 * backend's window text, enable, and find the window (never a fixed time) on the
 * automation's page with a concrete next run inside it.
 */
test.describe("random time in a window", () => {
  test("enable with a 2 hour window: window text, stored spread, next run inside the window", async ({
    page,
  }) => {
    const client = adminApiClient();
    const mockLlm = await setUpMockLlmProvider(client);
    let seededPersona: Awaited<ReturnType<typeof seedPersonaForDevAdmin>> | undefined;
    let blueprintId: string | undefined;
    const displayName = `E2E Window ${Date.now()}`;
    try {
      await loginAsDevAdmin(page);
      await client.deleteAllConversations().catch(() => {});
      seededPersona = await seedPersonaForDevAdmin(client, mockLlm.modelId, {
        label: "schedule-window",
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
      // The seeded trigger block declares the new key (an undeclared one is a 400).
      expect(
        Object.keys(
          (scheduled.parameter_schema as { properties?: Record<string, unknown> }).properties ?? {}
        )
      ).toContain("jitter_seconds");

      const created = await client.createAutomation({
        display_name: displayName,
        persona_id: seededPersona.personaId,
        trigger_block_id: scheduled.id,
        action_block_id: digest.id,
        action_params: {},
        schedule: { cron: "0 9 * * *" },
        delivery_block_id: chat.id,
      });
      blueprintId = created.id;
      psql(
        `UPDATE automations SET user_id = NULL, persona_id = NULL, published = true WHERE id = '${blueprintId}';`
      );
      psql(`DELETE FROM automation_instances WHERE blueprint_id = '${blueprintId}';`);
      await client.admin.attachAutomationToPersona(seededPersona.personaId, blueprintId);

      await page.reload();
      await waitForChatReady(page);
      await expandWorkforcePersona(page, seededPersona.personaName);
      await page.getByRole("button", { name: /^New automation on / }).click();
      await page.getByTestId(`blueprint-pill-${blueprintId}`).click();

      await expect(page.getByTestId("automation-params-form")).toBeVisible();
      await page.getByLabel("focus").fill("E2E window focus");
      await page.getByLabel("Timezone").fill("Europe/Berlin");
      await expect(page.getByTestId("schedule-preview-summary")).toHaveText(
        "Every day at 09:00 (Europe/Berlin)"
      );

      await page.getByLabel("Run at a random time in a window").check();
      await expect(page.getByLabel("Up to")).toHaveValue("2");
      await expect(page.getByTestId("schedule-preview-summary")).toHaveText(
        "Every day between 09:00 and 11:00 (Europe/Berlin)"
      );
      const windows = page.getByTestId("schedule-preview-windows").locator("li");
      await expect(windows).toHaveCount(3);
      await expect(windows.first()).toContainText("between 09:00 and 11:00 (Europe/Berlin)");
      await expect(page.getByTestId("schedule-preview-runs")).toHaveCount(0);

      // A spread over the gap is refused with the largest one the schedule allows.
      await page.getByLabel("Repeat", { exact: true }).selectOption("custom");
      await page.getByLabel("Cron expression").fill("0 * * * *");
      await expect(page.getByTestId("schedule-error")).toContainText("3540");
      await page.getByLabel("Repeat", { exact: true }).selectOption("daily");
      await expect(page.getByTestId("schedule-preview-summary")).toHaveText(
        "Every day between 09:00 and 11:00 (Europe/Berlin)"
      );

      await page.getByRole("button", { name: "Enable" }).click();
      await expect(page.getByTestId("automation-status-pill")).toHaveText("active");

      const instance = await client.getInstance(blueprintId);
      const trigger = instance.steps?.find((s) => s.role === "trigger");
      expect(trigger?.params).toMatchObject({
        cron: "0 9 * * *",
        timezone: "Europe/Berlin",
        jitter_seconds: 7200,
      });
      expect(trigger?.schedule_summary).toBe("Every day between 09:00 and 11:00 (Europe/Berlin)");
      await expect(
        page.getByText("Scheduled · Every day between 09:00 and 11:00 (Europe/Berlin)")
      ).toBeVisible();

      // The concrete next run is inside a window: 09:00 to 11:00 Berlin, rolled once.
      expect(trigger?.next_run_at).toBeTruthy();
      const next = new Date(trigger?.next_run_at as string);
      const [hours, minutes] = new Intl.DateTimeFormat("en-GB", {
        timeZone: "Europe/Berlin",
        hour: "2-digit",
        minute: "2-digit",
        hourCycle: "h23",
      })
        .format(next)
        .split(":")
        .map(Number);
      const berlinMinutes = hours * 60 + minutes;
      expect(berlinMinutes).toBeGreaterThanOrEqual(9 * 60);
      expect(berlinMinutes).toBeLessThanOrEqual(11 * 60);
    } finally {
      if (blueprintId) {
        psql(
          `DELETE FROM automation_runs WHERE instance_id IN ` +
            `(SELECT id FROM automation_instances WHERE blueprint_id = '${blueprintId}');`
        );
        psql(`DELETE FROM automation_instances WHERE blueprint_id = '${blueprintId}';`);
        psql(`DELETE FROM automations WHERE id = '${blueprintId}';`);
      }
      await client.deleteAllConversations().catch(() => {});
      await seededPersona?.cleanup();
      await mockLlm.cleanup();
    }
  });
});
