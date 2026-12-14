import { expect, type Page, test } from "@playwright/test";
import { adminApiClient } from "../../admin/e2e/fixtures/adminApi";
import { pointModelAtMockLlm } from "../../admin/e2e/fixtures/mockLlm";
import { loginAsDevAdmin, waitForChatReady } from "./fixtures/login";
import { getMockModelId, toolEnum } from "./fixtures/mockModel";
import { personaCard, selectPersona } from "./fixtures/personaPicker";
import {
  connectDevAdmin,
  disconnectDevAdmin,
  type SeededPersona,
  seedPersonaForDevAdmin,
} from "./fixtures/seedPersonas";
import { sendMessage } from "./fixtures/sendMessage";
import { getCapturedTraceEvents, installChatSocketCapture } from "./fixtures/wsCapture";

/** The Workforce sidebar's card for a persona, open (its toggle reads "Collapse persona X"). */
function expandedCard(page: Page, name: string) {
  return page.getByRole("button", { name: `Collapse persona ${name}`, expanded: true });
}

/**
 * Persona-selection specs, rewritten:
 * Access is persona CONNECTIONS only, the picker lists
 * exactly the caller's connected personas (no "Automatic" card), the only
 * persona is pre-selected. with ONE selected persona there
 * is no routing call (its own run answers); with several, the routing call
 * picks a persona — `route(persona_id)`, a closed enum over exactly the
 * selected personas — and that persona's run answers.
 *
 * Each test seeds and sweeps its own entities (`fixtures/seedPersonas.ts`,
 * `E2E Chat ` prefix, swept by `globalTeardown.ts` as a backstop). Every
 * persona-by-name locator is scoped to the picker's own `data-testid` root
 * (`fixtures/personaPicker.ts::personaCard`).
 */

/** Fails loudly if the dev admin is connected to anything besides *expected*. */
async function expectConnectedExactly(
  client: ReturnType<typeof adminApiClient>,
  expected: SeededPersona[]
): Promise<void> {
  const listed = await client.listPersonas();
  expect(
    listed.map((p) => p.id).sort(),
    "the dev admin is connected to a persona this spec did not seed — a leftover from an " +
      "interrupted run? (globalTeardown sweeps `E2E Chat %` personas)"
  ).toEqual(expected.map((p) => p.personaId).sort());
}

