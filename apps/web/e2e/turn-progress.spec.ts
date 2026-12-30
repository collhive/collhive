import { expect, test } from "@playwright/test";
import { adminApiClient } from "../../admin/e2e/fixtures/adminApi";
import { pointModelAtMockLlm } from "../../admin/e2e/fixtures/mockLlm";
import { loginAsDevAdmin, waitForChatReady } from "./fixtures/login";
import { getMockModelId } from "./fixtures/mockModel";
import { type SeededPersona, seedPersonaForDevAdmin } from "./fixtures/seedPersonas";
import { sendMessage } from "./fixtures/sendMessage";
import { getCapturedChatFrames, installChatSocketCapture } from "./fixtures/wsCapture";

/**
 * The compact bubble's running line and the turn's own dot, end to end
 * in the employee web app on the shared mock LLM, with Detailed view OFF.
 *
 * The harness forces `detailed_view_mode: locked_on` (`globalSetup.ts`) so
 * trace frames stream; this spec patches the tenant to `locked_off` for its own
 * duration (set before the page loads: the mode is read when the chat page
 * boots) and puts `locked_on` back in `finally`, so no other spec sees it.
 *
 * A turn that uses a tool goes "Using Built-in tools…" (milliseconds: the tool
 * is instant, so a MutationObserver records every line the page showed), then
 * "Reading the results…" while the model is still writing (the scripted answer
 * waits before its first byte); the answer then replaces the line and the dot
 * reads "Results ready". The wire carries `progress` frames and no
 * `trace_event` frame at all.
 */
const BUILTIN_SERVER = "Built-in tools";

test.describe("the running line and the turn's dot, Detailed view off", () => {
  test("a tool turn shows Using …, then the answer, and the dot reads Results ready", async ({
    page,
  }) => {
    const client = adminApiClient();
    const mockLlm = await pointModelAtMockLlm(client, ["supervisor"]);
    let seeded: SeededPersona | undefined;
    const reply = `E2E Chat progress reply ${Date.now()}: the file is ready.`;

    try {
      await client.admin.patchTenantConfig({ detailed_view_mode: "locked_off" });
      const mockModelId = await getMockModelId(client);
      await loginAsDevAdmin(page);
      await client.deleteAllConversations().catch(() => {});
      seeded = await seedPersonaForDevAdmin(client, mockModelId, { label: "progress" });
      const builtin = await client.admin.getBuiltinTools();
      await client.admin.setPersonaServer(seeded.personaId, builtin.server_id, {
        tool_names: ["download_file"],
      });

      await installChatSocketCapture(page);
      // The tool runs in milliseconds, so "Using …" is on screen only briefly:
      // record every running line the page ever shows.
      await page.addInitScript(() => {
        const seen: string[] = [];
        (window as unknown as { __runningLines: string[] }).__runningLines = seen;
        const pattern = /^(Thinking|Using .+|Reading the results|Choosing who should answer)…$/;
        new MutationObserver(() => {
          for (const el of document.querySelectorAll("[data-testid='assistant-bubble'] span")) {
            const text = el.textContent?.trim() ?? "";
            if (pattern.test(text) && seen[seen.length - 1] !== text) seen.push(text);
          }
        }).observe(document, { subtree: true, childList: true, characterData: true });
      });
      await page.goto("/");
      await waitForChatReady(page);

      mockLlm.script([
        {
          type: "tool_calls",
          calls: [
            {
              name: "download_file",
              arguments: { filename: "totals", extension: "csv", content: "a,b\n1,2\n" },
            },
          ],
        },
        // The model takes a while to write: the line stays on screen.
        { type: "text", content: reply, startDelayMs: 6000 },
      ]);
      const textarea = page.getByPlaceholder("Message…");
      await sendMessage(page, textarea, "Give me the totals as a file.");

      const bubbleColumn = page.getByTestId("assistant-bubble").locator("..");
      // While the model is still writing its answer, the line reads "Reading
      // the results…" and the dot says Working.
      await expect(page.getByText(`Reading the results…`)).toBeVisible({ timeout: 20000 });
      await expect(bubbleColumn.getByRole("img", { name: "Working" })).toBeVisible();
      await expect(page.getByText(/is working…/)).toHaveCount(0);

      await expect(page.getByText(reply)).toBeVisible({ timeout: 20000 });
      await expect(page.getByText("Reading the results…")).toHaveCount(0);
      await expect(bubbleColumn.getByRole("img", { name: "Results ready" })).toBeVisible();

      const lines = await page.evaluate(
        () => (window as unknown as { __runningLines: string[] }).__runningLines
      );
      expect(lines).toContain(`Using ${BUILTIN_SERVER}…`);
      expect(lines.at(-1)).toBe("Reading the results…");

      // On the wire: progress frames, in order, naming only the server's
      // display name - and no trace_event frame at all (Detailed view off).
      const frames = (await getCapturedChatFrames(page)) as {
        type?: string;
        kind?: string;
        server_name?: string;
        tool?: string;
      }[];
      expect(frames.filter((f) => f.type === "trace_event")).toEqual([]);
      const progress = frames.filter((f) => f.type === "progress");
      expect(progress.map((f) => f.kind)).toEqual(["thinking", "using_tool", "reading_results"]);
      expect(progress[1].server_name).toBe(BUILTIN_SERVER);
      expect(JSON.stringify(progress)).not.toContain("download_file");
    } finally {
      // A failed restore would leave every later spec on locked_off: say so.
      await client.admin
        .patchTenantConfig({ detailed_view_mode: "locked_on" })
        .catch((err) =>
          console.error("progress: could not restore detailed_view_mode=locked_on", err)
        );
      await client.deleteAllConversations().catch(() => {});
      await seeded?.cleanup();
      await mockLlm.restore();
    }
  });
});
