import { expect, test } from "@playwright/test";
import { adminApiClient } from "../../admin/e2e/fixtures/adminApi";
import { MOCK_PROVIDER_NAME, pointModelAtMockLlm } from "../../admin/e2e/fixtures/mockLlm";
import { loginAsDevAdmin, waitForChatReady } from "./fixtures/login";
import { getMockModelId } from "./fixtures/mockModel";
import { type SeededPersona, seedPersonaForDevAdmin } from "./fixtures/seedPersonas";
import { sendMessage } from "./fixtures/sendMessage";

/**
 * Old tool results inside one answer are replaced by stubs once the
 * context passes 60% of the model's window, end to end in the employee web app
 * on the shared mock LLM.
 *
 * The persona attaches the built-in `read_my_skill`; six personal skills carry
 * a ~4,000 character description each, and the scripted model reads all six
 * one after the other. The mock model's context window is set small, so the
 * later requests carry the OLDER reads as "Output of `read_my_skill`, … already
 * read; call read_more with call=cN" and offer `read_more`, never the two
 * newest reads. The answer shows one quiet line ("Some earlier tool results
 * were compacted to make room."), also after a reload.
 *
 * Each test seeds and sweeps its own entities (`E2E Chat ` prefix).
 */

type OpenAiMessage = { role?: string; content?: unknown };
type Captured = { messages?: OpenAiMessage[]; tools?: { function?: { name?: string } }[] };

const NOTE = "Some earlier tool results were compacted to make room.";

test.describe("compacting old tool results inside one answer", () => {
  test("stubs the older reads, offers read_more, and draws the quiet note (also after a reload)", async ({
    page,
  }) => {
    const client = adminApiClient();
    const mockLlm = await pointModelAtMockLlm(client, ["supervisor"]);
    let seeded: SeededPersona | undefined;
    let previousWindow: number | null | undefined;
    const suffix = `${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
    const reply = `E2E Chat compacted reply ${suffix}: I read all six notes.`;
    const skillIds: string[] = [];

    try {
      const mockModelId = await getMockModelId(client);
      const provider = (await client.admin.listProviders()).find(
        (p) => p.name === MOCK_PROVIDER_NAME
      );
      if (!provider) throw new Error("mock provider missing");
      previousWindow = (await client.admin.listModels(provider.id)).find(
        (m) => m.id === mockModelId
      )?.context_window;
      // 6,000 tokens: 60% is 3,600, about three of the reads below.
      await client.admin.patchModel(provider.id, mockModelId, { context_window: 6000 });

      await loginAsDevAdmin(page);
      await client.deleteAllConversations().catch(() => {});
      seeded = await seedPersonaForDevAdmin(client, mockModelId, { label: "compact" });
      const builtin = await client.admin.getBuiltinTools();
      await client.admin.setPersonaServer(seeded.personaId, builtin.server_id, {
        tool_names: ["read_my_skill"],
      });
      for (let i = 0; i < 6; i++) {
        const skill = await client.createPersonalSkill({
          display_name: `E2E Chat compacted Note ${i} ${suffix}`,
          description: `note ${i}: ${"lorem ipsum dolor sit amet ".repeat(150)}`.slice(0, 3900),
          persona_id: seeded.personaId,
          tools: [],
        });
        skillIds.push(skill.id);
      }

      await page.goto("/");
      await waitForChatReady(page);

      mockLlm.script([
        ...skillIds.map((id) => ({
          type: "tool_calls" as const,
          calls: [{ name: "read_my_skill", arguments: { skill_id: id } }],
        })),
        { type: "text" as const, content: reply, chunkSize: 16 },
      ]);
      const composer = page.getByPlaceholder("Message…");
      await sendMessage(page, composer, "Read all six of my notes.");
      await expect(page.getByText(reply)).toBeVisible({ timeout: 40000 });

      // One quiet line under the answer, in the standard view.
      const note = page.getByTestId("tool-results-compacted-note");
      await expect(note).toHaveCount(1);
      await expect(note).toHaveText(NOTE);

      // The last request carried stubs for the OLD reads (not the two newest), and
      // offered read_more.
      const requests = [...mockLlm.requests()] as Captured[];
      const last = requests[requests.length - 1];
      const toolMessages = (last.messages ?? []).filter((m) => m.role === "tool");
      expect(toolMessages).toHaveLength(6);
      const isStub = (m: OpenAiMessage) =>
        /^Output of `read_my_skill`, [\d.]+ KB, already read; call read_more with call=c\d+/.test(
          String(m.content)
        );
      const stubbed = toolMessages.map(isStub);
      expect(stubbed.some(Boolean)).toBe(true);
      expect(stubbed.slice(-2)).toEqual([false, false]);
      // Oldest first: the stubs are a prefix.
      expect(stubbed).toEqual([...stubbed].sort((a, b) => Number(b) - Number(a)));
      expect((last.tools ?? []).map((t) => t.function?.name)).toContain("read_more");
      // The first request offered no read_more: nothing was cut or compacted yet.
      expect((requests[0].tools ?? []).map((t) => t.function?.name)).not.toContain("read_more");

      // A reload keeps the note: it is stored on the answer.
      await page.reload();
      await waitForChatReady(page);
      await expect(page.getByText(reply)).toBeVisible({ timeout: 15000 });
      await expect(page.getByTestId("tool-results-compacted-note")).toHaveText(NOTE);
    } finally {
      await client.deleteAllConversations().catch(() => {});
      for (const id of skillIds) await client.deletePersonalSkill(id).catch(() => {});
      await seeded?.cleanup();
      if (previousWindow !== undefined) {
        const provider = (await client.admin.listProviders()).find(
          (p) => p.name === MOCK_PROVIDER_NAME
        );
        const mockModelId = await getMockModelId(client).catch(() => null);
        if (provider && mockModelId) {
          await client.admin
            .patchModel(provider.id, mockModelId, { context_window: previousWindow })
            .catch(() => {});
        }
      }
      await mockLlm.restore();
    }
  });

  test("an ordinary tool loop carries no note", async ({ page }) => {
    const client = adminApiClient();
    const mockLlm = await pointModelAtMockLlm(client, ["supervisor"]);
    let seeded: SeededPersona | undefined;
    const suffix = `${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
    const reply = `E2E Chat compacted plain reply ${suffix}.`;
    try {
      const mockModelId = await getMockModelId(client);
      await loginAsDevAdmin(page);
      await client.deleteAllConversations().catch(() => {});
      seeded = await seedPersonaForDevAdmin(client, mockModelId, { label: "plain" });
      const builtin = await client.admin.getBuiltinTools();
      await client.admin.setPersonaServer(seeded.personaId, builtin.server_id, {
        tool_names: ["list_my_skills"],
      });
      await page.goto("/");
      await waitForChatReady(page);
      mockLlm.script([
        { type: "tool_calls", calls: [{ name: "list_my_skills", arguments: {} }] },
        { type: "text", content: reply },
      ]);
      const composer = page.getByPlaceholder("Message…");
      await sendMessage(page, composer, "What skills do I have?");
      await expect(page.getByText(reply)).toBeVisible({ timeout: 30000 });
      await expect(page.getByTestId("tool-results-compacted-note")).toHaveCount(0);
    } finally {
      await client.deleteAllConversations().catch(() => {});
      await seeded?.cleanup();
      await mockLlm.restore();
    }
  });
});
