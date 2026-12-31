import { createHash } from "node:crypto";
import { expect, type Page, test } from "@playwright/test";
import { adminApiClient } from "../../admin/e2e/fixtures/adminApi";
import { psql } from "../../admin/e2e/fixtures/db";
import { pointModelAtMockLlm } from "../../admin/e2e/fixtures/mockLlm";
import { loginAsDevAdmin, waitForChatReady } from "./fixtures/login";
import { getMockModelId } from "./fixtures/mockModel";
import { selectPersona } from "./fixtures/personaPicker";
import { type PushService, startPushService } from "./fixtures/pushService";
import { seedConversation } from "./fixtures/seedConversation";
import {
  devAdminUserId,
  type SeededPersona,
  seedPersonaForDevAdmin,
} from "./fixtures/seedPersonas";
import { sendMessage } from "./fixtures/sendMessage";

/**
 * Phone and desktop notifications, end to end on the shared mock LLM, with a local stand-in for
 * the browser's push service that decrypts what the backend posts to it.
 *
 * Needs the backend started with `PUSH_ALLOW_LOCAL_ENDPOINTS=true` (it posts to an
 * `http://127.0.0.1` address only then, and only in a development environment).
 *
 * Headless Chromium has no push service of its own, so the page's PushManager and permission are
 * replaced by an init script that hands the real chat code a subscription for the local service;
 * everything else is real: the Notifications panel, the permission and subscribe flow, the
 * registration, the presence reports over the socket, the turn and automation hooks, the
 * encryption and the VAPID header.
 *
 * 1. The employee turns it on in Settings > Notifications; the device is registered.
 * 2. A turn that ends in a conversation open in another window of the employee (one with no push
 *    subscription at all) sends NOTHING to any device; the same, in one no window shows, sends
 *    "your answer is ready" with the conversation's title and no answer text.
 * 3. A turn that pauses for a tool approval sends "is waiting for your approval".
 * 4. An automation run delivered into a conversation sends "delivered".
 * 5. A box that is turned off sends nothing of its kind.
 * 6. A push service that answers 410 makes the backend forget the device.
 */
const BODY_LIMIT_NOTE = "the notification carries names and titles, never the message";

async function installFakePush(page: Page, service: PushService) {
  await page.addInitScript(
    ({ endpoint, p256dh, auth }) => {
      let permission: NotificationPermission = "default";
      Object.defineProperty(Notification, "permission", {
        get: () => permission,
        configurable: true,
      });
      Notification.requestPermission = async () => {
        permission = "granted";
        return permission;
      };
      const decode = (text: string) => {
        const padded =
          text.replace(/-/g, "+").replace(/_/g, "/") + "=".repeat((4 - (text.length % 4)) % 4);
        return Uint8Array.from(atob(padded), (c) => c.charCodeAt(0)).buffer;
      };
      // The spec decides when the page counts as hidden (a phone in a pocket).
      let hidden = false;
      Object.defineProperty(document, "visibilityState", {
        get: () => (hidden ? "hidden" : "visible"),
        configurable: true,
      });
      (window as unknown as { __setHidden: (v: boolean) => void }).__setHidden = (v) => {
        hidden = v;
        document.dispatchEvent(new Event("visibilitychange"));
      };
      let current: unknown = null;
      PushManager.prototype.getSubscription = async () => current as PushSubscription | null;
      PushManager.prototype.subscribe = async (options?: PushSubscriptionOptionsInit) => {
        current = {
          endpoint,
          options: { applicationServerKey: (options?.applicationServerKey as Uint8Array).buffer },
          getKey: (name: string) => decode(name === "p256dh" ? p256dh : auth),
          unsubscribe: async () => {
            current = null;
            return true;
          },
        };
        return current as PushSubscription;
      };
    },
    { endpoint: service.endpoint, p256dh: service.p256dh, auth: service.auth }
  );
}

const deviceHash = (service: PushService) =>
  createHash("sha256").update(service.endpoint).digest("hex");

async function setPageHidden(page: Page, hidden: boolean) {
  await page.evaluate(
    (v) => (window as unknown as { __setHidden: (x: boolean) => void }).__setHidden(v),
    hidden
  );
}

function rowOf(page: Page, title: string) {
  return page.getByRole("button", { name: new RegExp(title) }).first();
}

