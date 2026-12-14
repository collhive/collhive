import type { ChatConnection } from "@collhive/api-client";
import { expect, test } from "@playwright/test";
import { getMockModelId } from "../../web/e2e/fixtures/mockModel";
import { seedPersonaForDevAdmin } from "../../web/e2e/fixtures/seedPersonas";
import { adminApiClient } from "./fixtures/adminApi";
import { loginAsDevAdmin } from "./fixtures/login";
import { pointModelAtMockLlm } from "./fixtures/mockLlm";

/**
 * The admin side of "Approve and don't ask again".
 *
 * 1. The grant is made the way the product makes it: a chat turn on the shared mock LLM calls the
 *    built-in write tool `create_my_skill`, the card (`tool_confirm_prompt`) is answered with
 *    `approved` + `dont_ask_again` over the real chat WebSocket. The Users page then lists it for
 *    the dev admin, Revoke (with its confirm) removes it, and the employee's own list is empty.
 * 2. The security profile's "Allow don't ask again" switch is turned off and on again from the
 *    profile editor and each value persists (read back through the API).
 *
 * Everything seeded is removed in `finally`.
 */
test.describe("admin side of don't ask again", () => {
  test("a user's grant shows on the Users page and Revoke removes it", async ({ page }) => {
    const client = adminApiClient();
    const mockLlm = await pointModelAtMockLlm(client, ["supervisor"]);
    let seeded: Awaited<ReturnType<typeof seedPersonaForDevAdmin>> | undefined;
    let socket: ChatConnection | undefined;
    const suffix = `${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
    const skillName = `E2E Admin dont-ask-again-admin skill ${suffix}`;

    try {
      await client.revokeAllMyToolAskGrants();
      const mockModelId = await getMockModelId(client);
      seeded = await seedPersonaForDevAdmin(client, mockModelId, { label: "admin-a" });
      const builtin = await client.admin.getBuiltinTools();
      const personaId = seeded.personaId;
      await client.admin.setPersonaServer(personaId, builtin.server_id, {
        tool_names: ["create_my_skill"],
      });
      mockLlm.script([
        {
          type: "tool_calls",
          calls: [
            {
              name: "create_my_skill",
              arguments: { name: skillName, description: "E2E: digest." },
            },
          ],
        },
        { type: "text", content: `E2E dont-ask-again-admin reply ${suffix}` },
      ]);

      // ---- the employee's choice, over the real chat socket ----
      let conversationId: string | undefined;
      socket = client.connectChat({
        onOpen: () => socket?.send("Teach yourself a digest skill.", false, undefined, [personaId]),
        onFrame: (frame) => {
          const f = frame as unknown as Record<string, unknown>;
          if (typeof f.conversation_id === "string") conversationId = f.conversation_id;
          if (f.type === "tool_confirm_prompt") {
            socket?.sendRaw({
              type: "tool_confirm_reply",
              request_id: f.request_id,
              turn_id: f.turn_id,
              conversation_id: conversationId,
              approved: true,
              dont_ask_again: true,
            });
          }
        },
      });
      await expect
        .poll(async () => (await client.listMyToolAskGrants()).map((g) => g.mcp_tool), {
          timeout: 30000,
        })
        .toEqual(["create_my_skill"]);
      socket.close();

      // ---- the Users page ----
      await loginAsDevAdmin(page);
      await page.goto("/admin/users");
      await page.getByRole("button", { name: "Actions for Dev Admin" }).click();
      await page.getByRole("menuitem", { name: "Tools not asked about" }).click();
      const panel = page.getByRole("region", { name: "Tools Dev Admin isn't asked about" });
      const item = panel.getByRole("listitem");
      await expect(item).toHaveCount(1);
      await expect(item).toContainText("create_my_skill");
      await expect(item).toHaveAttribute("data-active", "true");

      await panel.getByRole("button", { name: /^Revoke create_my_skill/ }).click();
      await page.getByRole("dialog").getByRole("button", { name: "Revoke" }).click();
      await expect(panel.getByText(/has not chosen/)).toBeVisible();
      expect(await client.listMyToolAskGrants()).toEqual([]);
    } finally {
      socket?.close();
      await client.revokeAllMyToolAskGrants().catch(() => {});
      await client.deleteAllConversations().catch(() => {});
      await seeded?.cleanup();
      await mockLlm.restore();
    }
  });

  test("the security profile's Allow don't ask again switch persists off and on", async ({
    page,
  }) => {
    const client = adminApiClient();
    const name = `E2E dont-ask-again-admin Profile ${Date.now()}`;
    let profileId: string | null = null;

    try {
      await loginAsDevAdmin(page);
      await page.goto("/admin/security-profiles");
      await page.getByRole("button", { name: "New profile" }).click();
      const create = page.getByRole("region", { name: "New security profile" });
      await create.getByLabel("Name").fill(name);
      const box = create.getByRole("checkbox", { name: /Allow "don't ask again"/ });
      await expect(box).toBeChecked(); // the default is on
      await box.uncheck();
      await create.getByRole("button", { name: "Create profile" }).click();
      await expect(create).toHaveCount(0);
      const created = (await client.admin.listSecurityProfiles()).find((p) => p.name === name);
      profileId = created?.id ?? null;
      expect(
        (await client.admin.getSecurityProfile(profileId as string)).allow_dont_ask_again
      ).toBe(false);

      // Reload: the editor shows the stored value, then turns it back on.
      await page.reload();
      await page.getByRole("button", { name: `Actions for ${name}` }).click();
      await page.getByRole("menuitem", { name: "Edit" }).click();
      const edit = page.getByRole("checkbox", { name: /Allow "don't ask again"/ });
      await expect(edit).not.toBeChecked();
      await edit.check();
      await page.getByRole("button", { name: "Save profile" }).click();
      await expect
        .poll(
          async () =>
            (await client.admin.getSecurityProfile(profileId as string)).allow_dont_ask_again
        )
        .toBe(true);
    } finally {
      if (profileId) await client.admin.deleteSecurityProfile(profileId).catch(() => {});
    }
  });
});
