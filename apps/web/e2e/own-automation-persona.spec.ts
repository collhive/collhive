import { expect, test } from "@playwright/test";
import { adminApiClient } from "../../admin/e2e/fixtures/adminApi";
import { psql } from "../../admin/e2e/fixtures/db";
import { pointModelAtMockLlm } from "../../admin/e2e/fixtures/mockLlm";
import { loginAsDevAdmin, waitForChatReady } from "./fixtures/login";
import { getMockModelId } from "./fixtures/mockModel";
import { expandWorkforcePersona } from "./fixtures/personaPicker";
import { disconnectDevAdmin, seedPersonaForDevAdmin } from "./fixtures/seedPersonas";

/**
 * An employee's own automation belongs to ONE persona, end to
 * end on the mock LLM:
 *
 *   1. a personal skill is taught on persona A (through the API: the
 *      browser flow is `teach-a-skill.spec.ts`);
 *   2. "+ New automation" on A's Workforce card creates the automation on A
 *      (the persona is shown read-only, never asked for);
 *   3. the builder offers the skill in its "Your skills" group (🔒 only
 *      you); the skill's step is wired to the delivery and saved;
 *   4. "Run now" runs the step as A and the result is delivered into a
 *      thread pinned to A;
 *   5. an admin disconnects the user from A: the automation turns dormant —
 *      "Paused: can't reach A" on the Automations screen — and a run is
 *      refused, naming the persona.
 *
 * Seeds and sweeps its own entities (`E2E Chat ` prefix; the globalTeardown
 * backstop deletes `E2E Chat %` personas/skills).
 */
