import { expect, test } from "@playwright/test";
import { adminApiClient } from "../../admin/e2e/fixtures/adminApi";
import { psql } from "../../admin/e2e/fixtures/db";
import { pointModelAtMockLlm } from "../../admin/e2e/fixtures/mockLlm";
import { loginAsDevAdmin, waitForChatReady } from "./fixtures/login";
import { getMockModelId } from "./fixtures/mockModel";
import { expandWorkforcePersona } from "./fixtures/personaPicker";
import { seedPersonaForDevAdmin } from "./fixtures/seedPersonas";
import { setToolsDontAsk } from "./fixtures/toolAsk";

/**
 * Write automations for admin templates, end to end on the mock LLM.
 *
 * The enabler is the dev admin (they are also an employee). A template's AI step runs as a
 * persona that attaches the built-in `create_my_skill` (a write we can read back, with "Don't
 * ask" so only the new write gate stands in the way):
 *
 *   1. the enable form lists the write tool before enabling, and enabling asks the enabler to
 *      approve it for their own instance (the same dialog as an own automation's);
 *   2. the run then creates the skill;
 *   3. an admin edits the step: the enabler's approval is gone, the persona card and the
 *      page say "Needs tool approval", and the next run's write is refused.
 *
 * Seeds and sweeps its own entities (`E2E Chat ` prefix).
 */

interface MockRequest {
  messages?: { role?: string; content?: unknown }[];
}

function toolMessages(requests: readonly unknown[]): string[] {
  return (requests as MockRequest[]).flatMap((r) =>
    (r.messages ?? []).filter((m) => m.role === "tool").map((m) => String(m.content))
  );
}

async function settled(
  client: ReturnType<typeof adminApiClient>,
  blueprintId: string,
  runsBefore: number
): Promise<string> {
  let status = "running";
  for (let i = 0; i < 60; i++) {
    await new Promise((r) => setTimeout(r, 500));
    const runs = await client.listAutomationRuns(blueprintId, { limit: 10 });
    if (runs.length > runsBefore && runs[0]?.status !== "running" && runs[0]?.status !== "queued") {
      status = runs[0]?.status ?? "running";
      break;
    }
  }
  return status;
}

