import { expect, test } from "@playwright/test";
import { adminApiClient } from "../../admin/e2e/fixtures/adminApi";
import { pointModelAtMockLlm } from "../../admin/e2e/fixtures/mockLlm";
import { startBackendProxy } from "./fixtures/backendProxy";
import { loginAsDevAdmin, waitForChatReady } from "./fixtures/login";
import { getMockModelId } from "./fixtures/mockModel";
import { type SeededPersona, seedPersonaForDevAdmin } from "./fixtures/seedPersonas";
import { sendMessage } from "./fixtures/sendMessage";

/**
 * The bus: two copies of the backend, one database. A chat turn
 * runs on the first; a tab that is on the SECOND sees it working, and Stop
 * pressed there stops it - the control message and the frames travel over the
 * Postgres bus, never through the web tier. `make e2e-up` starts the second
 * backend (`E2E_BACKEND2_URL`, port 8001 by default, the same code and database).
 *
 * Page A is the ordinary web app (its API and socket go to backend 1). Page B
 * opens the same web app through `startBackendProxy`, which sends B's `/api/*`
 * and `/ws/*` - the chat socket included - to backend 2. Page A starts a long
 * answer; page B opens the conversation and shows the turn working (Stop instead
 * of Send); B presses Stop; both pages end on the stopped answer, with Continue
 * and Retry.
 */

const STOPPED_NOTE = "You stopped this answer";

test.describe("the bus across two backends", () => {
  test("a tab on the second backend follows a turn that runs on the first, and stops it", async ({
    page,
    browser,
  }) => {
    const backend2 = process.env.E2E_BACKEND2_URL ?? "http://localhost:8001";
    const webOrigin = process.env.E2E_BASE_URL ?? "http://localhost:3001";
    const reachable = await fetch(`${backend2}/api/health`, { signal: AbortSignal.timeout(3000) })
      .then((res) => res.ok)
      .catch(() => false);
    if (!reachable) {
      throw new Error(
        `the second backend is not reachable at ${backend2} (E2E_BACKEND2_URL). Run \`make e2e-up\` - it starts one next to the first.`
      );
    }

    const client = adminApiClient();
    const mockLlm = await pointModelAtMockLlm(client, ["supervisor"]);
    const proxy = await startBackendProxy({ webOrigin, backendOrigin: backend2 });
    const contextB = await browser.newContext({ baseURL: proxy.url });
    let seeded: SeededPersona | undefined;
    const suffix = `${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
    const lead = `E2E Chat bus ${suffix}: `;
    const answer = `${lead}${"this answer is long enough to be stopped from the other backend. ".repeat(10)}`;

    try {
      const mockModelId = await getMockModelId(client);
      await loginAsDevAdmin(page);
      await client.deleteAllConversations().catch(() => {});
      seeded = await seedPersonaForDevAdmin(client, mockModelId, { label: "bus" });

      // Page B signs in through backend 2: its API calls and its socket go there.
      const pageB = await contextB.newPage();
      await loginAsDevAdmin(pageB);
      expect(proxy.seen.api).toBeGreaterThan(0);
      expect(proxy.seen.websockets).toBeGreaterThanOrEqual(1);

      // --- page A starts a long turn on backend 1 --------------------------------------
      await page.goto("/");
      await waitForChatReady(page);
      mockLlm.script([{ type: "text", content: answer, chunkSize: 10, chunkDelayMs: 200 }]);
      const composer = page.getByPlaceholder("Message…");
      await sendMessage(page, composer, "Write the long answer.");
      await expect(page.getByText(lead, { exact: false })).toBeVisible({ timeout: 20000 });
      await expect(page.getByRole("button", { name: "Stop", exact: true })).toBeVisible();

      // --- page B (backend 2) opens the conversation: the turn is working there ---------
      await pageB.goto("/");
      await waitForChatReady(pageB);
      await expect(pageB.getByText("Write the long answer.")).toBeVisible({ timeout: 20000 });
      const stopB = pageB.getByRole("button", { name: "Stop", exact: true });
      await expect(stopB).toBeVisible({ timeout: 20000 });
      await expect(pageB.getByRole("button", { name: "Send", exact: true })).toHaveCount(0);

      // --- ... and Stop pressed there stops the turn that runs on backend 1 --------------
      await stopB.click();
      for (const p of [pageB, page]) {
        await expect(p.getByText(STOPPED_NOTE)).toBeVisible({ timeout: 20000 });
        await expect(p.getByRole("button", { name: "Continue" })).toBeVisible();
        await expect(p.getByRole("button", { name: "Retry" })).toBeVisible();
        await expect(p.getByRole("button", { name: "Send", exact: true })).toBeVisible();
        await expect(p.getByRole("button", { name: "Stop", exact: true })).toHaveCount(0);
        await expect(p.getByTestId("assistant-bubble")).toHaveCount(1);
      }
      // The answer kept is the text written before the Stop - on both.
      const keptA = (await page.getByTestId("assistant-bubble").textContent()) ?? "";
      const keptB = (await pageB.getByTestId("assistant-bubble").textContent()) ?? "";
      expect(keptA).toContain(lead);
      expect(keptB).toContain(lead);
      expect(keptA.length).toBeLessThan(answer.length);
    } finally {
      await contextB.close().catch(() => {});
      await proxy.close().catch(() => {});
      await client.deleteAllConversations().catch(() => {});
      await seeded?.cleanup();
      await mockLlm.restore();
    }
  });
});
