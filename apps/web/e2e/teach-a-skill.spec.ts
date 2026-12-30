import { expect, test } from "@playwright/test";
import { adminApiClient } from "../../admin/e2e/fixtures/adminApi";
import { pointModelAtMockLlm } from "../../admin/e2e/fixtures/mockLlm";
import { loginAsDevAdmin, waitForChatReady } from "./fixtures/login";
import { getMockModelId, toolEnum } from "./fixtures/mockModel";
import { expandWorkforcePersona, selectPersona } from "./fixtures/personaPicker";
import { type SeededPersona, seedPersonaForDevAdmin } from "./fixtures/seedPersonas";
import { sendMessage } from "./fixtures/sendMessage";
import { getCapturedTraceEvents, installChatSocketCapture } from "./fixtures/wsCapture";

const MARKER = "Private skill: only you can see and use it.";

/**
 * Reworked — the "Teach a skill" chat
 * UI, browser-level end to end on the mock LLM: teach a skill on a persona
 * from its Workforce card, assert it appears under THAT persona's card
 * marked "only you" and in the `/` picker of a conversation with that
 * persona selected, RUN it (the mock answers), then delete it via the
 * composer's own confirm-gated affordance.
 *
 * The persona attaches the seeded server (`attachServer`), so the teach
 * checklist (the persona's attached tools) offers `mock_tool`.
 * The mock answers in plain text rather than calling the tool: a local
 * server's tool cannot be dispatched from a browser (no desktop relay).
 */
test.describe("Teach a skill", () => {
  test("teach a skill on a persona, see it under that persona and in `/`, run it, then delete it", async ({
    page,
  }) => {
    const client = adminApiClient();
    const mockLlm = await pointModelAtMockLlm(client, ["supervisor"]);
    let seeded: SeededPersona | undefined;
    const suffix = `${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
    const skillName = `E2E Chat Teach ${suffix}`;
    const reply = `E2E Chat Teach reply ${suffix}`;
    const task = `E2E: summarise something, for real, every time ${suffix}.`;

    try {
      const mockModelId = await getMockModelId(client);
      // Login first — `seedPersonaForDevAdmin` connects the dev-admin user
      // to the seeded persona, and that user is created lazily on first
      // dev-bypass auth.
      await loginAsDevAdmin(page);
      await client.deleteAllConversations().catch(() => {});
      seeded = await seedPersonaForDevAdmin(client, mockModelId, {
        label: "Teach",
        attachServer: true,
      });
      const personaName = seeded.personaName;

      await installChatSocketCapture(page);
      // The sidebar's persona list was fetched before this persona
      // existed — reload so `GET /api/personas` picks it up.
      await page.goto("/");
      await waitForChatReady(page);

      // The only persona is pre-selected, which default-
      // expands its Workforce card.
      await expandWorkforcePersona(page, personaName);
      await page.getByRole("button", { name: `Teach ${personaName} a skill`, exact: true }).click();

      await expect(page.getByText(`Teach ${personaName} a skill`)).toBeVisible();
      // The screen says where the skill will live.
      await expect(page.getByText(`It will be listed under ${personaName}`)).toBeVisible();

      await page.getByLabel("Name").fill(skillName);
      await page.getByLabel("What it should do").fill(task);

      // The checklist is backed by a real `GET
      // /api/skills/teachable-tools?persona_id=` call — the persona's
      // attached tool, grouped by its server.
      const toolCheckbox = page.getByLabel("Use tool mock_tool");
      await toolCheckbox.waitFor();
      await toolCheckbox.check();

      const createButton = page.getByText("Create skill");
      await expect(createButton).toBeEnabled();
      await createButton.click();

      // onSaved closes the composer and returns to the chat screen.
      await waitForChatReady(page);

      // ---- it appears under THE SAME persona's card, marked "only you" ----
      // (the taught-on card comes back expanded by itself)
      await expect(page.getByText(skillName)).toBeVisible();
      // (the card's marker is the lock icon alone, labelled "Only you")
      await expect(page.getByLabel("Only you", { exact: true })).toHaveCount(1);
      // No "My skills" persona exists any more.
      await expect(page.getByText("My skills")).toHaveCount(0);

      // ---- ...and in the `/` picker with that persona selected ----
      await selectPersona(page, personaName);
      const textarea = page.getByPlaceholder("Message…");
      await textarea.fill("/");
      const picker = page.getByTestId("skill-picker");
      await expect(picker).toContainText(skillName);
      await expect(picker.getByLabel(MARKER)).toHaveCount(1);

      // ---- ...and it RUNS when invoked ----
      const taught = (await client.listSkills()).find((s) => s.display_name === skillName);
      if (!taught) throw new Error(`taught skill "${skillName}" is not listed`);
      const taughtSkillId = taught.id;
      const taughtSkillName = taught.name;
      mockLlm.script([{ type: "text", content: reply }]);
      // Narrow to the taught skill (the persona's seeded skill is listed too).
      await textarea.fill(`/${suffix}`);
      await expect(picker.getByTestId("skill-picker-row")).toHaveCount(1);
      await textarea.press("Enter");
      await expect(page.getByTestId("invoked-skill-chip")).toContainText(skillName);
      await sendMessage(page, textarea, "Use my skill, please.");
      await expect(page.getByText(reply)).toBeVisible({ timeout: 15000 });
      const routed = await getCapturedTraceEvents(page, "group_routed");
      expect(routed.at(-1)?.payload.persona_name).toBe(personaName);
      expect(routed.at(-1)?.payload.reason).toBe("skill_invoked");
      expect(routed.at(-1)?.payload.skill_id).toBe(taughtSkillId);

      // What the model was sent for that turn: one request (no routing
      // call), the skill's task text, and the tool it may use.
      const turn = [...mockLlm.requests()] as {
        tools?: { function?: { name?: string; description?: string } }[];
        messages?: { role?: string; content?: unknown }[];
      }[];
      expect(turn).toHaveLength(1);
      expect(toolEnum(turn[0], "route", "persona_id")).toBeUndefined();
      // A personal skill with tools carries its "What it should do" in the
      // description of the tool it exposes (it has no system-prompt text).
      const toolDescriptions = (turn[0].tools ?? [])
        .map((t) => t.function?.description ?? "")
        .join("\n");
      expect(toolDescriptions).toContain(task);
      const offered = (turn[0].tools ?? []).map((t) => t.function?.name ?? "");
      // A single-tool skill's model-facing tool name is the skill's slug.
      expect(offered).toContain(taughtSkillName);

      // Open it back up for editing/deletion via the always-visible pencil
      // icon button (`WorkforceSkillRow.tsx`). A new conversation
      // was started by the turn, so the sidebar is back to its list; the card
      // is expanded.
      await expandWorkforcePersona(page, personaName);
      await page.getByLabel(`Edit skill ${skillName}`).click();

      await expect(page.getByText(`Edit "${skillName}"`)).toBeVisible();

      await page.getByText("Delete skill").click();
      await expect(page.getByText(`Delete "${skillName}"?`)).toBeVisible();
      await page.getByRole("button", { name: "Delete", exact: true }).click();

      // Deletion's own onSaved returns to the chat screen the same way
      // create's did.
      await waitForChatReady(page);

      await expect(page.getByText(skillName)).not.toBeVisible();
    } finally {
      await client.deleteAllConversations().catch(() => {});
      // A personal skill is never visible to the admin skill surface;
      // deleting its home persona cascades it, and a skill
      // that survives a failed run is `E2E Chat ...`-named and swept by
      // globalTeardown.
      await seeded?.cleanup();
      await mockLlm.restore();
    }
  });
});
