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
 * (Decision 2026-10-20) — the built-in skill tools, end to end in the
 * employee web app on the shared mock LLM.
 *
 * A persona with the built-in `create_my_skill` attached is offered it; the
 * scripted model calls it with a name and a "What it should do"; with no
 * reload, the new skill appears in the persona card's Skills list (marked
 * "only you") and in the `/` picker; the skill is the caller's own personal
 * skill on that persona (`personal`, home persona = the answering one).
 *
 * Each test seeds and sweeps its own entities (`E2E Chat ` prefix; deleting
 * the persona cascades its personal skills).
 */

test.describe("the model teaches the persona a skill", () => {
  test("the created skill shows in the card's Skills list and the / picker without a reload", async ({
    page,
  }) => {
    const client = adminApiClient();
    const mockLlm = await pointModelAtMockLlm(client, ["supervisor"]);
    let seeded: SeededPersona | undefined;
    let restoreAsk: (() => Promise<void>) | undefined;
    const suffix = `${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
    const skillName = `E2E Chat skill-tools Digest ${suffix}`;
    const reply = `E2E Chat skill-tools reply ${suffix}: I taught you a new skill.`;

    try {
      const mockModelId = await getMockModelId(client);
      await loginAsDevAdmin(page);
      await client.deleteAllConversations().catch(() => {});
      seeded = await seedPersonaForDevAdmin(client, mockModelId, { label: "skill" });
      const builtin = await client.admin.getBuiltinTools();
      // Not about the approval card: skip the write-tool ask so the call runs.
      restoreAsk = await setToolsDontAsk(client, builtin.server_id, ["create_my_skill"]);
      await client.admin.setPersonaServer(seeded.personaId, builtin.server_id, {
        tool_names: ["create_my_skill"],
      });

      await page.goto("/");
      await waitForChatReady(page);
      await selectPersona(page, seeded.personaName);
      await expandWorkforcePersona(page, seeded.personaName);
      await expect(page.getByText(skillName)).toHaveCount(0);

      mockLlm.script([
        {
          type: "tool_calls",
          calls: [
            {
              name: "create_my_skill",
              arguments: {
                name: skillName,
                description: "E2E: summarise the week, renewals first.",
              },
            },
          ],
        },
        { type: "text", content: reply },
      ]);
      const textarea = page.getByPlaceholder("Message…");
      await sendMessage(page, textarea, "Teach yourself a weekly digest skill.");
      await expect(page.getByText(reply)).toBeVisible({ timeout: 20000 });

      // The model was offered exactly the one attached tool.
      const requests = [...mockLlm.requests()] as { tools?: { function?: { name?: string } }[] }[];
      expect((requests[0].tools ?? []).map((t) => t.function?.name)).toEqual(["create_my_skill"]);

      // No reload: the card lists the new skill, marked "only you".
      await expect(page.getByText(skillName)).toBeVisible({ timeout: 10000 });
      await expect(page.getByLabel("Only you", { exact: true }).first()).toBeVisible();

      // ...and the `/` picker offers it for this persona.
      await textarea.fill(`/${suffix}`);
      await expect(page.getByTestId("skill-picker")).toContainText(skillName);

      // It is the caller's personal skill on the answering persona.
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
});