test.describe("an enabler approves a template's writes for their own instance", () => {
  test("enable, approve at enable, runs; an admin edit asks again", async ({ page }) => {
    const client = adminApiClient();
    const mockLlm = await pointModelAtMockLlm(client, ["supervisor"]);
    let seeded: Awaited<ReturnType<typeof seedPersonaForDevAdmin>> | undefined;
    let restoreAsk: (() => Promise<void>) | undefined;
    let blueprintId: string | undefined;
    const suffix = `${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
    const blueprintName = `E2E Chat write-blueprints Template ${suffix}`;
    const skillName = `E2E Chat write-blueprints TSkill ${suffix}`;
    const reply = `E2E write-blueprints template reply ${suffix}`;
    const writeCall = (name: string) => ({
      type: "tool_calls" as const,
      calls: [
        {
          name: "create_my_skill",
          arguments: { name, description: "E2E: written by a template." },
        },
      ],
    });
    const skillExists = async (name: string) =>
      (await client.listSkills()).some((s) => s.display_name === name);

    try {
      const mockModelId = await getMockModelId(client);
      await loginAsDevAdmin(page);
      await client.deleteAllConversations().catch(() => {});
      seeded = await seedPersonaForDevAdmin(client, mockModelId, { label: "write-b" });
      const persona = seeded;
      const builtin = await client.admin.getBuiltinTools();
      await client.admin.setPersonaServer(persona.personaId, builtin.server_id, {
        tool_names: ["create_my_skill"],
      });
      restoreAsk = await setToolsDontAsk(client, builtin.server_id, ["create_my_skill"]);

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
      // Promote an automation to a published template (as automation-persona-run.spec.ts does) and offer it on the persona.
      const created = await client.createAutomation({
        display_name: blueprintName,
        persona_id: persona.personaId,
        trigger_block_id: scheduled.id,
        action_block_id: digest.id,
        action_params: { focus: "first" },
        schedule: { cron: "30 8 * * *" },
        delivery_block_id: chat.id,
      });
      blueprintId = created.id;
      psql(
        `UPDATE automations SET user_id = NULL, persona_id = NULL, published = true WHERE id = '${blueprintId}';`
      );
      psql(`DELETE FROM automation_instances WHERE blueprint_id = '${blueprintId}';`);
      await client.admin.attachAutomationToPersona(persona.personaId, blueprintId);
      const template = await client.admin.getBlueprint(blueprintId);
      const aiStep = (template.steps ?? []).find((s) => s.role === "action");
      if (!aiStep) throw new Error("the template has no action step");

      // ---- 1. the enable form lists the write; enabling asks for the approval ----
      await page.goto("/");
      await waitForChatReady(page);
      await expandWorkforcePersona(page, persona.personaName);
      await page.getByRole("button", { name: /^New automation on / }).click();
      await page.getByTestId(`blueprint-pill-${blueprintId}`).click();
      await expect(page.getByTestId("automation-enable-writes-note")).toContainText(
        "create_my_skill"
      );
      await page.getByRole("button", { name: "Enable" }).click();
      await expect(page.getByText("Approve tools for this step")).toBeVisible();
      await expect(page.getByTestId("tool-approval-kind")).toHaveText("(makes changes)");
      await page.getByRole("dialog").getByRole("checkbox").first().check();
      await page.getByRole("button", { name: "Approve selected" }).click();
      await expect(page.getByTestId("automation-status-pill")).toHaveText("active");
      expect(
        (await client.getAutomationStepToolApprovals(blueprintId, aiStep.id)).tools[0].approved
      ).toBe(true);
      await expect(page.getByTestId("tool-approval-hint")).toHaveCount(0);

      // ---- 2. the approved write runs ----
      mockLlm.script([writeCall(skillName), { type: "text", content: reply }]);
      await client.runInstance(blueprintId);
      expect(await settled(client, blueprintId, 0)).toBe("success");
      expect(await skillExists(skillName)).toBe(true);

      // ---- 3. an admin edits the step: the approval is gone, the next write is refused ----
      const current = await client.admin.getBlueprint(blueprintId);
      await client.admin.saveBlueprintGraph(blueprintId, {
        version: current.updated_at,
        steps: (current.steps ?? []).map((s) => ({
          id: s.id,
          block_id: s.block_id,
          role: s.role,
          position: s.position,
          params: s.id === aiStep.id ? { focus: "second" } : (s.params ?? {}),
          output_key: s.output_key ?? null,
          container_step_id: s.container_step_id ?? null,
        })),
        edges: (current.edges ?? []).map((e) => ({
          from_step_id: e.from_step_id,
          to_step_id: e.to_step_id,
          outcome_key: e.outcome_key ?? null,
        })),
        paths: [],
      });
      const asked = await client.getAutomationStepToolApprovals(blueprintId, aiStep.id);
      expect(asked.needs_approval).toBe(true);
      expect(asked.tools.map((t) => [t.mcp_tool, t.approved])).toEqual([
        ["create_my_skill", false],
      ]);

      await page.reload();
      await waitForChatReady(page);
      await expandWorkforcePersona(page, persona.personaName);
      await expect(page.getByTestId("needs-tool-approval")).toBeVisible({ timeout: 15000 });
      await page
        .getByRole("button", { name: new RegExp(`^Open automation ${blueprintName}`) })
        .click();
      await expect(
        page.getByTestId("tool-approval-hint").getByRole("button", { name: "Needs tool approval" })
      ).toBeVisible();

      const second = `${skillName} again`;
      mockLlm.script([writeCall(second), { type: "text", content: reply }]);
      await client.runInstance(blueprintId);
      expect(await settled(client, blueprintId, 1)).toBe("success");
      expect(await skillExists(second)).toBe(false);
      expect(toolMessages(mockLlm.requests()).some((m) => m.includes("has not approved it"))).toBe(
        true
      );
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
      await restoreAsk?.();
      await seeded?.cleanup();
      await mockLlm.restore();
    }
  });
});
