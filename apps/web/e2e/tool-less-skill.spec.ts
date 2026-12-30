import { expect, test } from "@playwright/test";
import { adminApiClient } from "../../admin/e2e/fixtures/adminApi";
import { pointModelAtMockLlm } from "../../admin/e2e/fixtures/mockLlm";
import { loginAsDevAdmin, waitForChatReady } from "./fixtures/login";
import { getMockModelId, toolEnum } from "./fixtures/mockModel";
import { expandWorkforcePersona, personaCard, selectPersona } from "./fixtures/personaPicker";
import {
  devAdminUserId,
  type SeededPersona,
  seedPersonaForDevAdmin,
} from "./fixtures/seedPersonas";
import { sendMessage } from "./fixtures/sendMessage";
import {
  getCapturedChatFrames,
  getCapturedTraceEvents,
  installChatSocketCapture,
} from "./fixtures/wsCapture";

/**
 * A skill uses zero or more tools; a tool-less skill only talks.
 * End to end on the mock LLM:
 *
 *   - teach a personal skill on a persona that attaches no tools (so the
 *     checklist is empty and the skill has none), select that persona, and
 *     get an answer from the skill: the
 *     employee invokes it with the `/` picker (no routing
 *     call), the skill run's one request offers the
 *     model no tool at all and carries the skill's "What it should do" as
 *     the employee's own note in the user turn (never the system prompt),
 *     and the mock's text is the reply;
 *   - (subsumed) a shared skill whose only tool the user's security
 *     profile denies is still invocable and answers the same way — no
 *     "no skills available right now" error frame.
 *
 * Seeds and sweeps its own entities (`E2E Chat ` prefix; the
 * globalTeardown backstop deletes `E2E Chat %` skills/personas/profiles).
 */

interface CapturedRequest {
  tools?: unknown[];
  messages?: { role?: string; content?: unknown }[];
}

function contentOf(request: CapturedRequest, role: string): string {
  return (request.messages ?? [])
    .filter((m) => m.role === role)
    .map((m) => (typeof m.content === "string" ? m.content : JSON.stringify(m.content)))
    .join("\n");
}

async function errorFrames(page: Parameters<typeof getCapturedChatFrames>[0]) {
  return (await getCapturedChatFrames(page)).filter(
    (f) => (f as { type?: string }).type === "error"
  );
}