test.describe("persona selection from connections", () => {
  test("one connected persona: no Automatic card, pre-selected, the persona answers and its card stays open", async ({
    page,
  }) => {
    const client = adminApiClient();
    const mockLlm = await pointModelAtMockLlm(client, ["supervisor"]);
    let seededA: SeededPersona | undefined;
    const replyText = `E2E Chat single reply ${Date.now()}`;

    try {
      const mockModelId = await getMockModelId(client);
      await loginAsDevAdmin(page);
      await client.deleteAllConversations().catch(() => {});

      seededA = await seedPersonaForDevAdmin(client, mockModelId, { label: "OnlyA" });
      await expectConnectedExactly(client, [seededA]);

      await installChatSocketCapture(page);
      await page.goto("/");
      await waitForChatReady(page);

      const picker = page.getByTestId("persona-selector");
      // Exactly one card — the connected persona — and no "Automatic" card.
      await expect(picker.getByRole("button")).toHaveCount(1);
      await expect(picker.getByText("Automatic")).toHaveCount(0);
      // Pre-selected: the only persona is the only possible choice.
      await expect(personaCard(page, seededA.personaName)).toHaveAttribute("aria-pressed", "true");
      await expect(expandedCard(page, seededA.personaName)).toBeVisible();

      mockLlm.script([{ type: "text", content: replyText }]);

      const textarea = page.getByPlaceholder("Message…");
      await textarea.fill("Please handle this for me.");
      await textarea.press("Enter");

      await expect(page.getByText(replyText)).toBeVisible({ timeout: 15000 });

      const routedEvents = await getCapturedTraceEvents(page, "group_routed");
      expect(routedEvents.length).toBeGreaterThanOrEqual(1);
      expect(routedEvents[0].payload.persona_name).toBe(seededA.personaName);
      expect(routedEvents[0].payload.reason).toBe("single_persona");

      // One selected persona — no routing call; its own run
      // is the only model call.
      const requests = mockLlm.requests();
      expect(requests.length).toBe(1);
      expect(toolEnum(requests[0], "route", "persona_id")).toBeUndefined();

      // The conversation still has its persona after the reply: the `/` picker
      // (`pickerSelectionIds`, fed from the server-authoritative
      // `conversation_created` selection) lists its skill, and its sidebar card
      // is open. The card alone proves nothing about the selection: the open
      // set only ever grows.
      await expect(expandedCard(page, seededA.personaName)).toBeVisible();
      const composer = page.getByPlaceholder("Message…");
      await composer.fill("/");
      await expect(page.getByTestId("skill-picker")).toContainText(seededA.skillDisplayName);
      await composer.press("Escape");
      await composer.fill("");
    } finally {
      await client.deleteAllConversations().catch(() => {});
      await seededA?.cleanup();
      await mockLlm.restore();
    }
  });

  test("an unconnected persona is offered nowhere — API or picker — until connected", async ({
    page,
  }) => {
    const client = adminApiClient();
    const mockLlm = await pointModelAtMockLlm(client, ["supervisor"]);
    let seededA: SeededPersona | undefined;
    let seededB: SeededPersona | undefined;

    try {
      const mockModelId = await getMockModelId(client);
      await loginAsDevAdmin(page);
      await client.deleteAllConversations().catch(() => {});

      seededA = await seedPersonaForDevAdmin(client, mockModelId, { label: "OfferedA" });
      // Negative case: the dev admin is NOT connected to B.
      seededB = await seedPersonaForDevAdmin(client, mockModelId, {
        label: "HiddenB",
        connect: false,
      });

      // API level: GET /api/personas as the dev-admin identity (the same
      // identity the "dev" bearer and the cookie session authenticate as).
      const before = await client.listPersonas();
      expect(before.map((p) => p.id)).toContain(seededA.personaId);
      expect(before.map((p) => p.id)).not.toContain(seededB.personaId);
      // GET /api/skills agrees: B's skill is not listed either.
      const skillsBefore = await client.listSkills();
      expect(skillsBefore.map((s) => s.id)).toContain(seededA.skillId);
      expect(skillsBefore.map((s) => s.id)).not.toContain(seededB.skillId);

      // UI level: the real picker.
      await page.goto("/");
      await waitForChatReady(page);
      await expect(personaCard(page, seededA.personaName)).toBeVisible();
      await expect(personaCard(page, seededB.personaName)).toHaveCount(0);

      // Negative control: connecting B makes it appear in both places.
      await connectDevAdmin(client, seededB.personaId);

      const after = await client.listPersonas();
      expect(after.map((p) => p.id)).toContain(seededB.personaId);
      const skillsAfter = await client.listSkills();
      expect(skillsAfter.map((s) => s.id)).toContain(seededB.skillId);

      await page.reload();
      await waitForChatReady(page);
      await expect(personaCard(page, seededB.personaName)).toBeVisible();
    } finally {
      await client.deleteAllConversations().catch(() => {});
      await seededA?.cleanup();
      await seededB?.cleanup();
      await mockLlm.restore();
    }
  });

  test("several selected: the routing enum is exactly the selected personas", async ({ page }) => {
    const client = adminApiClient();
    const mockLlm = await pointModelAtMockLlm(client, ["supervisor"]);
    let seededA: SeededPersona | undefined;
    let seededC: SeededPersona | undefined;
    // A third persona the dev admin IS connected to but never selects —
    // without it the selected personas' skills would be every skill the
    // caller can reach, and the restricted/unrestricted enums would be
    // identical. Its skill must never appear in
    // the captured routing enum.
    let seededDistractor: SeededPersona | undefined;
    const replyText = `E2E Chat scoped reply ${Date.now()}`;

    try {
      const mockModelId = await getMockModelId(client);
      await loginAsDevAdmin(page);
      await client.deleteAllConversations().catch(() => {});

      seededA = await seedPersonaForDevAdmin(client, mockModelId, { label: "ScopedA" });
      seededC = await seedPersonaForDevAdmin(client, mockModelId, { label: "ScopedC" });
      seededDistractor = await seedPersonaForDevAdmin(client, mockModelId, {
        label: "ScopedDistractor",
      });
      await expectConnectedExactly(client, [seededA, seededC, seededDistractor]);

      await installChatSocketCapture(page);
      await page.goto("/");
      await waitForChatReady(page);

      // Several personas: nothing is pre-selected.
      for (const p of [seededA, seededC, seededDistractor]) {
        await expect(personaCard(page, p.personaName)).toHaveAttribute("aria-pressed", "false");
      }

      await personaCard(page, seededA.personaName).click();
      await personaCard(page, seededC.personaName).click();
      await expect(personaCard(page, seededA.personaName)).toHaveAttribute("aria-pressed", "true");
      await expect(personaCard(page, seededC.personaName)).toHaveAttribute("aria-pressed", "true");
      await expect(personaCard(page, seededDistractor.personaName)).toHaveAttribute(
        "aria-pressed",
        "false"
      );

      mockLlm.script([
        {
          type: "tool_calls",
          calls: [{ name: "route", arguments: { persona_id: seededC.personaId } }],
        },
        { type: "text", content: replyText },
      ]);

      const textarea = page.getByPlaceholder("Message…");
      await textarea.fill("Please handle this for me.");
      await textarea.press("Enter");

      await expect(page.getByText(replyText)).toBeVisible({ timeout: 15000 });

      const routedEvents = await getCapturedTraceEvents(page, "group_routed");
      expect(routedEvents.length).toBeGreaterThanOrEqual(1);
      expect(routedEvents[0].payload.persona_name).toBe(seededC.personaName);
      expect(routedEvents[0].payload.reason).toBe("routed");

      // The routing call picks among exactly the selected personas (epic
      // `route(persona_id)`), never the connected distractor.
      const enumValues = toolEnum(mockLlm.requests()[0], "route", "persona_id") ?? [];
      expect(enumValues).not.toContain(seededDistractor.personaId);
      expect([...enumValues].sort()).toEqual([seededA.personaId, seededC.personaId].sort());

      // The first persona of the selection is the open card in the Workforce
      // sidebar (UX.md, "Which persona starts expanded"). C's collapsed state
      // is not asserted: every unopened card reads "Expand persona", so it says
      // nothing about the selection. The routing enum above is the real check.
      await expect(expandedCard(page, seededA.personaName)).toBeVisible();
    } finally {
      await client.deleteAllConversations().catch(() => {});
      await seededA?.cleanup();
      await seededC?.cleanup();
      await seededDistractor?.cleanup();
      await mockLlm.restore();
    }
  });

  test("a persona the caller is disconnected from blocks the composer once none is reachable", async ({
    page,
  }) => {
    const client = adminApiClient();
    const mockLlm = await pointModelAtMockLlm(client, ["supervisor"]);
    let seededA: SeededPersona | undefined;
    const reply1 = `E2E Chat unavail reply1 ${Date.now()}`;

    try {
      const mockModelId = await getMockModelId(client);
      await loginAsDevAdmin(page);
      await client.deleteAllConversations().catch(() => {});

      seededA = await seedPersonaForDevAdmin(client, mockModelId, { label: "UnavailA" });
      await expectConnectedExactly(client, [seededA]);

      await page.goto("/");
      await waitForChatReady(page);
      await expect(personaCard(page, seededA.personaName)).toHaveAttribute("aria-pressed", "true");

      mockLlm.script([{ type: "text", content: reply1 }]);
      const textarea = page.getByPlaceholder("Message…");
      await textarea.fill("First message.");
      await textarea.press("Enter");
      await expect(page.getByText(reply1)).toBeVisible({ timeout: 15000 });

      // The admin disconnects the user from A — it drops out of the
      // conversation's routing set.
      await disconnectDevAdmin(client, seededA.personaId);

      // Reload forces a `ConversationDetail.personas` refetch carrying the
      // server-computed `available` flag.
      await page.reload();
      // Every persona of this conversation is unavailable — the composer is
      // disabled and its notice says so, once.
      const droppedOut =
        "None of this conversation's personas is available — pick a persona to continue, or start a new conversation.";
      await expect(page.getByTestId("persona-block-notice")).toHaveText(droppedOut, {
        timeout: 15000,
      });
      // The blocked composer carries the notice as its placeholder.
      await expect(page.getByPlaceholder(droppedOut)).toBeDisabled();
      await expect(page.getByPlaceholder("Message…")).toHaveCount(0);
    } finally {
      await client.deleteAllConversations().catch(() => {});
      await seededA?.cleanup();
      await mockLlm.restore();
    }
  });

  test("every persona disabled: 'Pick a persona' re-picks another and the conversation takes a turn", async ({
    page,
  }) => {
    const client = adminApiClient();
    const mockLlm = await pointModelAtMockLlm(client, ["supervisor"]);
    let seededA: SeededPersona | undefined;
    let seededB: SeededPersona | undefined;
    const reply1 = `E2E Chat repick reply1 ${Date.now()}`;
    const reply2 = `E2E Chat repick reply2 ${Date.now()}`;

    try {
      const mockModelId = await getMockModelId(client);
      await loginAsDevAdmin(page);
      await client.deleteAllConversations().catch(() => {});

      seededA = await seedPersonaForDevAdmin(client, mockModelId, { label: "RepickA" });
      seededB = await seedPersonaForDevAdmin(client, mockModelId, { label: "RepickB" });
      await expectConnectedExactly(client, [seededA, seededB]);

      await installChatSocketCapture(page);
      await page.goto("/");
      await waitForChatReady(page);
      await selectPersona(page, seededA.personaName);

      mockLlm.script([{ type: "text", content: reply1 }]);
      const textarea = page.getByPlaceholder("Message…");
      await textarea.fill("First message.");
      await textarea.press("Enter");
      await expect(page.getByText(reply1)).toBeVisible({ timeout: 15000 });

      // The admin disables A — the conversation's only persona drops out.
      await client.admin.patchPersona(seededA.personaId, { enabled: false });

      await page.reload();
      const droppedOut =
        "None of this conversation's personas is available — pick a persona to continue, or start a new conversation.";
      await expect(page.getByTestId("persona-block-notice")).toHaveText(droppedOut, {
        timeout: 15000,
      });
      await expect(page.getByPlaceholder(droppedOut)).toBeDisabled();

      // Re-pick: the picker lists the caller's connected, enabled personas.
      await page.getByTestId("persona-repick-open").click();
      const panel = page.getByTestId("persona-repick-panel");
      await expect(panel.getByRole("button", { name: seededA.personaName })).toHaveCount(0);
      await personaCard(page, seededB.personaName).click();
      await panel.getByRole("button", { name: "Continue" }).click();

      // The notice is gone, the composer is back, the old turn stays.
      await expect(page.getByTestId("persona-block-notice")).toHaveCount(0);
      await expect(panel).toHaveCount(0);
      await expect(expandedCard(page, seededB.personaName)).toBeVisible();
      await expect(page.getByText(reply1)).toBeVisible();
      const composer = page.getByPlaceholder("Message…");
      await expect(composer).toBeEnabled();

      // A real turn in the same conversation now routes over B.
      const requestsBefore = mockLlm.requests().length;
      mockLlm.script([{ type: "text", content: reply2 }]);
      await sendMessage(page, composer, "Second message.");
      await expect(page.getByText(reply2)).toBeVisible({ timeout: 15000 });
      // One live persona after the re-pick: no routing call.
      expect(mockLlm.requests().length).toBe(requestsBefore + 1);
      expect(toolEnum(mockLlm.requests()[requestsBefore], "route", "persona_id")).toBeUndefined();
      const routed = await getCapturedTraceEvents(page, "group_routed");
      expect(routed.at(-1)?.payload.persona_name).toBe(seededB.personaName);
      // Still one conversation — the re-pick did not start a new one.
      expect(await client.listConversations()).toHaveLength(1);
    } finally {
      await client.deleteAllConversations().catch(() => {});
      await seededA?.cleanup();
      await seededB?.cleanup();
      await mockLlm.restore();
    }
  });
});
