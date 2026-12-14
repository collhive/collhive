import { expect, type Page, test } from "@playwright/test";
import { adminApiClient, seedMinimalSkillDependencies } from "./fixtures/adminApi";
import { loginAsDevAdmin } from "./fixtures/login";

/**
 * One model list per setting, end to end against the real
 * backend:
 *
 * 1. a CHAIN set as a persona's first choice survives a save and a reload,
 *    still first (the API's `models` and the editor's "First choice" row);
 * 2. on Admin → Models, the selected tab is in the URL: switch to Guard,
 *    reload, and the page is still on Guard (and the arrow keys move between
 *    the tabs).
 *
 * `E2E ` prefix on every display name and chain name (the globalTeardown
 * sweep relies on it); cleanup runs in a `finally`.
 */

async function openPersonaModels(page: Page, personaId: string, personaName: string) {
  await page.goto(`/admin/personas?persona=${personaId}`);
  await page.getByRole("button", { name: `Actions for ${personaName}` }).click();
  await page.getByRole("menuitem", { name: "Models" }).click();
  return page.getByRole("group", { name: "Models setting", exact: true });
}

test.describe("one model list per setting", () => {
  test("a chain as a persona's first choice is saved and is still first after a reload", async ({
    page,
  }) => {
    const client = adminApiClient();
    let deps: Awaited<ReturnType<typeof seedMinimalSkillDependencies>> | undefined;
    let chainId: string | undefined;
    let memberId: string | undefined;
    try {
      deps = await seedMinimalSkillDependencies(client);
      const stamp = Date.now();
      const member = await client.admin.createModel(deps.provider.id, {
        model_identifier: `e2e-model-lists-per-setting-member-${stamp}`,
        display_name: `E2E model-lists-per-setting Member ${stamp}`,
      });
      memberId = member.id;
      const chain = await client.admin.createModelChain({
        name: `E2E model-lists-per-setting Chain ${stamp}`,
        model_ids: [member.id],
      });
      chainId = chain.id;
      const persona = deps.persona;

      await loginAsDevAdmin(page);
      let setting = await openPersonaModels(page, persona.id, persona.name);
      // Today the persona's first choice is its model; make it the chain.
      await expect(setting.getByLabel("Entry 1 model", { exact: true })).toHaveValue(deps.model.id);
      await setting.getByRole("radio", { name: "Chain" }).first().click();
      await setting
        .getByLabel("Entry 1 chain", { exact: true })
        .selectOption({ label: `${chain.name} (1 model)` });
      // …and keep the model after it.
      await setting.getByRole("button", { name: "Add model or chain" }).click();
      await setting
        .getByLabel("Entry 2 model", { exact: true })
        .selectOption({ label: `${deps.provider.name} / ${deps.model.display_name}` });
      await page.getByRole("button", { name: "Save" }).click();
      await expect(setting).toBeHidden();

      const expected = [{ chain_id: chain.id }, { model_id: deps.model.id }];
      expect((await client.admin.getPersona(persona.id)).models).toEqual(expected);

      // Reload: the chain is still the FIRST choice.
      await page.reload();
      setting = await openPersonaModels(page, persona.id, persona.name);
      await expect(setting.getByLabel("Entry 1 chain", { exact: true })).toHaveValue(chain.id);
      await expect(setting.getByTestId("form-persona-model-entry-caption-0")).toHaveText(
        "First choice"
      );
      await expect(setting.getByLabel("Entry 2 model", { exact: true })).toHaveValue(deps.model.id);
      expect((await client.admin.getPersona(persona.id)).models).toEqual(expected);
      await page.getByRole("button", { name: "Cancel" }).click();
    } finally {
      // The persona holds the chain and the model: put it back on the model
      // alone before they are deleted (a list that holds one blocks it).
      if (deps) {
        await client.admin
          .patchPersona(deps.persona.id, { models: [{ model_id: deps.model.id }] })
          .catch(() => {});
        await client.admin.deletePersona(deps.persona.id).catch(() => {});
      }
      if (chainId) await client.admin.deleteModelChain(chainId).catch(() => {});
      if (deps && memberId)
        await client.admin.deleteModel(deps.provider.id, memberId).catch(() => {});
      await deps?.cleanup();
    }
  });

  test("Admin → Models: the selected tab is in the URL and survives a reload", async ({ page }) => {
    await loginAsDevAdmin(page);
    await page.goto("/admin/models");
    const tabs = page.getByRole("tablist", { name: "Model roles" });
    await expect(tabs.getByRole("tab", { name: "Supervisor" })).toHaveAttribute(
      "aria-selected",
      "true"
    );

    await tabs.getByRole("tab", { name: "Guard" }).click();
    await expect(page).toHaveURL(/\/admin\/models\?tab=guard$/);
    await expect(
      page.getByRole("group", { name: "Guard Model (Chat Policy) setting" })
    ).toBeVisible();

    await page.reload();
    await expect(tabs.getByRole("tab", { name: "Guard" })).toHaveAttribute("aria-selected", "true");
    await expect(
      page.getByRole("group", { name: "Guard Model (Chat Policy) setting" })
    ).toBeVisible();
    await expect(page).toHaveURL(/\/admin\/models\?tab=guard$/);

    // Arrow keys move between the tabs, the URL following.
    await tabs.getByRole("tab", { name: "Guard" }).focus();
    await page.keyboard.press("ArrowLeft");
    await expect(page).toHaveURL(/\/admin\/models\?tab=title_generator$/);
    await expect(
      page.getByRole("group", { name: "Conversation Title Model setting" })
    ).toBeVisible();
  });
});
