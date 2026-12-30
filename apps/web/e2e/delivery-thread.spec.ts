import { randomUUID } from "node:crypto";
import type { CollHiveClient } from "@collhive/api-client";
import { expect, test } from "@playwright/test";
import { adminApiClient } from "../../admin/e2e/fixtures/adminApi";
import { psql } from "../../admin/e2e/fixtures/db";
import {
  MOCK_MODEL_DISPLAY_NAME,
  MOCK_PROVIDER_NAME,
  pointModelAtMockLlm,
} from "../../admin/e2e/fixtures/mockLlm";
import { loginAsDevAdmin, waitForChatReady } from "./fixtures/login";
import { expandWorkforcePersona } from "./fixtures/personaPicker";
import { seedDeliveryForDevAdmin } from "./fixtures/seedDelivery";
import { seedPersonaForDevAdmin } from "./fixtures/seedPersonas";
import { sendMessage } from "./fixtures/sendMessage";

/**
 * The delivery-thread chat UI end to end:
 * a seeded run's delivery thread shows the run divider + the delivered
 * message when opened from the persona card's thread row, and a conversational
 * follow-up typed into that thread gets a real reply back over the mock
 * LLM, pinned to the SAME persona that "delivered" it (the runner's own
 * `_pin_delivery_persona`, simulated here via
 * `seedDeliveryForDevAdmin`'s `pinPersona` option, since there is no API to
 * mint a real run/delivery — see that fixture's own docstring).
 *
 * Uses a decoy-conversation + real-network-
 * round-trip pattern for opening the row. The follow-up turn routes over
 * the pinned persona's skills (routing always runs) — a `route`
 * call, then the persona subagent's reply.
 */
async function getMockModelId(client: CollHiveClient): Promise<string> {
  const providers = await client.admin.listProviders();
  const provider = providers.find((p) => p.name === MOCK_PROVIDER_NAME);
  if (!provider) throw new Error(`mock provider ${MOCK_PROVIDER_NAME} not found`);
  const models = await client.admin.listModels(provider.id);
  const mockModel = models.find((m) => m.display_name === MOCK_MODEL_DISPLAY_NAME);
  if (!mockModel) throw new Error(`mock model ${MOCK_MODEL_DISPLAY_NAME} not found`);
  return mockModel.id;
}

