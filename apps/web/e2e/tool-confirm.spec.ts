import { expect, test } from "@playwright/test";
import { adminApiClient } from "../../admin/e2e/fixtures/adminApi";
import { pointModelAtMockLlm } from "../../admin/e2e/fixtures/mockLlm";
import { loginAsDevAdmin, waitForChatReady } from "./fixtures/login";
import { getMockModelId } from "./fixtures/mockModel";
import { type SeededPersona, seedPersonaForDevAdmin } from "./fixtures/seedPersonas";
import { sendMessage } from "./fixtures/sendMessage";

/**
 * (decisions 2026-10-31) — a tool that asks before running, end to end in the
 * employee web app on the shared mock LLM.
 *
 * The built-in `create_my_skill` is a write tool, so under the shipped workspace
 * default ("Write tools") it asks. The scripted model calls it; the turn pauses and
 * the answer bubble shows the card ("Approve this action?", the tool, its server and
 * the arguments) with nothing run yet. A reload brings the unanswered card back (the
 * stored pause). Approve resumes the SAME run: the tool runs (the skill exists) and
 * the model answers. Decline resumes it without running the tool: the model's next
 * request carries a result saying the user declined, and no skill is created.
 *
 * Each test seeds and sweeps its own entities (`E2E Chat ` prefix).
 */

interface MockRequest {
  messages?: { role?: string; content?: unknown }[];
  tools?: { function?: { name?: string } }[];
}

function toolMessages(requests: readonly unknown[]): string[] {
  return (requests as MockRequest[]).flatMap((r) =>
    (r.messages ?? []).filter((m) => m.role === "tool").map((m) => String(m.content))
  );
}

test.describe("the assistant asks before it runs a write tool", () => {
  test("the card, a reload, Approve runs the tool in the same run", async ({ page }) => {
    const client = adminApiClient();
    const mockLlm = await pointModelAtMockLlm(client, ["supervisor"]);
    let seeded: SeededPersona | undefined;
    const suffix = `${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
    const skillName = `E2E Chat tool-confirm Approve ${suffix}`;
    const reply = `E2E Chat tool-confirm reply ${suffix}: the skill is taught.`;

    try {
      const mockModelId = await getMockModelId(client);
      await loginAsDevAdmin(page);
      await client.deleteAllConversations().catch(() => {});
      seeded = await seedPersonaForDevAdmin(client, mockModelId, { label: "approve" });
      const builtin = await client.admin.getBuiltinTools();
      await client.admin.setPersonaServer(seeded.personaId, builtin.server_id, {
        tool_names: ["create_my_skill"],
      });
      await page.goto("/");
      await waitForChatReady(page);

      mockLlm.script([
        {
          type: "tool_calls",
          calls: [
            {
              name: "create_my_skill",
              arguments: { name: skillName, description: "E2E: summarise the week." },
            },
          ],
        },
        { type: "text", content: reply },
      ]);
      const composer = page.getByPlaceholder("Message…");
      await sendMessage(page, composer, "Teach yourself a weekly digest skill.");

      // The turn pauses on the card; nothing has run and nothing is answered yet.
      const card = page.getByRole("group", { name: "Approve this action?" });
      await expect(card).toBeVisible({ timeout: 20000 });
      await expect(card).toContainText("create_my_skill");
      await expect(card).toContainText(
        "Nothing has run yet. The assistant wants to run this tool."
      );
      // The built-in tool's arguments are shown as it records them (sizes only).
      await expect(card).toContainText("name_chars");
      await expect(card.getByRole("button", { name: "Approve", exact: true })).toBeEnabled();
      await expect(card.getByRole("button", { name: "Decline" })).toBeEnabled();
      await expect(page.getByText(reply)).toHaveCount(0);
      expect((await client.listSkills()).some((s) => s.display_name === skillName)).toBe(false);

      // A reload: the unanswered card comes back from the stored pause.
      await page.reload();
      await waitForChatReady(page);
      const reloaded = page.getByRole("group", { name: "Approve this action?" });
      await expect(reloaded).toBeVisible({ timeout: 15000 });

      await reloaded.getByRole("button", { name: "Approve", exact: true }).click();

      // The same run resumes: the tool ran, and the model answered.
      await expect(page.getByText(reply)).toBeVisible({ timeout: 20000 });
      await expect(page.getByRole("group", { name: "Approve this action?" })).toHaveCount(0);
      expect((await client.listSkills()).some((s) => s.display_name === skillName)).toBe(true);
      expect(toolMessages(mockLlm.requests()).some((m) => m.includes(skillName))).toBe(true);
    } finally {
      await client.deleteAllConversations().catch(() => {});
      await seeded?.cleanup();
      await mockLlm.restore();
    }
  });

  test("Decline resumes the run without running the tool, and the model is told", async ({
    page,
  }) => {
    const client = adminApiClient();
    const mockLlm = await pointModelAtMockLlm(client, ["supervisor"]);
    let seeded: SeededPersona | undefined;
    const suffix = `${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
    const skillName = `E2E Chat tool-confirm Decline ${suffix}`;
    const reply = `E2E Chat tool-confirm declined reply ${suffix}: I did not create it.`;

    try {
      const mockModelId = await getMockModelId(client);
      await loginAsDevAdmin(page);
      await client.deleteAllConversations().catch(() => {});
      seeded = await seedPersonaForDevAdmin(client, mockModelId, { label: "decline" });
      const builtin = await client.admin.getBuiltinTools();
      await client.admin.setPersonaServer(seeded.personaId, builtin.server_id, {
        tool_names: ["create_my_skill"],
      });
      await page.goto("/");
      await waitForChatReady(page);

      mockLlm.script([
        {
          type: "tool_calls",
          calls: [
            {
              name: "create_my_skill",
              arguments: { name: skillName, description: "E2E: summarise the week." },
            },
          ],
        },
        { type: "text", content: reply },
      ]);
      const composer = page.getByPlaceholder("Message…");
      await sendMessage(page, composer, "Teach yourself a weekly digest skill.");

      const card = page.getByRole("group", { name: "Approve this action?" });
      await expect(card).toBeVisible({ timeout: 20000 });
      await card.getByRole("button", { name: "Decline" }).click();

      await expect(page.getByText(reply)).toBeVisible({ timeout: 20000 });
      await expect(page.getByRole("group", { name: "Approve this action?" })).toHaveCount(0);
      // The model was told the call did not run; nothing was created.
      expect(toolMessages(mockLlm.requests()).some((m) => m.includes("declined"))).toBe(true);
      expect((await client.listSkills()).some((s) => s.display_name === skillName)).toBe(false);
    } finally {
      await client.deleteAllConversations().catch(() => {});
      await seeded?.cleanup();
      await mockLlm.restore();
    }
  });
});