test.describe("phone and desktop notifications", () => {
  test("turn on, answer, waiting, automation; a visible conversation and an off box send nothing", async ({
    page,
  }) => {
    test.setTimeout(240_000);
    const client = adminApiClient();
    const mockLlm = await pointModelAtMockLlm(client, ["supervisor"]);
    const service = await startPushService();
    let seeded: SeededPersona | undefined;
    let automationId: string | undefined;
    const suffix = `${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
    const answer = `E2E Chat push answer ${suffix}: SECRET-ANSWER-TEXT.`;

    try {
      const mockModelId = await getMockModelId(client);
      await installFakePush(page, service);
      await loginAsDevAdmin(page);
      await client.deleteAllConversations().catch(() => {});
      seeded = await seedPersonaForDevAdmin(client, mockModelId, { label: "push" });
      const builtin = await client.admin.getBuiltinTools();
      await client.admin.setPersonaServer(seeded.personaId, builtin.server_id, {
        tool_names: ["create_my_skill"],
      });
      const userId = await devAdminUserId(client);
      seedConversation(userId, { title: "Older chat", personaIds: [seeded.personaId] });
      await page.goto("/");
      await waitForChatReady(page);

      // --- 1. turn it on in Settings > Notifications ----------------------------------------
      await page.getByRole("button", { name: /dev/i }).first().click();
      await page.getByRole("menuitem", { name: "Notifications" }).click();
      const toggle = page.getByRole("switch", { name: "Notify me on this device" });
      await expect(toggle).toHaveAttribute("aria-checked", "false");
      await toggle.click();
      await expect(toggle).toHaveAttribute("aria-checked", "true", { timeout: 15000 });
      await expect(page.getByRole("checkbox", { name: /Answers ready/ })).toBeChecked();
      await expect(page.getByRole("checkbox", { name: /Waiting for me/ })).toBeChecked();
      await expect(page.getByRole("checkbox", { name: /Automations/ })).toBeChecked();
      const stored = await client.getPushSettings(deviceHash(service));
      expect(stored).toMatchObject({
        notify_answers: true,
        notify_waiting: true,
        notify_automations: true,
      });
      await page.keyboard.press("Escape");

      // --- 2a. a conversation open in ANOTHER window silences every device ------------------
      // The subscribed page starts a turn and moves to another conversation; a second page of
      // the same employee with NO push subscription is opened on the running conversation (the
      // link a notification carries), so nothing depends on what the picker or the last-opened
      // conversation shows. The turn ends while only that second page looks at it: nothing is sent.
      await page.getByRole("button", { name: "+ New", exact: true }).click();
      await selectPersona(page, seeded.personaName);
      mockLlm.script([{ type: "text", content: answer, startDelayMs: 15000 }]);
      await sendMessage(page.getByPlaceholder("Message…"), "Look at this one.");
      await expect
        .poll(async () => (await client.listConversations({ limit: 20 })).length, {
          timeout: 15000,
        })
        .toBeGreaterThan(1);
      const watched = (await client.listConversations({ limit: 20 })).find(
        (c) => c.title !== "Older chat"
      );
      await rowOf(page, "Older chat").click();
      const watcher = await page.context().newPage();
      try {
        await watcher.goto(`/?conversation=${watched?.id as string}`);
        await waitForChatReady(watcher);
        await expect(watcher.getByText("Look at this one.")).toBeVisible({ timeout: 15000 });
        await expect(watcher.getByText(/SECRET-ANSWER-TEXT/)).toBeVisible({ timeout: 45000 });
        // Give a (wrongly) sent push time to arrive.
        await page.waitForTimeout(3000);
        expect(service.received).toHaveLength(0);
      } finally {
        await watcher.close();
      }

      // --- 2b. the same, in a conversation the device is not looking at ---------------------
      await page.getByRole("button", { name: "+ New", exact: true }).click();
      await selectPersona(page, seeded.personaName);
      // The model thinks for a while, so the device is on another conversation when it ends.
      mockLlm.script([{ type: "text", content: answer, startDelayMs: 6000 }]);
      await sendMessage(page.getByPlaceholder("Message…"), "Write the answer away from me.");
      await rowOf(page, "Older chat").click();
      // The conversation's title (generated or the employee's own) is what the body carries.
      const chatTitle = `Q3 forecast ${suffix}`;
      await expect
        .poll(async () => (await client.listConversations({ limit: 20 })).length, {
          timeout: 15000,
        })
        .toBeGreaterThan(1);
      const away = (await client.listConversations({ limit: 20 })).find(
        (c) => c.title !== "Older chat"
      );
      await client.patchConversation(away?.id as string, { title: chatTitle });
      await expect.poll(() => service.received.length, { timeout: 60000 }).toBe(1);
      const ready = service.received[0];
      expect(ready.payload.title).toContain("your answer is ready");
      expect(ready.payload.title).toContain(seeded.personaName);
      expect(ready.payload.body).toBe(chatTitle);
      expect(ready.payload.data.url).toMatch(/^\/\?conversation=[0-9a-f-]{36}$/);
      expect(ready.payload.tag).toBe(ready.payload.data.url.split("=")[1]);
      expect(JSON.stringify(ready.payload), BODY_LIMIT_NOTE).not.toContain("SECRET-ANSWER-TEXT");
      expect(ready.headers["content-encoding"]).toBe("aes128gcm");
      expect(ready.headers.ttl).toBe("300");
      expect(String(ready.headers.authorization)).toMatch(/^vapid t=[\w-]+\.[\w-]+\.[\w-]+, k=/);
      // The ciphertext is not the payload.
      expect(ready.body.toString("utf-8")).not.toContain(ready.payload.title);

      // --- 3. a turn that pauses for a tool approval -----------------------------------------
      await page.getByRole("button", { name: "+ New", exact: true }).click();
      await selectPersona(page, seeded.personaName);
      mockLlm.script([
        {
          type: "tool_calls",
          calls: [
            {
              name: "create_my_skill",
              arguments: { name: `E2E Chat push skill ${suffix}`, description: "E2E: push." },
            },
          ],
        },
      ]);
      // The page is in the background (a phone in a pocket), on the very conversation that waits.
      await setPageHidden(page, true);
      await sendMessage(page.getByPlaceholder("Message…"), "Teach yourself a skill.");
      await expect(page.getByRole("group", { name: "Approve this action?" })).toBeVisible({
        timeout: 20000,
      });
      await setPageHidden(page, false);
      await expect.poll(() => service.received.length, { timeout: 60000 }).toBe(2);
      expect(service.received[1].payload.title).toContain("is waiting for your approval");
      expect(JSON.stringify(service.received[1].payload)).not.toContain("create_my_skill");

      // --- 4. an automation delivered into a conversation -----------------------------------
      const automationName = `E2E Chat push automation ${suffix}`;
      const [trigger, action, delivery] = await Promise.all([
        client.listAutomationBlocks("trigger"),
        client.listAutomationBlocks("action"),
        client.listAutomationBlocks("delivery"),
      ]);
      const created = await client.createAutomation({
        display_name: automationName,
        persona_id: seeded.personaId,
        trigger_block_id: (trigger.find((b) => b.subtype === "scheduled") ?? trigger[0]).id,
        action_block_id: (action.find((b) => b.display_name === "Daily Digest") ?? action[0]).id,
        action_params: { focus: "E2E push" },
        schedule: { cron: "0 9 * * *" },
        delivery_block_id: (delivery.find((b) => b.subtype === "chat") ?? delivery[0]).id,
      });
      automationId = created.id;
      mockLlm.script([{ type: "text", content: `E2E push automation output ${suffix}` }]);
      await client.runAutomation(automationId);
      await expect.poll(() => service.received.length, { timeout: 60000 }).toBe(3);
      expect(service.received[2].payload.title).toBe(`${automationName} delivered`);

      // --- 5. a box that is off sends nothing of its kind ------------------------------------
      await page.getByRole("button", { name: /dev/i }).first().click();
      await page.getByRole("menuitem", { name: "Notifications" }).click();
      await page.getByRole("checkbox", { name: /Automations/ }).click();
      await expect(page.getByRole("checkbox", { name: /Automations/ })).not.toBeChecked();
      expect((await client.getPushSettings(deviceHash(service))).notify_automations).toBe(false);
      await page.keyboard.press("Escape");
      mockLlm.script([{ type: "text", content: `E2E push automation output two ${suffix}` }]);
      await client.runAutomation(automationId);
      await page.waitForTimeout(5000);
      expect(service.received).toHaveLength(3);

      // --- 6. a push service that says the subscription is gone: the device is forgotten -----
      service.respondWith(410);
      await page.getByRole("button", { name: "+ New", exact: true }).click();
      await selectPersona(page, seeded.personaName);
      mockLlm.script([{ type: "text", content: answer, startDelayMs: 6000 }]);
      await sendMessage(page.getByPlaceholder("Message…"), "One more, away from me.");
      await rowOf(page, "Older chat").click();
      await expect
        .poll(
          () =>
            psql(
              `SELECT count(*) FROM push_subscriptions WHERE endpoint_hash = '${deviceHash(service)}';`
            ).trim(),
          {
            timeout: 60000,
          }
        )
        .toBe("0");
    } finally {
      if (automationId) {
        psql(
          `DELETE FROM automation_run_deliveries WHERE step_id IN ` +
            `(SELECT id FROM automation_steps WHERE automation_id = '${automationId}');`
        );
        psql(
          `DELETE FROM automation_runs WHERE instance_id IN ` +
            `(SELECT id FROM automation_instances WHERE blueprint_id = '${automationId}');`
        );
        psql(`DELETE FROM automation_instances WHERE blueprint_id = '${automationId}';`);
        psql(`DELETE FROM automations WHERE id = '${automationId}';`);
      }
      psql(`DELETE FROM push_subscriptions WHERE endpoint_hash = '${deviceHash(service)}';`);
      await client.deleteAllConversations().catch(() => {});
      await seeded?.cleanup();
      await mockLlm.restore();
      await service.close();
    }
  });
});
