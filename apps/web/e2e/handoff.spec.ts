import { expect, test } from "@playwright/test";
import { adminApiClient } from "../../admin/e2e/fixtures/adminApi";
import { pointModelAtMockLlm } from "../../admin/e2e/fixtures/mockLlm";
import { loginAsDevAdmin, waitForChatReady } from "./fixtures/login";
import { getMockModelId, toolEnum } from "./fixtures/mockModel";
import { selectPersona } from "./fixtures/personaPicker";
import { seedPersonaForDevAdmin } from "./fixtures/seedPersonas";
import { sendMessage } from "./fixtures/sendMessage";
import { getCapturedTraceEvents, installChatSocketCapture } from "./fixtures/wsCapture";

/**
 * The `consult_persona` handoff, end to
 * end: the divider chip, the trace line, and the persona pill, on the
 * shared mock LLM.
 *
 * A consult target is another persona the
 * conversation SELECTS (`consult_persona(persona: <id>, question)`), and
 * the nested run is that persona's own run. The user selects A and B; A
 * attaches a server (so its own run has tools, and with them the consult
 * tool); B attaches nothing (its own run is one tools-free call).
 *
 * Model-call sequence for spec 1:
 *   1. The routing call — two personas selected, so the Supervisor picks
 *      A via the `route` tool (`persona_id`).
 *   2. A's own run — calls `consult_persona(persona: B, question)`.
 *   3. B's own nested run — plain text; it is the consult's tool result
 *      (`tool_calls_made = 0`).
 *   4. A's own run again, fed the consult's result — its plain text IS the
 *      answer the user sees (no Supervisor synthesis).
 */
