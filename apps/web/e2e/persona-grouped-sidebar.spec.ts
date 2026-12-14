import { expect, type Page, test } from "@playwright/test";
import { adminApiClient } from "../../admin/e2e/fixtures/adminApi";
import { setUpMockLlmProvider } from "../../admin/e2e/fixtures/mockLlm";
import { loginAsDevAdmin, waitForChatReady } from "./fixtures/login";
import { seedConversation } from "./fixtures/seedConversation";
import { devAdminUserId, seedPersonaForDevAdmin } from "./fixtures/seedPersonas";

/**
 * Decision 2026-10-20 — the sidebar's conversations are partitioned by
 * persona; the flat list and the global "Delete all conversations" button are
 * gone. Browser-level end to end: a persona's card lists only its own
 * single-persona conversations (one "Recent conversations" list, the
 * pinned old one on top), "Show all" pages the rest in; a conversation of two
 * personas is listed once, in the combined group; pinning keeps a row listed; the card's delete-all icon
 * removes everything in that group except pinned conversations and leaves the
 * other groups alone.
 */
async function rowOf(page: Page, title: string) {
  return page.getByRole("button", { name: new RegExp(title) }).locator("xpath=..");
}

test.describe("persona-grouped conversation sidebar", () => {
  test.setTimeout(120_000);
  test("groups, pin, Show all and the group delete-all", async ({ page }) => {
    const client = adminApiClient();
    const mockLlm = await setUpMockLlmProvider(client);
    let personaA: Awaited<ReturnType<typeof seedPersonaForDevAdmin>> | undefined;
    let personaB: Awaited<ReturnType<typeof seedPersonaForDevAdmin>> | undefined;

    try {
      await client.deleteAllConversations().catch(() => {});
      await loginAsDevAdmin(page);
      const userId = await devAdminUserId(client);
      // Created in order: A is first in the persona-picker order, so the
      // combined group reads "A & B".
      personaA = await seedPersonaForDevAdmin(client, mockLlm.modelId, { label: "grouped-a" });
      personaB = await seedPersonaForDevAdmin(client, mockLlm.modelId, { label: "grouped-b" });

      seedConversation(userId, {
        title: "A pinned oldest",
        personaIds: [personaA.personaId],
        minutesAgo: 500,
        pinned: true,
      });
      for (let i = 1; i <= 12; i++) {
        seedConversation(userId, {
          title: `A chat ${String(i).padStart(2, "0")}`,
          personaIds: [personaA.personaId],
          minutesAgo: i,
        });
      }
      const both = seedConversation(userId, {
        title: "Both chat",
        personaIds: [personaB.personaId, personaA.personaId],
        minutesAgo: 1,
      });
      seedConversation(userId, { title: "Legacy chat", personaIds: [], minutesAgo: 600 });

      await page.reload();
      await waitForChatReady(page);

      // No flat list, no global delete-all.
      await expect(
        page.getByRole("button", { name: "Delete all conversations", exact: true })
      ).toHaveCount(0);
      await expect(page.getByText("No conversations yet.")).toHaveCount(0);

      // Combined group (once, not under either card) and Other, after the cards.
      const combinedName = `${personaA.personaName} & ${personaB.personaName}`;
      await expect(
        page.getByRole("button", { name: `Expand group ${combinedName}` })
      ).toBeVisible();
      await expect(
        page.getByRole("button", { name: "Expand group Other conversations" })
      ).toBeVisible();

      // Persona A's card: one "Recent conversations" list, no inner
      // label. The group's first page carries its pin on top of 10 unpinned rows;
      // the list shows the first 10 of them, "Show all" the rest.
      const expandA = page.getByRole("button", { name: `Expand persona ${personaA.personaName}` });
      if (await expandA.isVisible()) await expandA.click();
      const recent = page.getByTestId("workforce-recent");
      await expect(page.getByTestId("workforce-recent-toggle")).toHaveAttribute(
        "aria-expanded",
        "true"
      );
      await expect(recent.getByText("A pinned oldest")).toBeVisible();
      await expect(recent.getByText("A chat 01")).toBeVisible();
      await expect(recent.getByText("A chat 09")).toBeVisible();
      await expect(page.getByText("A chat 10")).toHaveCount(0);
      await expect(page.getByText("A chat 11")).toHaveCount(0);
      await expect(page.getByText("Both chat")).toHaveCount(0);
      await expect(page.getByText("Legacy chat")).toHaveCount(0);
      await expect(recent.getByText("Earlier")).toHaveCount(0);
      await expect(page.getByTestId("workforce-history")).toHaveCount(0);

      // Opening a row keeps the list as it is.
      await recent.getByText("A chat 05").click();
      await expect(recent.getByText("A pinned oldest")).toBeVisible();

      // Show all pages in the rest: chats 10-12 land after the others.
      await page.getByRole("button", { name: "Show all" }).click();
      await expect(page.getByText("A chat 12")).toHaveCount(1);
      const rows = await page
        .getByTestId("workforce-recent-list")
        .getByText(/^A (chat \d\d|pinned oldest)$/)
        .allTextContents();
      expect(rows).toEqual([
        "A pinned oldest",
        ...Array.from({ length: 12 }, (_, i) => `A chat ${String(i + 1).padStart(2, "0")}`),
      ]);

      // Opening a combined-group row keeps that group open (its conversation
      // detail names a persona, which must not collapse the group).
      await page.getByRole("button", { name: `Expand group ${combinedName}` }).click();
      await Promise.all([
        page.waitForResponse(
          (resp) =>
            resp.url().includes(`/api/conversations/${both.id}`) &&
            resp.request().method() === "GET"
        ),
        page.getByText("Both chat").click(),
      ]);
      await expect(page.getByText("Both chat")).toBeVisible();
      // Cards are independent toggles - A's card stays open beside the group.
      await expect(page.getByText("A chat 05")).toBeVisible();

      // Pin a row: it stays in the list.
      const row = await rowOf(page, "A chat 05");
      await row.hover();
      await row.getByRole("button", { name: "Pin conversation" }).click();
      await expect(row.getByRole("button", { name: "Unpin conversation" })).toBeVisible();
      await expect(recent.getByText("A chat 05")).toBeVisible();

      // Group delete-all: confirm names the group and the count (2 pinned kept).
      await page
        .getByRole("button", {
          name: `Delete all conversations in ${personaA.personaName}`,
          exact: true,
        })
        .click();
      const dialog = page.getByRole("dialog");
      await expect(dialog).toContainText(`11 conversations in ${personaA.personaName}`);
      await dialog.getByPlaceholder("Type DELETE").fill("DELETE");
      await dialog.getByRole("button", { name: "Delete all" }).click();
      await expect(dialog).toHaveCount(0);

      await expect(page.getByText("A pinned oldest")).toBeVisible();
      await expect(page.getByText("A chat 05")).toBeVisible();
      await expect(page.getByText("A chat 01")).toHaveCount(0);

      // The other groups were not touched: 2 kept in A + combined + legacy.
      await expect.poll(async () => (await client.listConversations({ limit: 50 })).length).toBe(4);
    } finally {
      await client.deleteAllConversations().catch(() => {});
      await personaB?.cleanup();
      await personaA?.cleanup();
      await mockLlm.cleanup();
    }
  });
});
