import { expect, test } from "@playwright/test";
import { adminApiClient } from "../../admin/e2e/fixtures/adminApi";
import { pointModelAtMockLlm } from "../../admin/e2e/fixtures/mockLlm";
import { loginAsDevAdmin, waitForChatReady } from "./fixtures/login";
import { getMockModelId } from "./fixtures/mockModel";
import { selectPersona } from "./fixtures/personaPicker";
import { seedPersonaForDevAdmin } from "./fixtures/seedPersonas";
import { sendMessage } from "./fixtures/sendMessage";
import { getCapturedChatFrames, installChatSocketCapture } from "./fixtures/wsCapture";

/**
 * A chained turn, end to end on the shared mock LLM: two selected personas answer one
 * message in turn, each in its own bubble under its own persona badge, and the turn shows
 * "Choosing the next persona…" while the router decides (checked on its progress frame).
 *
 * Model-call sequence:
 *   1. The routing call - two personas selected, the Supervisor routes to A.
 *   2. A's own run - plain text (A attaches nothing).
 *   3. The router's next-step call - the one persona left, B, is routed to.
 *   4. B's own run - plain text, plain text.

 * B is the last unused persona, so the chain ends without a further router call.
 */
test("two personas answer one message in turn, one bubble each", async ({ page }) => {
  const client = adminApiClient();
  const mockLlm = await pointModelAtMockLlm(client, ["supervisor"], { chaining: true });
  let personaA: Awaited<ReturnType<typeof seedPersonaForDevAdmin>> | undefined;
  let personaB: Awaited<ReturnType<typeof seedPersonaForDevAdmin>> | undefined;
  const prior = (await client.admin.getSystemConfig()).chat_max_personas_per_turn;
  const alphaAnswer = `E2E chain alpha ${Date.now()}`;
  const betaAnswer = `E2E chain beta ${Date.now()}`;

  try {
    const mockModelId = await getMockModelId(client);
    await loginAsDevAdmin(page);
    await client.deleteAllConversations().catch(() => {});
    await client.admin.patchSystemConfig({ chat_max_personas_per_turn: 3 });

    personaA = await seedPersonaForDevAdmin(client, mockModelId, { label: "chain-a" });
    personaB = await seedPersonaForDevAdmin(client, mockModelId, { label: "chain-b" });

    mockLlm.script([
      {
        type: "tool_calls",
        calls: [{ name: "route", arguments: { persona_id: personaA.personaId } }],
      },
      { type: "text", content: alphaAnswer },
      {
        type: "tool_calls",
        calls: [{ name: "route", arguments: { persona_id: personaB.personaId } }],
      },
      { type: "text", content: betaAnswer },
    ]);

    await installChatSocketCapture(page);
    await page.goto("/");
    await waitForChatReady(page);
    await selectPersona(page, personaA.personaName);
    await selectPersona(page, personaB.personaName);

    const textarea = page.getByPlaceholder("Message…");
    await sendMessage(page, textarea, "Plan the launch and cost it.");

    await expect(page.getByText(alphaAnswer)).toBeVisible({ timeout: 15000 });
    await expect(page.getByText(betaAnswer)).toBeVisible({ timeout: 15000 });
    // The router's decision is a model call of its own, over in a moment: the line the turn
    // shows for it ("Choosing the next persona…") is checked on the frame that carries it.
    const frames = (await getCapturedChatFrames(page)) as { type?: string; kind?: string }[];
    expect(frames.some((f) => f.type === "progress" && f.kind === "routing_next")).toBe(true);
    expect(frames.filter((f) => f.type === "chain_step")).toHaveLength(1);

    // Two bubbles, each under its own persona's badge, in the order they answered.
    const badges = page.getByTestId("persona-indicator");
    await expect(badges).toHaveCount(2);
    await expect(badges.nth(0).getByText(personaA.personaName, { exact: true })).toBeVisible();
    await expect(badges.nth(1).getByText(personaB.personaName, { exact: true })).toBeVisible();
    expect(mockLlm.requests().length).toBe(4);
  } finally {
    await client.deleteAllConversations().catch(() => {});
    await client.admin.patchSystemConfig({ chat_max_personas_per_turn: prior }).catch(() => {});
    await personaA?.cleanup();
    await personaB?.cleanup();
    await mockLlm.restore();
  }
});