test.describe("consult_persona handoff renders in the chat UI", () => {
  test("divider resolves, trace line shows rbac ok + tool count, pill stays the outer persona's own (I6)", async ({
    page,
  }) => {
    const client = adminApiClient();
    const mockLlm = await pointModelAtMockLlm(client, ["supervisor"]);
    let personaA: Awaited<ReturnType<typeof seedPersonaForDevAdmin>> | undefined;
    let personaB: Awaited<ReturnType<typeof seedPersonaForDevAdmin>> | undefined;
    const bAnswer = "Finance says the balance is outstanding.";
    const finalAnswer = `E2E handoff relay ${Date.now()}`;

    try {
      const mockModelId = await getMockModelId(client);

      // Ensures the dev-admin user exists before connecting it to the
      // seeded personas (created lazily on first dev-bypass auth).
      await loginAsDevAdmin(page);
      await client.deleteAllConversations().catch(() => {});

      personaA = await seedPersonaForDevAdmin(client, mockModelId, {
        label: "a",
        attachServer: true,
      });
      personaB = await seedPersonaForDevAdmin(client, mockModelId, { label: "b" });

      mockLlm.script([
        {
          type: "tool_calls",
          calls: [{ name: "route", arguments: { persona_id: personaA.personaId } }],
        },
        {
          type: "tool_calls",
          calls: [
            {
              name: "consult_persona",
              arguments: { persona: personaB.personaId, question: "What's the balance?" },
            },
          ],
        },
        { type: "text", content: bAnswer },
        { type: "text", content: finalAnswer },
      ]);

      await installChatSocketCapture(page);
      await page.goto("/");
      await waitForChatReady(page);
      await selectPersona(page, personaA.personaName);
      await selectPersona(page, personaB.personaName);

      const textarea = page.getByPlaceholder("Message…");
      await sendMessage(page, textarea, "Where do we stand on the Meridian renewal?");

      await expect(page.getByText(finalAnswer)).toBeVisible({ timeout: 15000 });

      // The divider — resolved to the "consulted <persona>" shape
      // (ConsultDivider.tsx).
      const divider = page.getByTestId("consult-divider");
      await expect(divider).toBeVisible();
      await expect(divider).toContainText(`consulted ${personaB.personaName}`);
      await expect(divider).toHaveAttribute("data-status", "success");

      // The trace line (TracePanel's persona_consulted case arm).
      await page.getByText("view full trace").click();
      await expect(
        page.getByText(
          `consult_persona → ${personaB.personaName} · rbac ok · 0 tool calls · your grants apply`
        )
      ).toBeVisible();

      // The pill — the OUTER persona (A) only, never B (I6). Scoped to the
      // assistant turn's own `PersonaIndicator`.
      const pill = page.getByTestId("persona-indicator");
      await expect(pill).toBeVisible();
      await expect(pill.getByText(personaA.personaName, { exact: true })).toBeVisible();
      await expect(pill.getByText(personaB.personaName, { exact: true })).toHaveCount(0);

      const consulted = await getCapturedTraceEvents(page, "persona_consulted");
      expect(consulted.map((e) => e.payload.status)).toEqual(["started", "success"]);
      expect(consulted[0].payload.target_persona_name).toBe(personaB.personaName);
      expect(consulted[0].payload.target_persona_id).toBe(personaB.personaId);
      expect(consulted[0].payload.target_skill_id).toBeNull();
      expect(consulted[0].payload.tool_calls).toBe(0);
      expect(consulted[1].payload.tool_calls).toBe(0);

      // Exactly the four real requests scripted above, in order.
      const requests = mockLlm.requests();
      expect(requests.length).toBe(4);
      expect(toolEnum(requests[0], "route", "persona_id")?.sort()).toEqual(
        [personaA.personaId, personaB.personaId].sort()
      );
      expect(toolEnum(requests[1], "consult_persona", "persona")).toEqual([personaB.personaId]);
    } finally {
      await client.deleteAllConversations().catch(() => {});
      await personaA?.cleanup();
      await personaB?.cleanup();
      await mockLlm.restore();
    }
  });

  test("an unselected persona is absent from consult_persona's own enum — not merely denied at dispatch", async ({
    page,
  }) => {
    const client = adminApiClient();
    const mockLlm = await pointModelAtMockLlm(client, ["supervisor"]);
    let personaA: Awaited<ReturnType<typeof seedPersonaForDevAdmin>> | undefined;
    let personaB: Awaited<ReturnType<typeof seedPersonaForDevAdmin>> | undefined;
    let personaC: Awaited<ReturnType<typeof seedPersonaForDevAdmin>> | undefined;

    try {
      const mockModelId = await getMockModelId(client);

      await loginAsDevAdmin(page);
      await client.deleteAllConversations().catch(() => {});

      personaA = await seedPersonaForDevAdmin(client, mockModelId, {
        label: "a2",
        attachServer: true,
      });
      // B is connected but deliberately NOT selected — the negative case.
      personaB = await seedPersonaForDevAdmin(client, mockModelId, { label: "b2" });
      // C is selected — the positive control: without it `consultable`
      // would be empty and `consult_persona` not registered AT ALL.
      personaC = await seedPersonaForDevAdmin(client, mockModelId, { label: "c2" });

      mockLlm.script([
        {
          type: "tool_calls",
          calls: [{ name: "route", arguments: { persona_id: personaA.personaId } }],
        },
        { type: "text", content: "No consult needed for this one." },
      ]);

      await installChatSocketCapture(page);
      await page.goto("/");
      await waitForChatReady(page);
      await selectPersona(page, personaA.personaName);
      await selectPersona(page, personaC.personaName);

      const textarea = page.getByPlaceholder("Message…");
      await sendMessage(page, textarea, "Just a simple question.");

      await expect(page.getByText("No consult needed for this one.")).toBeVisible({
        timeout: 15000,
      });

      const requests = mockLlm.requests();
      expect(requests.length).toBe(2);
      const personaEnum = toolEnum(requests[1], "consult_persona", "persona");
      if (!personaEnum) throw new Error("consult_persona was not offered on A's own run");

      expect(personaEnum).toEqual([personaC.personaId]);
      expect(personaEnum).not.toContain(personaB.personaId);
      // The answering persona itself is never a consult target.
      expect(personaEnum).not.toContain(personaA.personaId);
    } finally {
      await client.deleteAllConversations().catch(() => {});
      await personaA?.cleanup();
      await personaB?.cleanup();
      await personaC?.cleanup();
      await mockLlm.restore();
    }
  });
});
