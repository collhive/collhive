import { expect, test } from "@playwright/test";
import { adminApiClient } from "../../admin/e2e/fixtures/adminApi";
import { pointModelAtMockLlm } from "../../admin/e2e/fixtures/mockLlm";
import { loginAsDevAdmin, waitForChatReady } from "./fixtures/login";
import { getMockModelId } from "./fixtures/mockModel";
import { expandWorkforcePersona, selectPersona } from "./fixtures/personaPicker";
import { type SeededPersona, seedPersonaForDevAdmin } from "./fixtures/seedPersonas";
import { sendMessage } from "./fixtures/sendMessage";
import { setToolsDontAsk } from "./fixtures/toolAsk";

/**
 * (decisions 2026-11-23) - the built-in automation tools, end to end in the
 * employee web app on the shared mock LLM.
 *
 * A persona with `create_my_automation` and `delete_my_automation` attached is asked to
 * set up a scheduled automation; the scripted model calls the tool; the automation is the
 * caller's own, on that persona, and shows in the persona card's Automations section and
 * opens its page. Then the model is asked to delete it and it is gone.
 *
 * Each test seeds and sweeps its own entities (`E2E Chat ` prefix).
 */
test.describe("the model sets up and removes an automation", () => {
  test("create by asking, see it on the Automations screen, delete by asking", async ({ page }) => {
    const client = adminApiClient();
    const mockLlm = await pointModelAtMockLlm(client, ["supervisor"]);
    let seeded: SeededPersona | undefined;
    let restoreAsk: (() => Promise<void>) | undefined;
    let createdId: string | undefined;
    const suffix = `${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
    const name = `E2E Chat automation-tools Monday digest ${suffix}`;
    const createdReply = `E2E Chat automation-tools created ${suffix}`;
    const deletedReply = `E2E Chat automation-tools deleted ${suffix}`;

    try {
      const mockModelId = await getMockModelId(client);
      await loginAsDevAdmin(page);
      await client.deleteAllConversations().catch(() => {});
      seeded = await seedPersonaForDevAdmin(client, mockModelId, { label: "automation-tools" });
      const builtin = await client.admin.getBuiltinTools();
      // Not about the approval card (that is): let the writes run.
      restoreAsk = await setToolsDontAsk(client, builtin.server_id, [
        "create_my_automation",
        "delete_my_automation",
      ]);
      await client.admin.setPersonaServer(seeded.personaId, builtin.server_id, {
        tool_names: ["create_my_automation", "delete_my_automation"],
      });

      const scope = { persona_id: seeded.personaId };
      const trigger = (await client.listAutomationBlocks("trigger", scope)).find(
        (b) => b.subtype === "scheduled"
      );
      const delivery = (await client.listAutomationBlocks("delivery", scope)).find(
        (b) => b.subtype === "chat"
      );
      const action = (await client.listAutomationBlocks("action", scope)).find(
        (b) => b.subtype === "ai_step"
      );
      if (!trigger || !delivery || !action) throw new Error("seeded automation blocks missing");

      await page.goto("/");
      await waitForChatReady(page);
      await selectPersona(page, seeded.personaName);

      mockLlm.script([
        {
          type: "tool_calls",
          calls: [
            {
              name: "create_my_automation",
              arguments: {
                name,
                schedule: { cron: "0 9 * * 1", timezone: "Europe/Berlin" },
                action_block_id: action.id,
                trigger_block_id: trigger.id,
                delivery_block_id: delivery.id,
                action_params: { focus: "the week" },
              },
            },
          ],
        },
        { type: "text", content: createdReply },
      ]);
      const textarea = page.getByPlaceholder("Message…");
      await sendMessage(page, textarea, "Set up a Monday 9am digest automation.");
      await expect(page.getByText(createdReply)).toBeVisible({ timeout: 20000 });

      // The model was offered exactly the two attached tools.
      const requests = [...mockLlm.requests()] as { tools?: { function?: { name?: string } }[] }[];
      expect((requests[0].tools ?? []).map((t) => t.function?.name).sort()).toEqual([
        "create_my_automation",
        "delete_my_automation",
      ]);

      // The caller's own automation, on the answering persona, on the schedule asked for.
      const created = (await client.listAutomations()).find((a) => a.display_name === name);
      expect(created?.persona_id).toBe(seeded.personaId);
      createdId = created?.id;
      const detail = await client.getAutomation(createdId as string);
      expect(detail.steps?.find((s) => s.role === "trigger")?.params).toMatchObject({
        cron: "0 9 * * 1",
        timezone: "Europe/Berlin",
      });

      // It shows on the Automations screen: the persona card lists it and opens its page.
      await page.reload();
      await waitForChatReady(page);
      await expandWorkforcePersona(page, seeded.personaName);
      const row = page
        .getByTestId("workforce-automations-list")
        .getByRole("button", { name: `Open automation ${name}` });
      await expect(row).toBeVisible({ timeout: 15000 });
      await row.click();
      await expect(page.getByTestId("automation-run-now-button")).toBeVisible();

      // Now ask for it to be deleted.
      mockLlm.script([
        {
          type: "tool_calls",
          calls: [{ name: "delete_my_automation", arguments: { automation_id: createdId } }],
        },
        { type: "text", content: deletedReply },
      ]);
      // Back to the chat (a reload reopens the conversation the employee was last in).
      await page.goto("/");
      await waitForChatReady(page);
      const box = page.getByPlaceholder("Message…");
      await box.fill("Delete that automation.");
      await box.press("Enter");
      await expect(page.getByText(deletedReply)).toBeVisible({ timeout: 20000 });
      expect((await client.listAutomations()).some((a) => a.id === createdId)).toBe(false);
      createdId = undefined;
    } finally {
      if (createdId) await client.deleteAutomation(createdId).catch(() => {});
      await client.deleteAllConversations().catch(() => {});
      await seeded?.cleanup();
      await restoreAsk?.();
      await mockLlm.restore();
    }
  });
});
