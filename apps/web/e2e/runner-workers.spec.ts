import path from "node:path";
import { expect, test } from "@playwright/test";
import { adminApiClient } from "../../admin/e2e/fixtures/adminApi";
import { pointModelAtMockLlm } from "../../admin/e2e/fixtures/mockLlm";
import { chatWorker } from "./fixtures/chatWorker";
import { loginAsDevAdmin, waitForChatReady } from "./fixtures/login";
import { getMockModelId } from "./fixtures/mockModel";
import { type SeededPersona, seedPersonaForDevAdmin } from "./fixtures/seedPersonas";
import { sendMessage } from "./fixtures/sendMessage";

/**
 * Runner workers - the web tier runs no chat turn. A backend in
 * the `web` role only stores a prompt and relays frames; a SEPARATE chat runner
 * worker process (`python -m backend.worker`, `WORKER_ROLES=chat`) on the same
 * database claims it, runs it and streams it back to the page over the bus.
 *
 *  1. With the worker up, a prompt runs on it and its answer streams to the page.
 *  2. With the worker stopped, the next prompt is NOT refused and NOT run by the
 *     web tier: it stays queued and the page says so ("Waiting for the server to
 *     start your turn").
 *  3. Starting the worker again runs that very prompt and the answer arrives.
 *
 * Needs a split environment - the backend under test must run no chat runner:
 *   E2E_BACKEND_PROCESS_ROLE=web make e2e-up
 * (the spec skips itself on the default environment, whose `all` backend runs an
 * in-process runner), and the worker is started and stopped by the spec itself.
 */

const WAITING_TEXT = "Waiting for the server to start your turn";

test.describe("runner workers", () => {
  test("a turn runs on the chat worker; with it stopped the prompt waits, with it back it runs", async ({
    page,
  }) => {
    test.setTimeout(120000); // a worker process is started, stopped and started again
    const client = adminApiClient();
    const alreadyRunning = (await client.admin.getChatRunners()).alive_runners;
    test.skip(
      alreadyRunning > 0,
      "needs a backend in the web role with no chat runner: E2E_BACKEND_PROCESS_ROLE=web make e2e-up"
    );

    const database = process.env.E2E_DATABASE ?? "collhive_e2e_chat";
    const worker = chatWorker({
      database,
      logFile: path.resolve(__dirname, "../../../.e2e/chat-worker.log"),
    });
    const mockLlm = await pointModelAtMockLlm(client, ["supervisor"]);
    let seeded: SeededPersona | undefined;
    const suffix = `${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
    const first = `E2E Chat runner one ${suffix}: answered on the worker.`;
    const second = `E2E Chat runner two ${suffix}: answered once a runner came back.`;

    const aliveRunners = async () => (await client.admin.getChatRunners()).alive_runners;

    try {
      const mockModelId = await getMockModelId(client);
      await loginAsDevAdmin(page);
      await client.deleteAllConversations().catch(() => {});
      seeded = await seedPersonaForDevAdmin(client, mockModelId, { label: "runner" });

      // --- 1. the worker is up: the prompt runs on it, the answer streams to the page ----
      await worker.start();
      await expect.poll(aliveRunners, { timeout: 60000, message: worker.log() }).toBe(1);
      const overview = await client.admin.getChatRunners();
      expect(overview.runners.filter((r) => r.alive)).toHaveLength(1);
      expect(overview.runners[0].cap).toBeGreaterThan(0);

      await page.goto("/");
      await waitForChatReady(page);
      mockLlm.script([{ type: "text", content: first, chunkSize: 8, chunkDelayMs: 60 }]);
      const composer = page.getByPlaceholder("Message…");
      await sendMessage(page, composer, "Answer on the worker.");
      await expect(page.getByText(first)).toBeVisible({ timeout: 30000 });
      await expect(page.getByTestId("waiting-to-start")).toHaveCount(0);
      await expect(page.getByRole("button", { name: "Send", exact: true })).toBeVisible();

      // --- 2. the worker stops: the next prompt waits, with the no-runner text ------------
      await worker.stop();
      await expect.poll(aliveRunners, { timeout: 30000 }).toBe(0);
      mockLlm.script([{ type: "text", content: second, chunkSize: 8, chunkDelayMs: 60 }]);
      await sendMessage(page, composer, "Answer once a runner is back.");
      const waiting = page.getByTestId("waiting-to-start");
      await expect(waiting).toHaveText(WAITING_TEXT, { timeout: 20000 });
      // Not refused (no error), still Stop (it leaves the queue), and nothing ran it.
      await expect(page.getByRole("button", { name: "Retry" })).toHaveCount(0);
      await expect(page.getByRole("button", { name: "Stop", exact: true })).toBeVisible();
      await page.waitForTimeout(3000);
      await expect(waiting).toHaveText(WAITING_TEXT);
      await expect(page.getByText(second)).toHaveCount(0);
      const stalled = await client.admin.getChatRunners();
      expect(stalled.alive_runners).toBe(0);
      expect(stalled.queued_turns).toBe(1);

      // A reload keeps the same word: it is the stored state, not a client guess.
      await page.reload();
      await waitForChatReady(page);
      await expect(page.getByTestId("waiting-to-start")).toHaveText(WAITING_TEXT, {
        timeout: 20000,
      });

      // --- 3. the worker returns: it claims the waiting prompt and the answer arrives -----
      await worker.start();
      await expect(page.getByText(second)).toBeVisible({ timeout: 60000 });
      await expect(page.getByTestId("waiting-to-start")).toHaveCount(0);
      await expect(page.getByRole("button", { name: "Send", exact: true })).toBeVisible();
      await expect.poll(async () => (await client.admin.getChatRunners()).queued_turns).toBe(0);
    } finally {
      await worker.stop().catch(() => {});
      await client.deleteAllConversations().catch(() => {});
      await seeded?.cleanup();
      await mockLlm.restore();
    }
  });
});
