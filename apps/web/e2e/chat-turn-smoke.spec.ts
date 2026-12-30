import { expect, test } from "@playwright/test";
import { adminApiClient } from "../../admin/e2e/fixtures/adminApi";
import {
  MOCK_MODEL_DISPLAY_NAME,
  MOCK_PROVIDER_NAME,
  pointModelAtMockLlm,
} from "../../admin/e2e/fixtures/mockLlm";
import { loginAsDevAdmin } from "./fixtures/login";
import { selectPersona } from "./fixtures/personaPicker";
import { seedChatSkillForDevAdmin } from "./fixtures/seedChatSkill";
import { sendMessage } from "./fixtures/sendMessage";
import { getCapturedTraceEvents, installChatSocketCapture } from "./fixtures/wsCapture";

/**
 * The FIRST browser-level e2e spec for the
 * employee chat shell (`apps/web`): a real chat turn, end to end, on
 * the shared mock LLM provider — no LLM cost,
 * fully deterministic, and (unlike the admin harness's spec, which has
 * no LLM in its own turn loop to drive) exercises `backend/agents/
 * supervisor.py::Supervisor.run` for real: one selected persona -> the
 * `group_routed` trace event (reason `single_persona`, no
 * routing call at all) -> the persona's own run -> a plain-text reply, all
 * over the real `/ws/chat` socket.
 *
 * A SMOKE test proving the harness end to end; the dispatch itself lives
 * in `persona-dispatch.spec.ts` and `persona-selection.spec.ts`.
 */
test.describe("a real chat turn reaches a persona on the mock LLM", () => {
  test("send a message -> group_routed trace event -> assistant reply renders", async ({
    page,
  }) => {
    const client = adminApiClient();
    const mockLlm = await pointModelAtMockLlm(client, ["supervisor"]);
    let seeded: Awaited<ReturnType<typeof seedChatSkillForDevAdmin>> | undefined;
    const replyText = `E2E Chat reply ${Date.now()}`;

    try {
      const providers = await client.admin.listProviders();
      const provider = providers.find((p) => p.name === MOCK_PROVIDER_NAME);
      if (!provider) throw new Error(`mock provider ${MOCK_PROVIDER_NAME} not found`);
      const models = await client.admin.listModels(provider.id);
      const mockModel = models.find((m) => m.display_name === MOCK_MODEL_DISPLAY_NAME);
      if (!mockModel) throw new Error(`mock model ${MOCK_MODEL_DISPLAY_NAME} not found`);

      // Ensures the dev-admin user exists before connecting it to the
      // seeded persona (it's created lazily on first dev-bypass auth).
      await loginAsDevAdmin(page);
      await client.deleteAllConversations().catch(() => {});

      seeded = await seedChatSkillForDevAdmin(client, mockModel.id);

      // ONE scripted model response: with one selected
      // persona there is no routing call — the persona's own run answers
      // in plain text (it attaches no server here, so it runs tool-less).
      mockLlm.script([{ type: "text", content: replyText }]);

      await installChatSocketCapture(page);
      // Re-navigate so the capturing WebSocket constructor (installed via
      // `addInitScript`, which only applies to navigations AFTER it's
      // registered) is in place before the chat page's own socket opens.
      await page.goto("/");
      // The dev admin is connected to exactly the seeded persona here only
      // if nothing else is connected; make the selection explicit either
      // way (a new conversation cannot be sent without one).
      await selectPersona(page, seeded.personaName);
      await page.getByPlaceholder("Message…").waitFor();

      const textarea = page.getByPlaceholder("Message…");
      await sendMessage(page, textarea, "Please handle this for me.");

      await expect(page.getByText(replyText)).toBeVisible({ timeout: 15000 });

      const routedEvents = await getCapturedTraceEvents(page, "group_routed");
      expect(routedEvents.length).toBeGreaterThanOrEqual(1);
      expect(routedEvents[0].payload.persona_name).toBe(seeded.personaName);
      expect(routedEvents[0].payload.persona_id).toBe(seeded.personaId);
      expect(routedEvents[0].payload.reason).toBe("single_persona");

      // Exactly one REAL request reached the mock — the persona's own run;
      // no routing call (no "route" tool offered anywhere).
      const requests = mockLlm.requests();
      expect(requests.length).toBe(1);
      const toolNames = (requests[0].tools ?? []).map(
        (t) => (t as { function?: { name?: string } }).function?.name
      );
      expect(toolNames).not.toContain("route");
    } finally {
      await client.deleteAllConversations().catch(() => {});
      await seeded?.cleanup();
      await mockLlm.restore();
    }
  });
});
