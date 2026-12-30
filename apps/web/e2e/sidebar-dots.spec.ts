import { expect, type Page, test } from "@playwright/test";
import { adminApiClient } from "../../admin/e2e/fixtures/adminApi";
import { pointModelAtMockLlm } from "../../admin/e2e/fixtures/mockLlm";
import { loginAsDevAdmin, waitForChatReady } from "./fixtures/login";
import { getMockModelId } from "./fixtures/mockModel";
import { expandWorkforcePersona, selectPersona } from "./fixtures/personaPicker";
import { seedConversation } from "./fixtures/seedConversation";
import {
  devAdminUserId,
  type SeededPersona,
  seedPersonaForDevAdmin,
} from "./fixtures/seedPersonas";
import { sendMessage } from "./fixtures/sendMessage";

/**
 * The sidebar dots are per user, not per device, end to end
 * on the shared mock LLM. Two pages of the same user (two devices):
 *
 * 1. page A starts a turn; page B, showing another conversation, sees the busy
 *    dot ("Working") appear live, with no action of its own;
 * 2. the turn ends: both pages show the green dot ("Results ready") - A is
 *    looking at another conversation too, so nothing was seen;
 * 3. the listing (what a reload reads) says the same;
 * 4. B opens the conversation: its dot clears, and so does A's, live.
 *
 * Seeds and sweeps its own entities.
 */

const WORKING = { name: "Working", exact: true } as const;
const READY = { name: "Results ready", exact: true } as const;

// The sidebar's dots only: the latest turn's bubble carries a dot of its own
//outside any row button.
const sidebarDot = (p: Page, state: typeof WORKING | typeof READY) =>
  p.locator("button").getByRole("img", state);

function rowOf(page: Page, title: string) {
  return page.getByRole("button", { name: new RegExp(title) }).first();
}

test.describe("sidebar dots", () => {
  test("a turn started on one device shows busy, then green, on the other; opening it clears both", async ({
    page,
    context,
  }) => {
    const client = adminApiClient();
    const mockLlm = await pointModelAtMockLlm(client, ["supervisor"]);
    let seeded: SeededPersona | undefined;
    const suffix = `${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
    // ~6 s of streaming: long enough to look at the busy dot on the other page.
    const answer = `E2E Chat sidebar dots ${suffix}: ${"the answer keeps being written. ".repeat(6)}The end.`;

    try {
      const mockModelId = await getMockModelId(client);
      await loginAsDevAdmin(page);
      await client.deleteAllConversations().catch(() => {});
      seeded = await seedPersonaForDevAdmin(client, mockModelId, { label: "dots" });
      const userId = await devAdminUserId(client);
      // An older conversation both pages open by themselves, so the new one is
      // a conversation neither is looking at.
      seedConversation(userId, { title: "Older chat", personaIds: [seeded.personaId] });

      const a = page;
      await a.goto("/");
      await waitForChatReady(a);
      const b = await context.newPage();
      await b.goto("/");
      await waitForChatReady(b);
      for (const p of [a, b]) {
        await expandWorkforcePersona(p, seeded.personaName);
        await expect(rowOf(p, "Older chat")).toBeVisible({ timeout: 15000 });
      }

      // --- 1. A starts a turn in a new conversation and moves on to the old one ----------
      await a.getByRole("button", { name: "+ New", exact: true }).click();
      await selectPersona(a, seeded.personaName);
      mockLlm.script([{ type: "text", content: answer, chunkSize: 10, chunkDelayMs: 150 }]);
      const composer = a.getByPlaceholder("Message…");
      await sendMessage(page, composer, "Write the long answer.");
      await expect(a.getByText(/E2E Chat sidebar dots/)).toBeVisible({ timeout: 20000 });
      await rowOf(a, "Older chat").click();

      // B was not asked anything: the busy dot is just there, on A as well.
      await expect(sidebarDot(b, WORKING)).toBeVisible({ timeout: 15000 });
      await expect(sidebarDot(a, WORKING)).toBeVisible({ timeout: 15000 });

      // --- 2. the turn ends: green on both ---------------------------------------------------
      await expect(sidebarDot(b, READY)).toBeVisible({ timeout: 60000 });
      await expect(sidebarDot(a, READY)).toBeVisible({ timeout: 15000 });
      await expect(sidebarDot(b, WORKING)).toHaveCount(0);
      await expect(sidebarDot(a, WORKING)).toHaveCount(0);

      // --- 3. the dot is derived from the database, not only from the live frames ----------
      // (A reload would open the newest conversation by itself, which sees it.)
      const activityOfNewest = async () =>
        (await client.listConversations({ limit: 50 })).find((c) => c.title !== "Older chat")
          ?.activity ?? null;
      await expect.poll(activityOfNewest).toBe("ready");

      // --- 4. B opens it: the dot clears there and, live, on A ------------------------------
      await sidebarDot(b, READY).locator("xpath=ancestor::button[1]").click();
      await expect(b.getByText(/The end\./)).toBeVisible({ timeout: 15000 });
      await expect(sidebarDot(b, READY)).toHaveCount(0);
      await expect(sidebarDot(a, READY)).toHaveCount(0, { timeout: 15000 });

      // Seen is stored, not just shown: the listing says so too.
      await expect.poll(activityOfNewest).toBeNull();
    } finally {
      await client.deleteAllConversations().catch(() => {});
      await seeded?.cleanup();
      await mockLlm.restore();
    }
  });
});
