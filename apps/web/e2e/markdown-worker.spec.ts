import { expect, test } from "@playwright/test";
import {
  isPathologicalMarkdown,
  MAX_MARKDOWN_CHARS,
} from "../../../packages/chat-core/src/markdown";
import { adminApiClient } from "../../admin/e2e/fixtures/adminApi";
import { pointModelAtMockLlm } from "../../admin/e2e/fixtures/mockLlm";
import { loginAsDevAdmin, waitForChatReady } from "./fixtures/login";
import { getMockModelId } from "./fixtures/mockModel";
import { type SeededPersona, seedPersonaForDevAdmin } from "./fixtures/seedPersonas";
import { sendMessage } from "./fixtures/sendMessage";

/**
 * Answers are parsed in a Web Worker. A normal answer beyond the
 * UI-thread limits (2048 characters or 150 lines) is formatted by the REAL worker; a parse
 * the worker never answers stays plain once the client's 2 s timeout kills the worker, and
 * the page stays responsive the whole time (no long task, typing and clicking work).
 *
 * The slow parse is slow BY CONSTRUCTION, not by the size of the text: how long micromark
 * takes on a given input depends on the machine (a fast CI runner parsed the 190 KB text of
 * nested list items inside the timeout, and the test failed). So the page's `Worker` is
 * wrapped here so that a request for the text marked `SLOW` is never delivered to the real
 * worker: it never answers, whatever the hardware, and the client's own timeout path runs.
 */
test.describe("Markdown parse in a Web Worker", () => {
  test("a big normal answer is formatted by the worker; a pathologically slow one stays plain, the page responsive", async ({
    page,
  }) => {
    test.setTimeout(120_000);
    const client = adminApiClient();
    const mockLlm = await pointModelAtMockLlm(client, ["supervisor"]);
    let seeded: SeededPersona | undefined;
    const suffix = `${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
    const normal = [
      `## Worker report ${suffix}`,
      "",
      "| Region | Revenue |",
      "|:--|--:|",
      "| EMEA | 120 |",
      "",
      ...Array.from(
        { length: 60 },
        (_, i) =>
          `Paragraph ${i} with **bold** words and enough text to push the answer past four kilobytes of Markdown.`
      ),
    ].join("\n");
    expect(normal.length).toBeGreaterThan(4096);
    // Nested short list items, as a real pathological answer would be; the text of
    // the request marked SLOW is swallowed below, so how long the real parse would take is irrelevant.
    const slow = `SLOW ${suffix}\n\n${"- abcdefg\n  - abcdefg\n    - abcdefg\n".repeat(5300)}`;
    expect(slow.length).toBeGreaterThan(150_000);
    // Over the cap, or flagged pathological up front, the parser refuses it at once
    // and the timeout kill would go untested.
    expect(slow.length).toBeLessThan(MAX_MARKDOWN_CHARS);
    expect(isPathologicalMarkdown(slow)).toBe(false);

    await page.addInitScript(() => {
      const w = window as unknown as { __longTasks: number[]; __workerKills: number };
      w.__workerKills = 0;
      // A worker that never answers the SLOW text, and counts the times the client kills it.
      const RealWorker = window.Worker;
      class SilentWorker extends RealWorker {
        postMessage(message: unknown, transfer: Transferable[]): void;
        postMessage(message: unknown, options?: StructuredSerializeOptions): void;
        postMessage(
          message: unknown,
          transferOrOptions?: Transferable[] | StructuredSerializeOptions
        ) {
          const text = (message as { text?: unknown } | null)?.text;
          if (typeof text === "string" && text.startsWith("SLOW ")) return;
          (super.postMessage as (m: unknown, t?: unknown) => void).call(
            this,
            message,
            transferOrOptions
          );
        }
        terminate() {
          w.__workerKills += 1;
          super.terminate();
        }
      }
      window.Worker = SilentWorker as unknown as typeof Worker;
      w.__longTasks = [];
      try {
        new PerformanceObserver((list) => {
          for (const e of list.getEntries()) w.__longTasks.push(e.duration);
        }).observe({ entryTypes: ["longtask"] });
      } catch {
        // long-task entries unavailable: the click latency check still runs
      }
    });

    try {
      const mockModelId = await getMockModelId(client);
      await loginAsDevAdmin(page);
      await client.deleteAllConversations().catch(() => {});
      seeded = await seedPersonaForDevAdmin(client, mockModelId, { label: "md" });
      await page.goto("/");
      await waitForChatReady(page);

      // 1. A normal answer past the UI-thread limit: formatted by the real worker.
      mockLlm.script([{ type: "text", content: normal, chunkSize: 2000 }]);
      const composer = page.getByPlaceholder("Message…");
      await composer.fill("Give me the worker report.");
      await composer.press("Enter");
      const bubble = page.getByTestId("assistant-bubble").first();
      await expect(bubble.getByRole("heading", { name: `Worker report ${suffix}` })).toBeVisible({
        timeout: 30000,
      });
      await expect(bubble.getByRole("table")).toBeVisible();

      // 2. A slow one: the text shows plain, the page stays responsive while it is parsed.
      mockLlm.script([{ type: "text", content: slow, chunkSize: 30000 }]);
      await sendMessage(page, composer, "Give me the slow one.");
      const slowBubble = page.getByTestId("assistant-bubble").nth(1);
      await expect(slowBubble).toContainText(`SLOW ${suffix}`, { timeout: 30000 });
      // While the worker is busy: typing and clicking answer promptly.
      const started = Date.now();
      await composer.fill("still responsive");
      // The page's own event loop answers at once (a macrotask round trip, not rAF:
      // a headless tab may not run animation frames).
      const latency = await page.evaluate(
        () =>
          new Promise<number>((resolve) => {
            const t0 = performance.now();
            setTimeout(() => resolve(performance.now() - t0), 0);
          })
      );
      expect(latency).toBeLessThan(500);
      expect(Date.now() - started).toBeLessThan(5000);
      // The client gives up on the silent worker after its 2 s timeout and kills it; the
      // answer is still plain text: no list was drawn.
      await expect
        .poll(
          () => page.evaluate(() => (window as unknown as { __workerKills: number }).__workerKills),
          {
            timeout: 15000,
          }
        )
        .toBeGreaterThan(0);
      await expect(slowBubble.locator("ul, ol, li")).toHaveCount(0);
      await expect(slowBubble).toContainText("- abcdefg");
      await expect(composer).toHaveValue("still responsive");
      const longest = await page.evaluate(() =>
        Math.max(0, ...((window as unknown as { __longTasks: number[] }).__longTasks ?? []))
      );
      expect(longest).toBeLessThan(1000);
    } finally {
      await client.deleteAllConversations().catch(() => {});
      await seeded?.cleanup();
      await mockLlm.restore();
    }
  });
});
