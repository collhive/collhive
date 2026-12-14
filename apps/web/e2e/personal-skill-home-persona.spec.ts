import { expect, test } from "@playwright/test";
import { adminApiClient } from "../../admin/e2e/fixtures/adminApi";
import { pointModelAtMockLlm } from "../../admin/e2e/fixtures/mockLlm";
import { loginAsDevAdmin, waitForChatReady } from "./fixtures/login";
import { getMockModelId } from "./fixtures/mockModel";
import { selectPersona } from "./fixtures/personaPicker";
import {
  devAdminUserId,
  type SeededPersona,
  seedPersonaForDevAdmin,
} from "./fixtures/seedPersonas";

/**
 * A personal skill
 * lives on its HOME persona only, end to end on the mock LLM.
 *
 * The dev admin is connected to two personas, A (attaches the mock server)
 * and B. They teach a skill on A (through the API: the browser flow is
 * `teach-a-skill.spec.ts`). Then:
 *
 *   - a conversation that selects only B does not offer it in the `/`
 *     picker, while selecting A lists it, marked "only you";
 *   - a security profile denying the skill's tool marks it `restricted` in
 *     `GET /api/skills` and drops the tool from it — gated by the profile
 *     like any other skill.
 *
 * Seeds and sweeps its own entities (`E2E Chat ` prefix; the globalTeardown
 * backstop deletes `E2E Chat %` skills/personas/profiles).
 */
test.describe("a personal skill belongs to its home persona only", () => {
  test("it is offered under the persona it was taught on, never another, and a profile denying its tool restricts it", async ({
    page,
  }) => {
    const client = adminApiClient();
    const mockLlm = await pointModelAtMockLlm(client, ["supervisor"]);
    let home: SeededPersona | undefined;
    let other: SeededPersona | undefined;
    let profileId: string | undefined;
    let userId: string | undefined;
    const suffix = `${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
    const skillName = `E2E Chat home-persona Mine ${suffix}`;

    try {
      const mockModelId = await getMockModelId(client);
      await loginAsDevAdmin(page);
      await client.deleteAllConversations().catch(() => {});
      home = await seedPersonaForDevAdmin(client, mockModelId, {
        label: "home-a",
        attachServer: true,
      });
      other = await seedPersonaForDevAdmin(client, mockModelId, { label: "home-b" });
      userId = await devAdminUserId(client);

      const mine = await client.createPersonalSkill({
        display_name: skillName,
        description: "E2E: use the mock tool, every time.",
        persona_id: home.personaId,
        tools: [{ mcp_server_id: home.serverId, mcp_tool: "mock_tool" }],
      });
      expect(mine.personal).toBe(true);
      // The skill's only persona is its home persona.
      expect(mine.persona_ids).toEqual([home.personaId]);

      await page.goto("/");
      await waitForChatReady(page);
      const textarea = page.getByPlaceholder("Message…");

      // ---- B alone: the skill is not offered ----
      await selectPersona(page, other.personaName);
      const aCard = page.getByTestId("persona-selector").getByRole("button", {
        name: home.personaName,
      });
      await expect(aCard).toHaveAttribute("aria-pressed", "false");
      await textarea.fill("/");
      await expect(page.getByTestId("skill-picker")).toContainText(other.skillDisplayName);
      await expect(page.getByTestId("skill-picker")).not.toContainText(skillName);

      // ---- A alone: it is, marked "only you" ----
      await textarea.fill("");
      await selectPersona(page, home.personaName);
      const bCard = page.getByTestId("persona-selector").getByRole("button", {
        name: other.personaName,
      });
      if ((await bCard.getAttribute("aria-pressed")) === "true") await bCard.click();
      await expect(bCard).toHaveAttribute("aria-pressed", "false");
      await textarea.fill("/");
      const picker = page.getByTestId("skill-picker");
      await expect(picker).toContainText(skillName);
      await expect(picker).not.toContainText(other.skillDisplayName);
      await expect(picker.getByLabel("Private skill: only you can see and use it.")).toHaveCount(1);

      // ---- gated by the profile: deny the tool it reaches ----
      // A profile restricts servers and tools only (migration 0109): denying
      // the skill's one tool leaves the skill listed as `restricted`, with
      // the denied tool gone from its tools.
      const profile = await client.admin.createSecurityProfile({
        name: `E2E Chat home-persona No mock tool ${suffix}`,
        tools: [{ mcp_server_id: home.serverId, mcp_tool: "mock_tool", effect: "deny" }],
      });
      profileId = profile.id;
      await client.admin.setUserSecurityProfile(userId, profile.id);
      const gated = (await client.listSkills()).find((s) => s.id === mine.id);
      expect(gated?.restricted).toBe(true);
      expect(gated?.tools ?? []).toEqual([]);
    } finally {
      if (userId) await client.admin.setUserSecurityProfile(userId, null).catch(() => {});
      if (profileId) await client.admin.deleteSecurityProfile(profileId).catch(() => {});
      await client.deleteAllConversations().catch(() => {});
      // Deleting the home persona cascades its personal skills.
      await other?.cleanup();
      await home?.cleanup();
      await mockLlm.restore();
    }
  });
});
