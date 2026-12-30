import { expect, test } from "@playwright/test";
import { adminApiClient } from "../../admin/e2e/fixtures/adminApi";
import { pointModelAtMockLlm } from "../../admin/e2e/fixtures/mockLlm";
import {
  CONNECTED_COMPOSER_PLACEHOLDER,
  loginAsDevAdmin,
  waitForChatReady,
} from "./fixtures/login";
import { getMockModelId, toolEnum } from "./fixtures/mockModel";
import { personaCard } from "./fixtures/personaPicker";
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
 * Route by persona, end to end in the employee
 * web app on the shared mock LLM.
 *
 * Access is persona CONNECTIONS only: an admin connects the user to a
 * persona (here via the same REST call the admin Users page's "Personas"
 * panel makes — `POST /api/admin/users/{user_id}/personas/{persona_id}`,
 * whose UI half `apps/admin/e2e/user-persona-connection.spec.ts`
 * drives), the persona appears in the user's picker, and a message goes to
 * it: with ONE selected persona there is no routing call —
 * the persona's own run answers. The `routed` WS frame names the answering
 * persona and the assistant turn's pill shows it.
 *
 * Each test seeds and sweeps its own entities (`E2E Chat ` prefix,
 * `globalTeardown.ts` backstop).
 */

interface RoutedFrame {
  type: "routed";
  persona_id: string;
  persona_name: string;
  persona_icon_url?: string | null;
}

function isRoutedFrame(frame: unknown): frame is RoutedFrame {
  return (
    typeof frame === "object" && frame !== null && (frame as { type?: unknown }).type === "routed"
  );
}