test.describe("delivery thread", () => {
  test("seeded run → persona card thread row → thread shows divider + message → follow-up reply arrives", async ({
    page,
  }) => {
    const client = adminApiClient();
    const mockLlm = await pointModelAtMockLlm(client, ["supervisor"]);
    let seededPersona: Awaited<ReturnType<typeof seedPersonaForDevAdmin>> | undefined;
    let seededDelivery: Awaited<ReturnType<typeof seedDeliveryForDevAdmin>> | undefined;
    let decoyConversationId: string | undefined;
    const replyText = `E2E Chat delivery-thread reply ${Date.now()}`;

    try {
      const mockModelId = await getMockModelId(client);
      await loginAsDevAdmin(page);
      await client.deleteAllConversations().catch(() => {});
      const me = await client.getMe();

      seededPersona = await seedPersonaForDevAdmin(client, mockModelId, {
        label: "delivery-thread",
      });
      seededDelivery = await seedDeliveryForDevAdmin(client, seededPersona.personaId, {
        label: "delivery-thread",
        pinPersona: true,
      });

      // Decoy conversation — a newer
      // plain conversation so the sidebar's auto-select doesn't already
      // land on the delivery conversation (which would make the click
      // below a same-id no-op).
      decoyConversationId = randomUUID();
      psql(
        `INSERT INTO conversations (id, user_id, last_message_at) ` +
          `VALUES ('${decoyConversationId}', '${me.id}', now() + interval '1 minute');`
      );

      await page.reload();
      await waitForChatReady(page);

      await expandWorkforcePersona(page, seededPersona.personaName);
      // The delivery thread is reached from the persona card's Automations
      // list (the sidebar's Deliveries section was).
      const deliveryRow = page
        .getByTestId("workforce-automations-list")
        .getByTestId("automation-thread-row");
      await expect(deliveryRow).toBeVisible();

      const [response] = await Promise.all([
        page.waitForResponse(
          (resp) =>
            resp.url().includes(`/api/conversations/${seededDelivery?.conversationId}`) &&
            resp.request().method() === "GET"
        ),
        deliveryRow.click(),
      ]);
      expect(response.status()).toBe(200);

      // The delivery-thread strip: automation name, "delivery thread", and
      // the successful run's status word.
      const strip = page.getByTestId("delivery-thread-strip");
      await expect(strip).toBeVisible();
      await expect(strip).toContainText(seededDelivery.displayName);
      await expect(strip).toContainText("delivery thread");
      await expect(strip).toContainText("ok");

      // The in-thread run divider (the RunDivider, unmodified by
      // this change — see ARCHITECTURE.md's Automations section) marks the
      // boundary of the one run this thread carries.
      await expect(page.getByTestId("run-divider")).toBeVisible();

      // The delivered message itself (seedDeliveryForDevAdmin seeds one
      // genuinely decryptable assistant message).
      await expect(page.getByText(/E2E seeded delivery message/)).toBeVisible();

      // Desktop width, no choice yet: the strip starts expanded.
      await expect(page.getByTestId("delivery-thread-strip-toggle")).toHaveAttribute(
        "aria-expanded",
        "true"
      );

      // Phone width, no choice yet: it starts collapsed to one line (name + status dot),
      // expanding it survives a reload, and a stored choice wins back at desktop width.
      await page.setViewportSize({ width: 390, height: 844 });
      const toggle = page.getByTestId("delivery-thread-strip-toggle");
      await expect(toggle).toHaveAttribute("aria-expanded", "false");
      await expect(strip).toContainText(seededDelivery.displayName);
      await expect(strip).not.toContainText("delivery thread");
      await expect(strip.getByRole("img", { name: "Status: ok" })).toBeVisible();
      await toggle.click();
      await expect(toggle).toHaveAttribute("aria-expanded", "true");
      await expect(strip).toContainText("delivery thread");
      await page.reload();
      await waitForChatReady(page);
      await expect(page.getByTestId("delivery-thread-strip-toggle")).toHaveAttribute(
        "aria-expanded",
        "true"
      );
      await expect(page.getByTestId("delivery-thread-strip")).toContainText("delivery thread");
      // The narrowest phone, a long automation name: the expanded strip must keep its
      // toggle inside the chat column (the column clips overflow) and clickable.
      psql(
        `UPDATE automations SET display_name = 'A very long automation name that must not push the toggle out of the column ${Date.now()}' ` +
          `WHERE display_name = '${seededDelivery.displayName}';`
      );
      await page.setViewportSize({ width: 320, height: 640 });
      await page.reload();
      await waitForChatReady(page);
      const narrowStrip = page.getByTestId("delivery-thread-strip");
      const narrowToggle = page.getByTestId("delivery-thread-strip-toggle");
      await expect(narrowToggle).toHaveAttribute("aria-expanded", "true");
      await expect(narrowStrip).toContainText("very long automation name");
      const stripBox = await narrowStrip.boundingBox();
      const toggleBox = await narrowToggle.boundingBox();
      if (!stripBox || !toggleBox) throw new Error("strip or toggle has no box");
      expect(toggleBox.x).toBeGreaterThanOrEqual(stripBox.x);
      expect(toggleBox.x + toggleBox.width).toBeLessThanOrEqual(stripBox.x + stripBox.width + 0.5);
      expect(stripBox.x + stripBox.width).toBeLessThanOrEqual(320);
      await narrowToggle.click();
      await expect(narrowToggle).toHaveAttribute("aria-expanded", "false");
      await narrowToggle.click();
      await expect(narrowToggle).toHaveAttribute("aria-expanded", "true");
      await page.evaluate(() => {
        const key = "collhive.user-settings";
        const cur = JSON.parse(window.localStorage.getItem(key) ?? "{}");
        delete cur.deliveryStripCollapsed;
        window.localStorage.setItem(key, JSON.stringify(cur));
      });
      await page.setViewportSize({ width: 1280, height: 720 });

      // Conversational follow-up: routing always runs, over
      // the thread's pinned persona's skills — so the routing call (to the
      // seeded persona's own skill), then the persona subagent's reply.
      mockLlm.script([
        {
          type: "tool_calls",
          calls: [{ name: "route", arguments: { skill_name: seededPersona.skillName } }],
        },
        { type: "text", content: replyText },
      ]);
      const textarea = page.getByPlaceholder("Message…");
      await sendMessage(textarea, "Which of these has an open support ticket?");

      await expect(page.getByText(replyText)).toBeVisible({ timeout: 15000 });
      expect(mockLlm.requests().length).toBe(2);
    } finally {
      if (decoyConversationId) {
        psql(`DELETE FROM conversations WHERE id = '${decoyConversationId}';`);
      }
      await client.deleteAllConversations().catch(() => {});
      await seededDelivery?.cleanup();
      await seededPersona?.cleanup();
      await mockLlm.restore();
    }
  });
});
