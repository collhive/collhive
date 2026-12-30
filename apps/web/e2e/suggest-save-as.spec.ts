import { expect, test } from "@playwright/test";
import { adminApiClient } from "../../admin/e2e/fixtures/adminApi";
import { pointModelAtMockLlm } from "../../admin/e2e/fixtures/mockLlm";
import { loginAsDevAdmin, waitForChatReady } from "./fixtures/login";
import { getMockModelId } from "./fixtures/mockModel";
import { selectPersona } from "./fixtures/personaPicker";
import { type SeededPersona, seedPersonaForDevAdmin } from "./fixtures/seedPersonas";
import { sendMessage } from "./fixtures/sendMessage";
import { setToolsDontAsk } from "./fixtures/toolAsk";

/**
 * The built-in `suggest_save_as` tool, end to end in the
 * employee web app on the shared mock LLM.
 *
 * A persona with `suggest_save_as` and `create_my_skill` attached is asked for something; the
 * scripted model calls `suggest_save_as`. The answer shows the "Save as a skill" chip with the
 * request as its tooltip. Clicking it sends the request as the employee's next message; the
 * model then calls `create_my_skill` and the skill exists. The x hides the chip, and it stays
 * hidden after a reload.
 *
 * Each test seeds and sweeps its own entities (`E2E Chat ` prefix).
 */

type MockRequest = {
  tools?: { function?: { name?: string } }[];
  messages?: { role?: string; content?: unknown }[];
};