test.describe("route by persona", () => {
  test("an admin connects the user to a persona -> it is pre-selected -> the persona answers with no routing call", async ({
    page,
  }) => {
    const client = adminApiClient();
    const mockLlm = await pointModelAtMockLlm(client, ["supervisor"]);
    let seeded: SeededPersona | undefined;
    const replyText = `E2E Chat route reply ${Date.now()}`;

    try {
      const mockModelId = await getMockModelId(client);
      await loginAsDevAdmin(page);
      await client.deleteAllConversations().catch(() => {});

      // The persona exists, offers a skill, but the user is not connected
      // to it yet — so it is offered nowhere.
      seeded = await seedPersonaForDevAdmin(client, mockModelId, {
        label: "route-by-persona",
        connect: false,
      });
      expect((await client.listPersonas()).map((p) => p.id)).not.toContain(seeded.personaId);

      // The admin connects the user to the persona.
      const userId = await devAdminUserId(client);
      await client.admin.connectUserPersona(userId, seeded.personaId);
      expect((await client.admin.listUserPersonas(userId)).map((c) => c.persona_id)).toContain(
        seeded.personaId
      );
      // Precondition for the pre-selection assertion below: it is the ONLY
      // persona this user is connected to.
      expect(
        (await client.listPersonas()).map((p) => p.id),
        "the dev admin is connected to a persona this spec did not seed (leftover?)"
      ).toEqual([seeded.personaId]);

      await installChatSocketCapture(page);
      await page.goto("/");
      await waitForChatReady(page);

      // The picker shows it — pre-selected, since it is the only one.
      const card = personaCard(page, seeded.personaName);
      await expect(card).toBeVisible();
      await expect(card).toHaveAttribute("aria-pressed", "true");

      // One selected persona — its own run is the only call.
      mockLlm.script([{ type: "text", content: replyText }]);

      const textarea = page.getByPlaceholder("Message…");
      await sendMessage(page, textarea, "Can you look into this for me?");

      // A real reply renders.
      await expect(page.getByText(replyText)).toBeVisible({ timeout: 15000 });

      // The `routed` frame names the answering persona — nothing else.
      const routed = (await getCapturedChatFrames(page)).filter(isRoutedFrame);
      expect(routed.length).toBeGreaterThanOrEqual(1);
      expect(routed[0].persona_name).toBe(seeded.personaName);
      expect(routed[0].persona_id).toBe(seeded.personaId);
      // The ungated frame carries no skill id either;
      // the gated trace row below does.
      expect(Object.keys(routed[0]).sort()).toEqual([
        "persona_icon_url",
        "persona_id",
        "persona_name",
        "type",
      ]);
      // Redaction: the persona's name, never the skill's.
      expect(JSON.stringify(routed[0])).not.toContain(seeded.skillName);

      // The detailed-view trace event carries the same payload.
      const traced = await getCapturedTraceEvents(page, "group_routed");
      expect(traced.length).toBeGreaterThanOrEqual(1);
      expect(traced[0].payload.persona_id).toBe(seeded.personaId);
      expect(traced[0].payload.reason).toBe("single_persona");

      // The assistant turn's pill shows the persona.
      const pill = page.getByTestId("persona-indicator");
      await expect(pill).toBeVisible();
      await expect(pill.getByText(seeded.personaName, { exact: true })).toBeVisible();

      // One real model call — the persona's own run; no routing call, so
      // no `route` tool was offered anywhere.
      const requests = mockLlm.requests();
      expect(requests.length).toBe(1);
      expect(toolEnum(requests[0], "route", "persona_id")).toBeUndefined();
    } finally {
      await client.deleteAllConversations().catch(() => {});
      await seeded?.cleanup();
      await mockLlm.restore();
    }
  });

  test("with two connected personas nothing is pre-selected and sending is blocked until one is picked", async ({
    page,
  }) => {
    const client = adminApiClient();
    const mockLlm = await pointModelAtMockLlm(client, ["supervisor"]);
    let seededA: SeededPersona | undefined;
    let seededB: SeededPersona | undefined;
    const draft = `E2E Chat route blocked draft ${Date.now()}`;
    const replyText = `E2E Chat route after-pick reply ${Date.now()}`;

    try {
      const mockModelId = await getMockModelId(client);
      await loginAsDevAdmin(page);
      await client.deleteAllConversations().catch(() => {});

      seededA = await seedPersonaForDevAdmin(client, mockModelId, { label: "routeA" });
      seededB = await seedPersonaForDevAdmin(client, mockModelId, { label: "routeB" });
      expect((await client.listPersonas()).map((p) => p.id).sort()).toEqual(
        [seededA.personaId, seededB.personaId].sort()
      );

      await page.goto("/");
      await waitForChatReady(page);

      await expect(personaCard(page, seededA.personaName)).toHaveAttribute("aria-pressed", "false");
      await expect(personaCard(page, seededB.personaName)).toHaveAttribute("aria-pressed", "false");

      // The composer is connected but asks for a persona first.
      const composer = page.getByPlaceholder(CONNECTED_COMPOSER_PLACEHOLDER);
      await expect(composer).toHaveAttribute("placeholder", "Choose who to talk to above…");
      await composer.fill(draft);
      const send = page.getByRole("button", { name: "Send", exact: true });
      await expect(send).toBeDisabled();
      // Enter does not send either.
      await composer.press("Enter");
      await page.waitForTimeout(1000);
      expect(mockLlm.requests().length).toBe(0);
      await expect(composer).toHaveValue(draft);
      expect(await client.listConversations()).toHaveLength(0);

      // Picking a persona unblocks it.
      await personaCard(page, seededB.personaName).click();
      await expect(composer).toHaveAttribute("placeholder", "Message…");
      await expect(send).toBeEnabled();

      mockLlm.script([{ type: "text", content: replyText }]);
      await send.click();
      await expect(page.getByText(replyText)).toBeVisible({ timeout: 15000 });

      // One persona picked: its own run answered — no routing call.
      expect(mockLlm.requests()).toHaveLength(1);
      expect(toolEnum(mockLlm.requests()[0], "route", "persona_id")).toBeUndefined();
    } finally {
      await client.deleteAllConversations().catch(() => {});
      await seededA?.cleanup();
      await seededB?.cleanup();
      await mockLlm.restore();
    }
  });
});
