import { randomUUID } from "node:crypto";
import { expect, test } from "@playwright/test";
import { adminApiClient } from "../../admin/e2e/fixtures/adminApi";
import { psql } from "../../admin/e2e/fixtures/db";
import { setUpMockLlmProvider } from "../../admin/e2e/fixtures/mockLlm";
import { loginAsDevAdmin, waitForChatReady } from "./fixtures/login";
import { expandWorkforcePersona } from "./fixtures/personaPicker";
import { seedDeliveryForDevAdmin } from "./fixtures/seedDelivery";
import { seedPersonaForDevAdmin } from "./fixtures/seedPersonas";

/**
 * The persona track record's "History"
 * section on the expanded Workforce persona card, browser-level end to
 * end: a seeded conversation pinned to the persona (`conversation_personas`)
 * appears under "Recent conversations", and a seeded automation run
 * (attached to the persona via `persona_automations`, deliberately
 * NOT itself pinned) appears under "Recent runs" — both independently
 * clickable, each landing on its own real thread.
 *
 * No real chat turn is driven — `setUpMockLlmProvider` is used only for its
 * side effect of yielding a real `llm_models.id` to satisfy
 * `seedPersonaForDevAdmin`'s model list (`models`) (same posture as
 * the other persona-card specs); the run/delivery chain comes from
 * `seedDeliveryForDevAdmin` (see that fixture's own docstring for why
 * there is no API for it), and the pinned conversation is a direct SQL
 * insert (a direct insert, like the decoy conversations of the sibling specs) — there is no endpoint that writes a `conversation_personas`
 * row outside a real first chat turn.
 *
 * The delivery is seeded WITHOUT `pinPersona` (default `false`) so its own
 * conversation does NOT also show up under "Recent conversations" — this
 * keeps the two lists' sources (and this spec's assertions about them)
 * unambiguous: exactly one seeded conversation is pinned, exactly one
 * seeded run exists, and they resolve to two DIFFERENT conversations.
 */
test.describe("persona track record / History section", () => {
  test("a pinned conversation and an attached automation's run both appear in History and open on click", async ({
    page,
  }) => {
    const client = adminApiClient();
    const mockLlm = await setUpMockLlmProvider(client);
    let seededPersona: Awaited<ReturnType<typeof seedPersonaForDevAdmin>> | undefined;
    let seededDelivery: Awaited<ReturnType<typeof seedDeliveryForDevAdmin>> | undefined;
    let conversationOnlyId: string | undefined;
    let conversationPersonaId: string | undefined;

    try {
      await loginAsDevAdmin(page);
      const me = await client.getMe();

      seededPersona = await seedPersonaForDevAdmin(client, mockLlm.modelId, {
        label: "persona-history",
      });

      // A plain conversation, pinned to the persona — backs "Recent
      // conversations". No title set, so it renders as "Conversation from …".
      conversationOnlyId = randomUUID();
      conversationPersonaId = randomUUID();
      psql(`INSERT INTO conversations (id, user_id) VALUES ('${conversationOnlyId}', '${me.id}');`);
      psql(
        `INSERT INTO conversation_personas (id, conversation_id, persona_id, position) ` +
          `VALUES ('${conversationPersonaId}', '${conversationOnlyId}', ` +
          `'${seededPersona.personaId}', 0);`
      );

      // A run of an automation attached to the persona via
      // `persona_automations` — backs the automation's thread row. Its own delivery
      // conversation is distinct from conversationOnly above.
      seededDelivery = await seedDeliveryForDevAdmin(client, seededPersona.personaId, {
        label: "persona-history",
      });

      // The Workforce sidebar's Personas data was fetched before
      // any of this existed — reload so GET /api/personas (and this
      // persona's own GET /api/personas/{id}/history, fetched lazily on
      // expand below) picks it up.
      await page.reload();
      await waitForChatReady(page);
      await expandWorkforcePersona(page, seededPersona.personaName);

      // "Recent conversations" and "Automations" are both open by
      // default; the automation's runs are its thread rows (no Recent runs toggle).
      await expect(page.getByTestId("workforce-recent-toggle")).toHaveAttribute(
        "aria-expanded",
        "true"
      );
      await expect(page.getByTestId("workforce-automations-toggle")).toHaveAttribute(
        "aria-expanded",
        "true"
      );

      // An untitled conversation renders as "Conversation from <when>" in the
      // persona's conversation group (the shared sidebar row).
      const conversationRow = page.getByTestId("workforce-recent").getByText(/^Conversation from /);
      await expect(conversationRow).toBeVisible();

      const runRow = page.getByRole("button", {
        name: new RegExp(`^Open the thread of ${seededDelivery.displayName}`),
      });
      await expect(runRow).toBeVisible();

      // --- Click target 1: the conversation row opens that conversation
      // (a real GET /api/conversations/{id} round trip). ---
      const [conversationResponse] = await Promise.all([
        page.waitForResponse(
          (resp) =>
            resp.url().includes(`/api/conversations/${conversationOnlyId}`) &&
            resp.request().method() === "GET"
        ),
        conversationRow.click(),
      ]);
      expect(conversationResponse.status()).toBe(200);

      // conversationOnly is itself pinned to this persona, so the card
      // stays expanded (defaultExpandedPersonaId re-syncs to the SAME
      // persona) — the run row is still right there to click next.
      await expect(runRow).toBeVisible();

      // --- Click target 2: the run row opens ITS OWN delivery thread —
      // a different conversation, carrying the seeded delivery message
      // (proof this landed on the run's thread, not conversationOnly's). ---
      await runRow.click();
      await expect(page.getByText("E2E seeded delivery message")).toBeVisible();
    } finally {
      if (conversationPersonaId) {
        psql(`DELETE FROM conversation_personas WHERE id = '${conversationPersonaId}';`);
      }
      if (conversationOnlyId) {
        psql(`DELETE FROM conversations WHERE id = '${conversationOnlyId}';`);
      }
      await seededDelivery?.cleanup();
      await seededPersona?.cleanup();
      await mockLlm.cleanup();
    }
  });
});
