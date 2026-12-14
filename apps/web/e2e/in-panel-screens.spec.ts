import { expect, test } from "@playwright/test";
import { adminApiClient } from "../../admin/e2e/fixtures/adminApi";
import { setUpMockLlmProvider } from "../../admin/e2e/fixtures/mockLlm";
import { loginAsDevAdmin, waitForChatReady } from "./fixtures/login";
import { expandWorkforcePersona } from "./fixtures/personaPicker";
import { seedConversation } from "./fixtures/seedConversation";
import { devAdminUserId, seedPersonaForDevAdmin } from "./fixtures/seedPersonas";

/**
 * Teach a skill (and the automation screens) open inside the main
 * panel: the conversation sidebar and the chat top bar stay, and leaving with
 * unsaved edits asks "Discard changes?" first.
 */
test.describe("screens open in the main panel", () => {
  test("Teach a skill keeps the sidebar; an unsaved name is confirmed before a conversation opens", async ({
    page,
  }) => {
    const client = adminApiClient();
    const mockLlm = await setUpMockLlmProvider(client);
    let persona: Awaited<ReturnType<typeof seedPersonaForDevAdmin>> | undefined;

    try {
      await client.deleteAllConversations().catch(() => {});
      await loginAsDevAdmin(page);
      const userId = await devAdminUserId(client);
      persona = await seedPersonaForDevAdmin(client, mockLlm.modelId, {
        label: "in-panel-screens",
      });
      seedConversation(userId, { title: "E2E Panel First", personaIds: [persona.personaId] });
      const second = seedConversation(userId, {
        title: "E2E Panel Second",
        personaIds: [persona.personaId],
      });

      await page.reload();
      await waitForChatReady(page);
      await expandWorkforcePersona(page, persona.personaName);
      await page.getByRole("button", { name: /^Teach .+ a skill$/ }).click();
      await expect(page.getByText(`Teach ${persona.personaName} a skill`)).toBeVisible();

      // The sidebar (a conversation row, the Workforce card) and the top bar stay.
      await expect(page.getByText("E2E Panel Second")).toBeVisible();
      await expect(page.getByText("Personas", { exact: true })).toBeVisible();
      await expect(
        page.getByRole("button", { name: `Collapse persona ${persona.personaName}` })
      ).toBeVisible();
      await expect(page.getByTestId("chat-panel-screen")).toBeVisible();
      // The thread and composer are hidden, not shown beside the form.
      await expect(page.getByTestId("chat-panel")).toHaveAttribute("aria-hidden", "true");
      await expect(page.getByPlaceholder("Message…")).toBeHidden();

      // Nothing typed: a conversation opens straight away.
      await page.getByText("E2E Panel First").click();
      await waitForChatReady(page);
      await expect(page.getByTestId("chat-panel-screen")).toHaveCount(0);

      // Type a name, then click a conversation: confirm.
      await page.getByRole("button", { name: /^Teach .+ a skill$/ }).click();
      await page.getByLabel("Name").fill("E2E half typed skill");
      await page.getByText("E2E Panel Second").click();
      await expect(page.getByText("Discard changes?")).toBeVisible();

      // Keep editing: still on the form, name intact.
      await page.getByRole("button", { name: "Keep editing" }).click();
      await expect(page.getByLabel("Name")).toHaveValue("E2E half typed skill");

      // Discard: lands in the conversation that was clicked.
      await page.getByText("E2E Panel Second").click();
      // The conversation that was clicked is the one that opens: it is the one read.
      const read = page.waitForResponse(
        (r) => r.request().method() === "GET" && r.url().endsWith(`/api/conversations/${second.id}`)
      );
      await page.getByRole("button", { name: "Discard", exact: true }).click();
      await read;
      await expect(page.getByTestId("chat-panel")).not.toHaveAttribute("aria-hidden", "true");
      await waitForChatReady(page);
      await expect(page.getByTestId("chat-panel-screen")).toHaveCount(0);
      await expect(page.getByText("Discard changes?")).toHaveCount(0);
    } finally {
      await client.deleteAllConversations().catch(() => {});
      await persona?.cleanup();
      await mockLlm.cleanup();
    }
  });
});