test.describe("the model offers to save what just happened", () => {
  test("the chip appears; a click sends the request and the model creates the skill", async ({
    page,
  }) => {
    const client = adminApiClient();
    const mockLlm = await pointModelAtMockLlm(client, ["supervisor"]);
    let seeded: SeededPersona | undefined;
    let restoreAsk: (() => Promise<void>) | undefined;
    const suffix = `${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
    const skillName = `E2E Chat save-as Weekly report ${suffix}`;
    const request = `Save how we built the weekly report as a skill called ${skillName}`;
    const reply = `E2E Chat save-as reply ${suffix}: here is the weekly report.`;
    const createdReply = `E2E Chat save-as created ${suffix}: the skill is saved.`;

    try {
      const mockModelId = await getMockModelId(client);
      await loginAsDevAdmin(page);
      await client.deleteAllConversations().catch(() => {});
      seeded = await seedPersonaForDevAdmin(client, mockModelId, { label: "save" });
      const builtin = await client.admin.getBuiltinTools();
      // Not about the approval card: let the write run.
      restoreAsk = await setToolsDontAsk(client, builtin.server_id, ["create_my_skill"]);
      await client.admin.setPersonaServer(seeded.personaId, builtin.server_id, {
        tool_names: ["suggest_save_as", "create_my_skill"],
      });

      await page.goto("/");
      await waitForChatReady(page);
      await selectPersona(page, seeded.personaName);

      mockLlm.script([
        {
          type: "tool_calls",
          calls: [
            {
              name: "suggest_save_as",
              arguments: { kind: "automation", request: "A replaced one" },
            },
            // Newlines are collapsed; the last call wins.
            { name: "suggest_save_as", arguments: { kind: "skill", request: `${request}\n` } },
          ],
        },
        { type: "text", content: reply },
      ]);
      const composer = page.getByPlaceholder("Message…");
      await sendMessage(page, composer, "Build me the weekly report.");
      await expect(page.getByText(reply)).toBeVisible({ timeout: 20000 });

      // The model was offered both attached tools.
      const requests = [...mockLlm.requests()] as MockRequest[];
      expect((requests[0].tools ?? []).map((t) => t.function?.name).sort()).toEqual([
        "create_my_skill",
        "suggest_save_as",
      ]);

      // The chip: under the answer, labelled by kind, the request as its tooltip.
      const chip = page.getByTestId("save-as-chip");
      await expect(chip).toBeVisible();
      const use = page.getByTestId("save-as-chip-use");
      await expect(use).toHaveText("Save as a skill");
      await expect(use).toHaveAttribute("title", request);

      // Clicking sends the request as the employee's next message.
      mockLlm.script([
        {
          type: "tool_calls",
          calls: [
            {
              name: "create_my_skill",
              arguments: {
                name: skillName,
                description: "E2E: build the weekly report, renewals first.",
              },
            },
          ],
        },
        { type: "text", content: createdReply },
      ]);
      await use.click();
      await expect(page.getByText(createdReply)).toBeVisible({ timeout: 20000 });
      await expect(page.getByText(request, { exact: true }).first()).toBeVisible();
      await expect(page.getByTestId("save-as-chip")).toHaveCount(0);

      // The next turn's last user message is the request.
      const all = [...mockLlm.requests()] as MockRequest[];
      const lastUser = [...(all[all.length - 1].messages ?? [])]
        .reverse()
        .find((m) => m.role === "user");
      expect(JSON.stringify(lastUser?.content)).toContain(request);

      // The model then used create_my_skill: the caller's personal skill exists.
      const created = (await client.listSkills()).find((s) => s.display_name === skillName);
      expect(created?.personal).toBe(true);
      expect(created?.persona_ids).toEqual([seeded.personaId]);
    } finally {
      await client.deleteAllConversations().catch(() => {});
      await seeded?.cleanup();
      await restoreAsk?.();
      await mockLlm.restore();
    }
  });

  test("the x hides the chip for that answer and a reload does not bring it back", async ({
    page,
  }) => {
    const client = adminApiClient();
    const mockLlm = await pointModelAtMockLlm(client, ["supervisor"]);
    let seeded: SeededPersona | undefined;
    const suffix = `${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
    const request = `Run this every Monday at 9 ${suffix}`;
    const reply = `E2E Chat save-as dismiss reply ${suffix}.`;

    try {
      const mockModelId = await getMockModelId(client);
      await loginAsDevAdmin(page);
      await client.deleteAllConversations().catch(() => {});
      seeded = await seedPersonaForDevAdmin(client, mockModelId, { label: "save-as" });
      const builtin = await client.admin.getBuiltinTools();
      // The persona attaches create_my_automation too (no dead end for the automation kind).
      await client.admin.setPersonaServer(seeded.personaId, builtin.server_id, {
        tool_names: ["suggest_save_as", "create_my_automation"],
      });

      await page.goto("/");
      await waitForChatReady(page);
      await selectPersona(page, seeded.personaName);

      mockLlm.script([
        {
          type: "tool_calls",
          calls: [{ name: "suggest_save_as", arguments: { kind: "automation", request } }],
        },
        { type: "text", content: reply },
      ]);
      const composer = page.getByPlaceholder("Message…");
      await sendMessage(page, composer, "Prepare the Monday digest.");
      await expect(page.getByText(reply)).toBeVisible({ timeout: 20000 });
      await expect(page.getByTestId("save-as-chip-use")).toHaveText("Automate this");

      // A reload shows it again (stored with the answer).
      await page.reload();
      await waitForChatReady(page);
      await expect(page.getByText(reply)).toBeVisible({ timeout: 15000 });
      await expect(page.getByTestId("save-as-chip-use")).toHaveAttribute("title", request);

      // The x hides it...
      await page.getByTestId("save-as-chip-dismiss").click();
      await expect(page.getByTestId("save-as-chip")).toHaveCount(0);

      // ...and it stays hidden after a reload.
      await page.reload();
      await waitForChatReady(page);
      await expect(page.getByText(reply)).toBeVisible({ timeout: 15000 });
      await expect(page.getByTestId("save-as-chip")).toHaveCount(0);
    } finally {
      await client.deleteAllConversations().catch(() => {});
      await seeded?.cleanup();
      await mockLlm.restore();
    }
  });
});
