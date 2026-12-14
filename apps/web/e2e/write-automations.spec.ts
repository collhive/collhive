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
 * Write automations, end to end on the mock LLM.
 *
 * An own automation's step calls a write tool (the built-in `create_my_skill`: it changes
 * something we can read back, and with "Don't ask" set it has no chat card, so only the new
 * write gate stands between the model and the change):
 *
 *   1. before the owner approves it, the run refuses the call (the model is told, the skill
 *      is not created) and the page says "Needs tool approval";
 *   2. the owner approves the tool from the automation's page: the next run creates the skill;
 *   3. editing the step clears the approval: the next run refuses again, and the page asks
 *      for approval again.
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
  automationId: string,
  runsBefore: number
): Promise<string> {
  let status = "running";
  for (let i = 0; i < 60; i++) {
    await new Promise((r) => setTimeout(r, 500));
    const runs = await client.listAutomationRuns(automationId, { limit: 10 });
    if (runs.length > runsBefore && runs[0]?.status !== "running" && runs[0]?.status !== "queued") {
      status = runs[0]?.status ?? "running";
      break;
    }
  }
  return status;
}

test.describe("an automation writes only what its owner approved", () => {
  test("refused, approve on the page, runs, edit the step, refused again", async ({ page }) => {
    const client = adminApiClient();
    const mockLlm = await pointModelAtMockLlm(client, ["supervisor"]);
    let seeded: Awaited<ReturnType<typeof seedPersonaForDevAdmin>> | undefined;
    let restoreAsk: (() => Promise<void>) | undefined;
    let automationId: string | undefined;
    const suffix = `${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
    const automationName = `E2E Chat write-automations Own ${suffix}`;
    const skillName = `E2E Chat write-automations Skill ${suffix}`;
    const reply = `E2E write-automations reply ${suffix}`;
    const writeCall = {
      type: "tool_calls" as const,
      calls: [
        {
          name: "create_my_skill",
          arguments: { name: skillName, description: "E2E: written by an automation." },
        },
      ],
    };

    const skillExists = async () =>
      (await client.listSkills()).some((s) => s.display_name === skillName);

    try {
      const mockModelId = await getMockModelId(client);
      await loginAsDevAdmin(page);
      await client.deleteAllConversations().catch(() => {});
      seeded = await seedPersonaForDevAdmin(client, mockModelId, { label: "write-automations" });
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
      const own = await client.createAutomation({
        display_name: automationName,
        persona_id: persona.personaId,
        trigger_block_id: scheduled.id,
        action_block_id: digest.id,
        action_params: { focus: "first" },
        schedule: { cron: "30 8 * * *" },
        delivery_block_id: chat.id,
      });
      automationId = own.id;
      const actionStep = own.steps?.find((s) => s.role === "action");
      if (!actionStep) throw new Error("the automation has no action step");

      // ---- 1. an unapproved write is refused, and the page says so ----
      mockLlm.script([writeCall, { type: "text", content: reply }]);
      await client.runAutomation(own.id);
      expect(await settled(client, own.id, 0)).toBe("success");
      expect(await skillExists()).toBe(false);
      expect(toolMessages(mockLlm.requests()).some((m) => m.includes("has not approved it"))).toBe(
        true
      );

      const asked = await client.getAutomationStepToolApprovals(own.id, actionStep.id);
      expect(asked.needs_approval).toBe(true);
      expect(asked.tools.map((t) => [t.mcp_tool, t.writes, t.approved])).toEqual([
        ["create_my_skill", true, false],
      ]);

      await page.goto("/");
      await waitForChatReady(page);
      await expandWorkforcePersona(page, persona.personaName);
      // The persona card's Automations row says it.
      await expect(page.getByTestId("needs-tool-approval")).toBeVisible({ timeout: 15000 });

      // ---- 2. approve it on the automation's page: the next run writes ----
      await page
        .getByRole("button", { name: new RegExp(`^Open automation ${automationName}`) })
        .click();
      const hint = page.getByTestId("tool-approval-hint");
      await hint.getByRole("button", { name: "Needs tool approval" }).click();
      await expect(page.getByText("Approve tools for this step")).toBeVisible();
      await expect(page.getByTestId("tool-approval-kind")).toHaveText("(makes changes)");
      await page.getByRole("checkbox").first().check();
      await page.getByRole("button", { name: "Approve selected" }).click();
      await expect(page.getByText("Approve tools for this step")).toHaveCount(0);
      await expect(page.getByTestId("tool-approval-hint")).toHaveCount(0);
      // With nothing pending the entry stays, to see and withdraw approvals.
      await expect(page.getByTestId("tool-approvals-entry")).toBeVisible();
      expect(
        (await client.getAutomationStepToolApprovals(own.id, actionStep.id)).tools[0].approved
      ).toBe(true);

      mockLlm.script([writeCall, { type: "text", content: reply }]);
      await client.runAutomation(own.id);
      expect(await settled(client, own.id, 1)).toBe("success");
      expect(await skillExists()).toBe(true);

      // ---- 3. editing the step clears the approval ----
      const current = await client.getAutomation(own.id);
      await client.saveAutomationGraph(own.id, {
        version: current.updated_at,
        steps: (current.steps ?? []).map((s) => ({
          id: s.id,
          block_id: s.block_id,
          role: s.role,
          position: s.position,
          params: s.id === actionStep.id ? { focus: "second" } : s.params,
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
      expect(
        (await client.getAutomationStepToolApprovals(own.id, actionStep.id)).needs_approval
      ).toBe(true);
      // The seeded skill stays; the next write is refused (a different name, so a second
      // creation would be visible).
      const second = `${skillName} again`;
      mockLlm.script([
        {
          type: "tool_calls",
          calls: [
            { name: "create_my_skill", arguments: { name: second, description: "E2E: again." } },
          ],
        },
        { type: "text", content: reply },
      ]);
      await client.runAutomation(own.id);
      expect(await settled(client, own.id, 2)).toBe("success");
      expect((await client.listSkills()).some((s) => s.display_name === second)).toBe(false);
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
      await restoreAsk?.();
      await seeded?.cleanup();
      await mockLlm.restore();
    }
  });
});