test.describe("an own automation runs as its persona", () => {
  test("create on a card, add a personal skill step, run it, lose the persona", async ({
    page,
  }) => {
    const client = adminApiClient();
    const mockLlm = await pointModelAtMockLlm(client, ["supervisor"]);
    let seeded: Awaited<ReturnType<typeof seedPersonaForDevAdmin>> | undefined;
    let automationId: string | undefined;
    const suffix = `${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
    const skillName = `E2E Chat own-automation Recap ${suffix}`;
    const automationName = `E2E Chat own-automation Own ${suffix}`;
    const replyText = `E2E own-automation-persona personal output ${suffix}`;

    try {
      const mockModelId = await getMockModelId(client);
      await loginAsDevAdmin(page);
      await client.deleteAllConversations().catch(() => {});
      seeded = await seedPersonaForDevAdmin(client, mockModelId, {
        label: "own-automation-persona",
        tools: ["e2e_recap_lookup"],
        attachServer: true,
      });
      const persona = seeded;

      // ---- 1. teach a skill on A ----
      const mine = await client.createPersonalSkill({
        display_name: skillName,
        description: "E2E: how I like my recap.",
        persona_id: persona.personaId,
        tools: [{ mcp_server_id: persona.serverId, mcp_tool: "e2e_recap_lookup" }],
      });
      expect(mine.personal).toBe(true);

      const triggerBlocks = await client.listAutomationBlocks("trigger");
      const deliveryBlocks = await client.listAutomationBlocks("delivery");
      const scheduledTitle = triggerBlocks.find((b) => b.subtype === "scheduled")?.display_name;
      const deliveryTitle = deliveryBlocks.find((b) => b.subtype === "chat")?.display_name;
      if (!scheduledTitle || !deliveryTitle) throw new Error("seeded trigger/delivery missing");

      await page.goto("/");
      await waitForChatReady(page);

      // ---- 2. "+ New automation" on A's card creates it ON A ----
      await expandWorkforcePersona(page, persona.personaName);
      await page.getByRole("button", { name: /^New automation on / }).click();
      await expect(page.getByTestId("automation-new-persona")).toHaveText(
        `on ${persona.personaName}`
      );
      await page.getByTestId("automation-build-own").click();
      // No persona question: the card already chose.
      await expect(page.getByTestId("automation-create-persona")).toHaveText(
        `Runs as ${persona.personaName}`
      );
      await expect(page.getByTestId("automation-persona-picker")).toHaveCount(0);
      await page.getByLabel("Name").fill(automationName);
      await page.getByRole("button", { name: "Create" }).click();
      await expect(page.getByTestId("automation-persona-chip")).toHaveText(
        `Runs as ${persona.personaName}`
      );

      // ---- 3. replace the starter step by the personal skill ----
      const cards = page.locator('[data-automation-board-card="true"]');
      await expect(cards).toHaveCount(3);
      // The starter's free-prompt step is the one that is neither the trigger
      // nor the delivery.
      await cards
        .filter({ hasNotText: scheduledTitle })
        .filter({ hasNotText: deliveryTitle })
        .click();
      await page.getByRole("button", { name: "Delete step" }).click();
      await page.getByRole("button", { name: "Delete", exact: true }).click();
      await expect(cards).toHaveCount(2);

      await page.getByRole("button", { name: "+ Step" }).click();
      const yourSkills = page.getByTestId("picker-your-skills");
      await expect(yourSkills).toContainText("YOUR SKILLS");
      await expect(yourSkills.getByTestId("personal-skill-marker")).toHaveText("only you");
      await yourSkills.getByRole("button", { name: new RegExp(skillName) }).click();

      const personalCard = cards.filter({ hasText: skillName });
      await expect(personalCard).toHaveCount(1);
      await personalCard.click();
      await page.locator("#param-prompt").fill("Recap my week");

      // Feed the delivery from the personal step instead of the trigger.
      await cards.filter({ hasText: deliveryTitle }).click();
      await page.getByRole("checkbox", { name: skillName }).check({ force: true });
      await page.getByRole("checkbox", { name: scheduledTitle }).uncheck({ force: true });

      await page.getByRole("button", { name: "Save" }).click();
      await expect(page.getByText("EDITING")).toHaveCount(0, { timeout: 15000 });
      await expect(page.getByText("ACTIVE", { exact: true })).toBeVisible();

      const own = (await client.listAutomations()).find((a) => a.display_name === automationName);
      expect(own?.persona_id).toBe(persona.personaId);
      automationId = own?.id;
      const saved = await client.getAutomation(automationId as string);
      expect(saved.steps?.some((s) => s.personal_skill_id === mine.id)).toBe(true);

      // ---- 4. run it: the persona's run, delivered in a thread with A ----
      mockLlm.script([{ type: "text", content: replyText }]);
      await client.runAutomation(automationId as string);
      let status = "running";
      for (let i = 0; i < 40 && (status === "running" || status === "queued"); i++) {
        await new Promise((r) => setTimeout(r, 500));
        const runs = await client.listAutomationRuns(automationId as string, { limit: 1 });
        status = runs[0]?.status ?? "running";
      }
      expect(status).toBe("success");
      expect([...mockLlm.requests()]).toHaveLength(1);
      // The one model call carried the personal skill's step prompt.
      expect(JSON.stringify([...mockLlm.requests()][0])).toContain("Recap my week");
      const deliveries = await client.listAutomationDeliveries();
      const delivery = deliveries.find((d) => d.automation_id === automationId);
      expect(delivery?.persona_id).toBe(persona.personaId);

      // The Running list on A's card carries the automation, and its row
      // opens the delivery thread with the result.
      await page.reload();
      await waitForChatReady(page);
      await expandWorkforcePersona(page, persona.personaName);
      // The name opens the automation's page; its result thread is the
      // indented row below it.
      await page
        .getByRole("button", {
          name: new RegExp(
            `^Open the thread of ${automationName.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")}`
          ),
        })
        .click();
      await expect(page.getByText(replyText)).toBeVisible({ timeout: 15000 });

      // ---- 5. the admin disconnects the user from A: dormant ----
      await disconnectDevAdmin(client, persona.personaId);
      await page.reload();
      await waitForChatReady(page);
      await page.getByRole("button", { name: /dev/i }).first().click();
      await page.getByRole("menuitem", { name: "Automations" }).click();
      await expect(page.getByTestId("automation-dormant-label")).toHaveText(
        `Paused: can't reach ${persona.personaName}`
      );
      await expect(page.getByTestId("automation-persona-heading")).toHaveText(persona.personaName);
      await expect(page.getByRole("button", { name: "Run automation now" })).toBeDisabled();

      // The server refuses too, naming the persona and never a skill.
      let refusal = "";
      try {
        await client.runAutomation(automationId as string);
      } catch (e) {
        refusal = (e as Error).message;
      }
      expect(refusal).toContain(persona.personaName);
      expect(refusal).not.toContain(skillName);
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
      // Deleting the persona cascades its personal skills.
      await seeded?.cleanup();
      await mockLlm.restore();
    }
  });
});