test.describe("tool-less skills answer from their instructions", () => {
  test("a personal skill taught with no tools answers in chat", async ({ page }) => {
    const client = adminApiClient();
    const mockLlm = await pointModelAtMockLlm(client, ["supervisor"]);
    let seeded: SeededPersona | undefined;
    let personalSkillId: string | undefined;
    const suffix = `${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
    const skillName = `E2E Chat tool-less Warm ${suffix}`;
    const task = `E2E: rewrite my text in a warmer tone ${suffix}.`;
    const reply = `E2E Chat tool-less warm reply ${suffix}`;

    try {
      const mockModelId = await getMockModelId(client);
      await loginAsDevAdmin(page);
      await client.deleteAllConversations().catch(() => {});
      seeded = await seedPersonaForDevAdmin(client, mockModelId, { label: "tool-less-skill" });
      const sharedPersonaName = seeded.personaName;

      await installChatSocketCapture(page);
      await page.goto("/");
      await waitForChatReady(page);

      // ---- teach it: the persona attaches no tools, so none can be checked ----
      await expandWorkforcePersona(page, sharedPersonaName);
      await page.getByRole("button", { name: /^Teach .+ a skill$/ }).click();
      await expect(page.getByText(`Teach ${sharedPersonaName} a skill`)).toBeVisible();
      await page.getByLabel("Name").fill(skillName);
      await page.getByLabel("What it should do").fill(task);
      await expect(
        page.getByText(`${sharedPersonaName} attaches no tools you can use`)
      ).toBeVisible();
      await page.getByText("Create skill").click();
      await waitForChatReady(page);

      const mine = (await client.listSkills()).find((s) => s.display_name === skillName);
      if (!mine) throw new Error(`taught skill "${skillName}" is not listed`);
      personalSkillId = mine.id;
      expect(mine.personal).toBe(true);
      expect(mine.tools).toEqual([]);

      // ---- the home persona is selected; invoke the skill ----
      await selectPersona(page, sharedPersonaName);

      mockLlm.script([{ type: "text", content: reply }]);
      const textarea = page.getByPlaceholder("Message…");
      // Narrow to the taught skill (the persona's seeded skill is listed too).
      await textarea.fill(`/${suffix}`);
      await expect(page.getByTestId("skill-picker-row")).toHaveCount(1);
      await textarea.press("Enter");
      await expect(page.getByTestId("invoked-skill-chip")).toContainText(skillName);
      await sendMessage(textarea, "hi.");
      await expect(page.getByText(reply)).toBeVisible({ timeout: 15000 });

      const requests = [...mockLlm.requests()] as CapturedRequest[];
      expect(requests).toHaveLength(1);
      expect(toolEnum(requests[0], "route", "persona_id")).toBeUndefined();
      expect(requests[0].tools ?? []).toEqual([]);
      // The employee-written task is the employee's own note in the USER
      // turn, never in the system prompt (stands).
      expect(contentOf(requests[0], "system")).not.toContain(task);
      expect(contentOf(requests[0], "user")).toContain(`<<<\n${task}\n>>>`);
      const routed = await getCapturedTraceEvents(page, "group_routed");
      expect(routed.at(-1)?.payload.persona_name).toBe(sharedPersonaName);
      expect(await errorFrames(page)).toEqual([]);
    } finally {
      if (personalSkillId) await client.deletePersonalSkill(personalSkillId).catch(() => {});
      await client.deleteAllConversations().catch(() => {});
      await seeded?.cleanup();
      await mockLlm.restore();
    }
  });

  test("a skill whose every tool the profile denies still answers", async ({ page }) => {
    const client = adminApiClient();
    const mockLlm = await pointModelAtMockLlm(client, ["supervisor"]);
    let seeded: SeededPersona | undefined;
    let profileId: string | undefined;
    let userId: string | undefined;
    const suffix = `${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
    const reply = `E2E Chat tool-less denied reply ${suffix}`;

    try {
      const mockModelId = await getMockModelId(client);
      await loginAsDevAdmin(page);
      await client.deleteAllConversations().catch(() => {});
      seeded = await seedPersonaForDevAdmin(client, mockModelId, { label: "tool-less-d" });
      userId = await devAdminUserId(client);
      const profile = await client.admin.createSecurityProfile({
        name: `E2E Chat tool-less No mock tool ${suffix}`,
        tools: [{ mcp_server_id: seeded.serverId, mcp_tool: "mock_tool", effect: "deny" }],
      });
      profileId = profile.id;
      await client.admin.setUserSecurityProfile(userId, profile.id);
      const listed = (await client.listSkills()).find((s) => s.id === seeded?.skillId);
      expect(listed?.restricted).toBe(true);

      await installChatSocketCapture(page);
      await page.goto("/");
      await waitForChatReady(page);
      const card = personaCard(page, seeded.personaName);
      if ((await card.getAttribute("aria-pressed")) !== "true") await card.click();
      await expect(card).toHaveAttribute("aria-pressed", "true");

      mockLlm.script([{ type: "text", content: reply }]);
      const textarea = page.getByPlaceholder("Message…");
      await textarea.fill("/");
      await expect(page.getByTestId("skill-picker-row").first()).toBeVisible();
      await textarea.press("Enter");
      await expect(page.getByTestId("invoked-skill-chip")).toContainText(seeded.skillDisplayName);
      await sendMessage(textarea, "Use the skill, please.");
      await expect(page.getByText(reply)).toBeVisible({ timeout: 15000 });

      const requests = [...mockLlm.requests()] as CapturedRequest[];
      expect(requests).toHaveLength(1);
      expect(requests[0].tools ?? []).toEqual([]);
      expect(await errorFrames(page)).toEqual([]);
      await expect(page.getByText(/no skills available right now/)).toHaveCount(0);
    } finally {
      if (userId) await client.admin.setUserSecurityProfile(userId, null).catch(() => {});
      if (profileId) await client.admin.deleteSecurityProfile(profileId).catch(() => {});
      await client.deleteAllConversations().catch(() => {});
      await seeded?.cleanup();
      await mockLlm.restore();
    }
  });
});
