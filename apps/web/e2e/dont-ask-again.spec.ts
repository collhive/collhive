import { expect, test } from "@playwright/test";
import { adminApiClient } from "../../admin/e2e/fixtures/adminApi";
import { pointModelAtMockLlm } from "../../admin/e2e/fixtures/mockLlm";
import { loginAsDevAdmin, waitForChatReady } from "./fixtures/login";
import { getMockModelId } from "./fixtures/mockModel";
import { type SeededPersona, seedPersonaForDevAdmin } from "./fixtures/seedPersonas";
import { sendMessage } from "./fixtures/sendMessage";

/**
 * "Approve and don't ask again", end to end in the employee web app on
 * the shared mock LLM.
 *
 * The built-in `create_my_skill` is a write tool, so under the shipped workspace
 * default ("Write tools") it asks. The card offers three choices (the tool is not
 * destructive, so "Approve and don't ask again" leads). Choosing it runs the call;
 * a SECOND call of the same tool in a NEW turn, with different arguments, shows no
 * card; revoking it from Settings -> "Tools I'm not asked about" brings the card
 * back on a THIRD call. The employee's grants are removed in `finally`.
 */

test("approve and don't ask again: no card next time, until it is revoked in Settings", async ({
  page,
}) => {
  const client = adminApiClient();
  const mockLlm = await pointModelAtMockLlm(client, ["supervisor"]);
  let seeded: SeededPersona | undefined;
  const suffix = `${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
  const skill = (n: number) => `E2E Chat dont-ask skill ${n} ${suffix}`;
  const reply = (n: number) => `E2E Chat dont-ask reply ${n} ${suffix}`;
  const script = (n: number) =>
    mockLlm.script([
      {
        type: "tool_calls",
        calls: [
          {
            name: "create_my_skill",
            arguments: { name: skill(n), description: `E2E: digest ${n}.` },
          },
        ],
      },
      { type: "text", content: reply(n) },
    ]);
  const hasSkill = async (n: number) =>
    (await client.listSkills()).some((s) => s.display_name === skill(n));

  try {
    const mockModelId = await getMockModelId(client);
    await loginAsDevAdmin(page);
    await client.revokeAllMyToolAskGrants();
    await client.deleteAllConversations().catch(() => {});
    seeded = await seedPersonaForDevAdmin(client, mockModelId, { label: "dont-ask-again" });
    const builtin = await client.admin.getBuiltinTools();
    await client.admin.setPersonaServer(seeded.personaId, builtin.server_id, {
      tool_names: ["create_my_skill"],
    });
    await page.goto("/");
    await waitForChatReady(page);
    const composer = page.getByPlaceholder("Message…");

    // Turn 1: three choices, the broader approval first (the tool is not destructive).
    script(1);
    await composer.fill("Teach yourself digest skill 1.");
    await composer.press("Enter");
    const card = page.getByRole("group", { name: "Approve this action?" });
    await expect(card).toBeVisible({ timeout: 20000 });
    await expect(card.getByRole("button")).toHaveText([
      "Approve and don't ask again",
      "Approve",
      "Decline",
    ]);
    await expect(card).toContainText("Tools I'm not asked about");
    await card.getByRole("button", { name: "Approve and don't ask again" }).click();
    await expect(page.getByText(reply(1))).toBeVisible({ timeout: 20000 });
    expect(await hasSkill(1)).toBe(true);

    // Turn 2, a new turn and new arguments: the tool runs with no card.
    script(2);
    await sendMessage(page, composer, "Teach yourself digest skill 2.");
    await expect(page.getByText(reply(2))).toBeVisible({ timeout: 20000 });
    expect(await hasSkill(2)).toBe(true);
    await expect(page.getByRole("group", { name: "Approve this action?" })).toHaveCount(0);

    // Revoke it in Settings -> Tools I'm not asked about.
    await page.getByRole("button", { name: "Dev Admin" }).click();
    await page
      .getByRole("menu", { name: "Settings" })
      .getByRole("menuitem", { name: "Tools I'm not asked about" })
      .click();
    const list = page.getByTestId("tool-ask-grants");
    await expect(list.getByTestId("tool-ask-grant")).toHaveCount(1);
    await expect(list).toContainText("create_my_skill");
    await list.getByRole("button", { name: /^Revoke create_my_skill/ }).click();
    await expect(list.getByTestId("tool-ask-grants-empty")).toBeVisible();
    await page.keyboard.press("Escape");

    // Turn 3: the card is back.
    script(3);
    await sendMessage(page, composer, "Teach yourself digest skill 3.");
    const again = page.getByRole("group", { name: "Approve this action?" });
    await expect(again).toBeVisible({ timeout: 20000 });
    expect(await hasSkill(3)).toBe(false);
    await again.getByRole("button", { name: "Decline" }).click();
    await expect(page.getByText(reply(3))).toBeVisible({ timeout: 20000 });
  } finally {
    await client.revokeAllMyToolAskGrants().catch(() => {});
    await client.deleteAllConversations().catch(() => {});
    await seeded?.cleanup();
    await mockLlm.restore();
  }
});
