import { expect, test } from "@playwright/test";
import { adminApiClient } from "../../admin/e2e/fixtures/adminApi";
import { pointModelAtMockLlm } from "../../admin/e2e/fixtures/mockLlm";
import { loginAsDevAdmin, waitForChatReady } from "./fixtures/login";
import { getMockModelId } from "./fixtures/mockModel";
import { type SeededPersona, seedPersonaForDevAdmin } from "./fixtures/seedPersonas";
import { sendMessage } from "./fixtures/sendMessage";

/**
 * (decision 2026-10-20) — the built-in `download_file` tool, end to
 * end in the employee web app on the shared mock LLM.
 *
 * A persona with the built-in tools server attached is offered
 * `download_file`; the scripted model calls it with a CSV; the reply shows a
 * persistent file card (name, size, Download), nothing downloads by itself,
 * the click downloads the exact content, and the card is still there after a
 * reload (the file is an attachment of the stored reply). A refused call (a
 * type outside the allowlist) reaches the model as a tool error and the
 * next, corrected call delivers.
 *
 * Each test seeds and sweeps its own entities (`E2E Chat ` prefix).
 */

const CSV = "name,total\nMeridian,120\nAcme,75\n";

test.describe("download_file hands the user a file card", () => {
  test("the model's file appears as a card, downloads on click, survives a reload", async ({
    page,
  }) => {
    const client = adminApiClient();
    const mockLlm = await pointModelAtMockLlm(client, ["supervisor"]);
    let seeded: SeededPersona | undefined;
    const reply = `E2E Chat download reply ${Date.now()}: I put the totals in a CSV for you.`;

    try {
      const mockModelId = await getMockModelId(client);
      await loginAsDevAdmin(page);
      await client.deleteAllConversations().catch(() => {});
      seeded = await seedPersonaForDevAdmin(client, mockModelId, { label: "file" });
      const builtin = await client.admin.getBuiltinTools();
      await client.admin.setPersonaServer(seeded.personaId, builtin.server_id, {
        tool_names: ["download_file"],
      });

      await page.goto("/");
      await waitForChatReady(page);

      mockLlm.script([
        {
          type: "tool_calls",
          calls: [
            // Refused: an extension outside the allowlist. The model reads why.
            {
              name: "download_file",
              arguments: { filename: "totals", extension: "exe", content: "MZ" },
            },
          ],
        },
        {
          type: "tool_calls",
          calls: [
            {
              name: "download_file",
              arguments: { filename: "totals", extension: "csv", content: CSV },
            },
          ],
        },
        { type: "text", content: reply },
      ]);
      const textarea = page.getByPlaceholder("Message…");
      await sendMessage(page, textarea, "Give me the totals as a file.");

      await expect(page.getByText(reply)).toBeVisible({ timeout: 20000 });

      // The model was offered the tool and read the first call's refusal.
      const requests = [...mockLlm.requests()] as {
        tools?: { function?: { name?: string } }[];
        messages?: { role?: string; content?: unknown }[];
      }[];
      expect(requests).toHaveLength(3);
      expect((requests[0].tools ?? []).map((t) => t.function?.name)).toEqual(["download_file"]);
      expect(JSON.stringify(requests[1].messages)).toContain("extension 'exe' is not supported");

      // One file card: name and size, a Download action. Nothing was saved yet.
      const card = page.getByRole("button", { name: /^Download totals\.csv, / });
      await expect(card).toBeVisible();
      await expect(card).toContainText("totals.csv");
      await expect(card).toContainText("Download");
      // Decision 2026-12-06: the card sits under the answer text, not above it.
      const textBox = await page.getByText(reply).boundingBox();
      const cardBox = await card.boundingBox();
      expect(textBox && cardBox && cardBox.y > textBox.y).toBe(true);

      const [download] = await Promise.all([page.waitForEvent("download"), card.click()]);
      expect(download.suggestedFilename()).toBe("totals.csv");
      const stream = await download.createReadStream();
      const chunks: Buffer[] = [];
      for await (const chunk of stream) chunks.push(chunk as Buffer);
      expect(Buffer.concat(chunks).toString("utf8")).toBe(CSV);

      // Persistent: the card is part of the stored reply.
      await page.reload();
      await waitForChatReady(page);
      await expect(page.getByRole("button", { name: /^Download totals\.csv, / })).toBeVisible({
        timeout: 15000,
      });
    } finally {
      await client.deleteAllConversations().catch(() => {});
      await seeded?.cleanup();
      await mockLlm.restore();
    }
  });
});
