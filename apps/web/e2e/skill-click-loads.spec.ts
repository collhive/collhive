import { expect, test } from "@playwright/test";
import { adminApiClient } from "../../admin/e2e/fixtures/adminApi";
import { setUpMockLlmProvider } from "../../admin/e2e/fixtures/mockLlm";
import { loginAsDevAdmin, waitForChatReady } from "./fixtures/login";
import { personaCard } from "./fixtures/personaPicker";
import { seedConversation } from "./fixtures/seedConversation";
import {
  devAdminUserId,
  type SeededPersona,
  seedPersonaForDevAdmin,
} from "./fixtures/seedPersonas";

/**
 * A click on a skill row of a persona card loads the skill. In a
 * conversation that already includes the card's persona it loads IN PLACE (the
 * invoked-skill chip over the composer, the thread and the typed text stay);
 * in a conversation with other personas it starts a new chat with that persona
 * and the skill.
 */
test.describe("a skill row click loads the skill", () => {
  test("in place in a conversation with the persona, a new chat in one with another", async ({
    page,
  }) => {
    const client = adminApiClient();
    const mockLlm = await setUpMockLlmProvider(client);
    let a: SeededPersona | undefined;
    let b: SeededPersona | undefined;

    try {
      await client.deleteAllConversations().catch(() => {});
      await loginAsDevAdmin(page);
      const userId = await devAdminUserId(client);
      a = await seedPersonaForDevAdmin(client, mockLlm.modelId, { label: "click-a" });
      b = await seedPersonaForDevAdmin(client, mockLlm.modelId, { label: "click-b" });
      seedConversation(userId, {
        title: "E2E skill-click-loads With A",
        personaIds: [a.personaId],
      });
      seedConversation(userId, {
        title: "E2E skill-click-loads With B",
        personaIds: [b.personaId],
      });

      await page.reload();
      await waitForChatReady(page);
      const textarea = page.getByPlaceholder("Message…");
      const chip = page.getByTestId("invoked-skill-chip");
      // A conversation row lives in its persona's card; open the card first.
      const openCard = async (personaName: string) => {
        // Wait for the card in either state first: isVisible() does not wait.
        await expect(
          page
            .getByRole("button", { name: new RegExp(`^(Expand|Collapse) persona ${personaName}$`) })
            .first()
        ).toBeVisible();
        const expand = page.getByRole("button", { name: `Expand persona ${personaName}` });
        if (await expand.isVisible()) await expand.click();
        await expect(
          page.getByRole("button", { name: `Collapse persona ${personaName}` })
        ).toBeVisible();
      };

      // ---- A's conversation: loads in place ----
      await openCard(a.personaName);
      await page.getByText("E2E skill-click-loads With A").click();
      await waitForChatReady(page);
      await textarea.fill("keep this text");
      const inPlace = page.getByRole("button", {
        name: `Use skill ${a.skillDisplayName} in this conversation`,
      });
      await expect(inPlace).toHaveAttribute(
        "title",
        `Use skill ${a.skillDisplayName} in this conversation`
      );
      await inPlace.click();
      await expect(chip).toContainText(a.skillDisplayName);
      await expect(textarea).toHaveValue("keep this text");
      await expect(textarea).toBeFocused();
      await expect(page.getByText("E2E skill-click-loads With A").first()).toBeVisible();

      // ---- B's conversation: A's skill starts a new chat with A ----
      await openCard(b.personaName);
      await page.getByText("E2E skill-click-loads With B").click();
      await waitForChatReady(page);
      await expect(chip).toHaveCount(0);
      await openCard(a.personaName);
      const fresh = page.getByRole("button", {
        name: `Start a new chat with skill ${a.skillDisplayName}`,
      });
      await fresh.click();
      await expect(chip).toContainText(a.skillDisplayName);
      await expect(textarea).toHaveValue("");
      // The new chat is with A alone: A's picker card is pressed, B's is not.
      await expect(personaCard(page, a.personaName)).toHaveAttribute("aria-pressed", "true");
      await expect(personaCard(page, b.personaName)).toHaveAttribute("aria-pressed", "false");
    } finally {
      await client.deleteAllConversations().catch(() => {});
      await b?.cleanup();
      await a?.cleanup();
      await mockLlm.cleanup();
    }
  });
});
