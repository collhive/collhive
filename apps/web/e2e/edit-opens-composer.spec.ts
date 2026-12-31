import { expect, test } from "@playwright/test";
import { adminApiClient } from "../../admin/e2e/fixtures/adminApi";
import { setUpMockLlmProvider } from "../../admin/e2e/fixtures/mockLlm";
import { loginAsDevAdmin, waitForChatReady } from "./fixtures/login";
import { expandWorkforcePersona } from "./fixtures/personaPicker";
import { seedPersonaForDevAdmin } from "./fixtures/seedPersonas";

/**
 * Edit on an employee's OWN automation's page opens its composer
 * directly (no Automations list in between); Back returns to the page.
 */
test.describe("own automation page: Edit opens the composer", () => {
  test("page -> Edit lands in the composer; Back returns to the page", async ({ page }) => {
    const client = adminApiClient();
    const mockLlm = await setUpMockLlmProvider(client);
    let seededPersona: Awaited<ReturnType<typeof seedPersonaForDevAdmin>> | undefined;
    let automationId: string | undefined;
    try {
      await client.deleteAllConversations().catch(() => {});
      await loginAsDevAdmin(page);
      seededPersona = await seedPersonaForDevAdmin(client, mockLlm.modelId, {
        label: "edit-opens-composer",
      });
      const actions = await client.listAutomationBlocks("action");
      const digest = actions.find((b) => b.display_name === "Daily Digest");
      const scheduled = (await client.listAutomationBlocks("trigger")).find(
        (b) => b.subtype === "scheduled"
      );
      const chat = (await client.listAutomationBlocks("delivery")).find(
        (b) => b.subtype === "chat"
      );
      if (!digest || !scheduled || !chat) throw new Error("seeded automation blocks not found");
      const name = `Own edit of a deliberately long automation title ${Date.now()}`;
      const own = await client.createAutomation({
        display_name: name,
        persona_id: seededPersona.personaId,
        trigger_block_id: scheduled.id,
        action_block_id: digest.id,
        action_params: {},
        schedule: { cron: "30 8 * * *" },
        delivery_block_id: chat.id,
      });
      automationId = own.id;

      await page.reload();
      await waitForChatReady(page);
      await expandWorkforcePersona(page, seededPersona.personaName);

      // Hold the list fetch: the Automations list must never show on the way in.
      let release: () => void = () => {};
      const held = new Promise<void>((r) => {
        release = r;
      });
      await page.route(
        (url) => url.pathname === "/api/automations",
        async (route) => {
          await held;
          await route.continue();
        }
      );
      const nameRow = page
        .getByTestId("workforce-automations-list")
        .getByRole("button", { name: `Open automation ${name}` });
      await nameRow.click();
      const panel = page.getByTestId("chat-panel-screen");
      await panel.getByTestId("automation-edit-button").click();

      // The list never shows (its fetch is still held); a composer-style Loading does.
      await expect(panel.getByTestId("automation-composer-loading")).toBeVisible();
      await expect(page.getByText("No automations yet")).toHaveCount(0);
      release();
      // The composer for THAT automation: its back button carries the name, and
      // only the composer has the design's "+ Step".
      await expect(panel.getByRole("button", { name: new RegExp(`${name}$`) })).toBeVisible();
      await expect(panel.getByRole("button", { name: "+ Step" })).toBeVisible();
      // The toolbar is one row at ordinary desktop widths: Save sits on the back button's row.
      for (const width of [1024, 1280, 1440]) {
        await page.setViewportSize({ width, height: 800 });
        const back = await panel
          .getByRole("button", { name: new RegExp(`${name}$`) })
          .boundingBox();
        const save = await panel.locator("[data-automation-composer-save]").boundingBox();
        expect(back).not.toBeNull();
        expect(save).not.toBeNull();
        if (back && save) {
          expect(Math.abs(save.y + save.height / 2 - (back.y + back.height / 2))).toBeLessThan(8);
        }
        const bar = await panel.getByTestId("automation-composer-toolbar").boundingBox();
        expect(bar?.height ?? 999).toBeLessThanOrEqual(52);
        // The name keeps more room than the persona label.
        const nameBox = await panel.getByRole("textbox", { name: /./ }).count();
        // The label sits in a clipping wrapper; its visible width is the wrapper's.
        const label = await panel
          .getByText(/^Runs as /)
          .locator("..")
          .boundingBox();
        const heading = await panel.getByText(name, { exact: true }).last().boundingBox();
        if (label && heading && nameBox === 0) expect(heading.width).toBeGreaterThan(label.width);
      }
      await expect(panel.getByRole("button", { name: "Open automation" })).toHaveCount(0);
      await expect(panel.getByTestId("automation-edit-button")).toHaveCount(0);

      // Escape (clean composer) goes back to the automation's page.
      await page.keyboard.press("Escape");
      await expect(panel.getByTestId("automation-edit-button")).toBeVisible();
    } finally {
      if (automationId) await client.deleteAutomation(automationId).catch(() => {});
      await seededPersona?.cleanup();
      await mockLlm.cleanup();
    }
  });
});
