import { createHash, createHmac } from "node:crypto";
import { expect, test } from "@playwright/test";
import { adminApiClient } from "../../admin/e2e/fixtures/adminApi";
import { pointModelAtMockLlm } from "../../admin/e2e/fixtures/mockLlm";
import { loginAsDevAdmin, waitForChatReady } from "./fixtures/login";
import { getMockModelId } from "./fixtures/mockModel";
import { selectPersona } from "./fixtures/personaPicker";
import { type SeededPersona, seedPersonaForDevAdmin } from "./fixtures/seedPersonas";
import { sendMessage } from "./fixtures/sendMessage";
import { setToolsDontAsk } from "./fixtures/toolAsk";

/**
 * The reveal box, end to end in the employee web app on the shared
 * mock LLM.
 *
 * The scripted model asks `create_my_automation` for a WEBHOOK-triggered automation. The
 * secret never passes through the model: the answer shows a masked box with Reveal / Copy /
 * Dismiss; Reveal shows a value that really authenticates a call to the webhook (and a wrong
 * one is refused); a reload still shows the box; the second request the model made (its
 * context after the tool result) never held the value; Dismiss asks first, and after a reload
 * the box reads "Secret no longer available".
 *
 * Seeds and sweeps its own entities (`E2E Chat ` prefix).
 */
const BACKEND = process.env.E2E_BACKEND_URL ?? "http://localhost:8000";

test.describe("the secret reveal box", () => {
  test("a webhook automation's secret is revealed once, works, and goes when dismissed", async ({
    page,
  }) => {
    const client = adminApiClient();
    const mockLlm = await pointModelAtMockLlm(client, ["supervisor"]);
    let seeded: SeededPersona | undefined;
    let restoreAsk: (() => Promise<void>) | undefined;
    let createdId: string | undefined;
    let hookBlockId: string | undefined;
    const suffix = `${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
    const name = `E2E Chat secret Hooked ${suffix}`;
    const reply = `E2E Chat secret webhook ready ${suffix}`;

    try {
      const mockModelId = await getMockModelId(client);
      await loginAsDevAdmin(page);
      await client.deleteAllConversations().catch(() => {});
      seeded = await seedPersonaForDevAdmin(client, mockModelId, { label: "secret" });
      const builtin = await client.admin.getBuiltinTools();
      restoreAsk = await setToolsDontAsk(client, builtin.server_id, ["create_my_automation"]);
      await client.admin.setPersonaServer(seeded.personaId, builtin.server_id, {
        tool_names: ["create_my_automation"],
      });

      const scope = { persona_id: seeded.personaId };
      // No webhook trigger is seeded: an admin makes one (HMAC, so the secret signs the call).
      const hook = await client.admin.createAutomationBlock({
        kind: "trigger",
        subtype: "webhook",
        display_name: `E2E Chat secret Webhook Trigger ${suffix}`,
        config: { auth_type: "hmac", signature_header: "X-CollHive-Signature" },
      });
      hookBlockId = hook.id;
      const trigger = (await client.listAutomationBlocks("trigger", scope)).find(
        (b) => b.id === hook.id
      );
      const delivery = (await client.listAutomationBlocks("delivery", scope)).find(
        (b) => b.subtype === "chat"
      );
      const action = (await client.listAutomationBlocks("action", scope)).find(
        (b) => b.subtype === "ai_step"
      );
      if (!trigger || !delivery || !action) throw new Error("seeded automation blocks missing");

      await page.goto("/");
      await waitForChatReady(page);
      await selectPersona(page, seeded.personaName);

      mockLlm.script([
        {
          type: "tool_calls",
          calls: [
            {
              name: "create_my_automation",
              arguments: {
                name,
                action_block_id: action.id,
                trigger_block_id: trigger.id,
                delivery_block_id: delivery.id,
                action_params: { focus: "the incoming event" },
              },
            },
          ],
        },
        { type: "text", content: reply },
      ]);
      const textarea = page.getByPlaceholder("Message…");
      await sendMessage(
        page,
        textarea,
        "Create an automation that runs when my webhook is called."
      );
      await expect(page.getByText(reply)).toBeVisible({ timeout: 20000 });

      // The box: masked, under the answer, with the footnote.
      const box = page.getByTestId("secret-reveal-box");
      await expect(box).toBeVisible();
      await expect(box.getByText(`Webhook secret for ${name}`)).toBeVisible();
      await expect(box.getByTestId("secret-value-masked")).toBeVisible();
      await expect(box.getByTestId("secret-value")).toHaveCount(0);
      await expect(box.getByText("Shown once. Disappears in 24 h.")).toBeVisible();
      createdId = (await client.listAutomations()).find((a) => a.display_name === name)?.id;
      expect(createdId).toBeTruthy();

      // The secret never reached the model: it saw the tool result, which carries no value.
      const requests = [...mockLlm.requests()] as { messages?: unknown }[];
      expect(requests.length).toBeGreaterThanOrEqual(2);
      const seenByModel = JSON.stringify(requests.map((r) => r.messages));
      expect(seenByModel).toContain("reveal box");

      // Reveal shows a value that really authenticates the webhook.
      await box.getByRole("button", { name: /^Reveal / }).click();
      const valueEl = box.getByTestId("secret-value");
      await expect(valueEl).toBeVisible();
      const secret = (await valueEl.textContent())?.trim() ?? "";
      expect(secret.length).toBeGreaterThan(16);
      expect(seenByModel).not.toContain(secret);

      const detailLines = await box.locator("div").allTextContents();
      const urlLine = detailLines.find((t) => t.startsWith("URL: "));
      expect(urlLine).toBeTruthy();
      const path = new URL((urlLine as string).slice("URL: ".length)).pathname;
      const authLine = detailLines.find((t) => t.startsWith("Authentication: "));
      const hmacHeader = detailLines
        .find((t) => t.startsWith("Signature header: "))
        ?.slice("Signature header: ".length);
      const body = JSON.stringify({ hello: "world" });
      const call = (headers: Record<string, string>) =>
        fetch(`${BACKEND}${path}`, {
          method: "POST",
          headers: { "Content-Type": "application/json", ...headers },
          body,
        });
      const good =
        authLine === "Authentication: hmac" && hmacHeader
          ? {
              [hmacHeader]: createHmac("sha256", secret).update(body).digest("hex"),
            }
          : { "X-Webhook-Secret": secret };
      const bad =
        authLine === "Authentication: hmac" && hmacHeader
          ? { [hmacHeader]: createHmac("sha256", "wrong").update(body).digest("hex") }
          : { "X-Webhook-Secret": createHash("sha256").update(secret).digest("hex") };
      expect((await call(bad)).status).toBe(401);
      expect((await call(good)).status).toBe(202);

      // Nothing stored holds it: the conversation read (answer text, trace events) has the
      // box's ids and labels, never the value.
      for (const c of await client.listConversations()) {
        const detail = JSON.stringify(await client.getConversation(c.id));
        expect(detail).not.toContain(secret);
      }

      // Hide drops it again from the page.
      await box.getByRole("button", { name: /^Hide / }).click();
      await expect(box.getByTestId("secret-value")).toHaveCount(0);

      // A reload: the box is still there, masked, and Reveal still works.
      await page.reload();
      await waitForChatReady(page);
      await expect(page.getByText(reply)).toBeVisible({ timeout: 15000 });
      const again = page.getByTestId("secret-reveal-box");
      await expect(again).toBeVisible();
      await expect(again.getByTestId("secret-value-masked")).toBeVisible();
      await again.getByRole("button", { name: /^Reveal / }).click();
      await expect(again.getByTestId("secret-value")).toHaveText(secret);

      // Dismiss asks first; Keep leaves everything as it was.
      await again.getByRole("button", { name: /^Dismiss / }).click();
      await expect(
        page.getByText(
          "You won't be able to see this secret again. Rotate it on the Automations screen if you lose it."
        )
      ).toBeVisible();
      await page.getByRole("button", { name: "Keep" }).click();
      await expect(again.getByTestId("secret-value")).toBeVisible();
      await again.getByRole("button", { name: /^Dismiss / }).click();
      await page.getByRole("button", { name: "Dismiss secret" }).click();
      const gone = page.getByTestId("secret-reveal-unavailable");
      await expect(gone).toHaveText(
        "Secret no longer available — rotate it on the Automations screen."
      );
      await expect(page.getByTestId("secret-reveal-box")).toHaveCount(0);

      // After a reload it is gone for good.
      await page.reload();
      await waitForChatReady(page);
      await expect(page.getByText(reply)).toBeVisible({ timeout: 15000 });
      await expect(page.getByTestId("secret-reveal-unavailable")).toBeVisible();
      await expect(page.getByTestId("secret-reveal-box")).toHaveCount(0);
      await expect(page.getByTestId("secret-value")).toHaveCount(0);
    } finally {
      if (createdId) await client.deleteAutomation(createdId).catch(() => {});
      if (hookBlockId) await client.admin.deleteAutomationBlock(hookBlockId).catch(() => {});
      await client.deleteAllConversations().catch(() => {});
      await seeded?.cleanup();
      await restoreAsk?.();
      await mockLlm.restore();
    }
  });
});
