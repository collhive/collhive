import { expect, type Page, test } from "@playwright/test";
import { adminApiClient, seedMinimalSkillDependencies } from "./fixtures/adminApi";
import { loginAsDevAdmin } from "./fixtures/login";

/**
 * Model chains and model lists (one list per setting), end to
 * end against the real backend:
 *
 * 1. create a chain on Admin → Providers → Chains;
 * 2. on the persona's "Models" panel (the row menu's second
 *    item; it used to be the "Edit" panel), add it and a model after the
 *    persona's first choice (the shared `ModelSetting` / `ModelListEditor`),
 *    save;
 * 3. reload: all three persisted, in order;
 * 4. try to delete the chain: refused inline, naming the persona;
 * 5. remove it from the persona, then delete the chain.
 *
 * And one Admin → Models setting (the guard, on its tab) saving a list,
 * restored afterwards.
 *
 * `E2E ` prefix on every display name and chain name (the globalTeardown
 * sweep relies on it); cleanup runs in a `finally`.
 */

async function openPersonaEditor(page: Page, personaId: string, personaName: string) {
  await page.goto(`/admin/personas?persona=${personaId}`);
  await page.getByRole("button", { name: `Actions for ${personaName}` }).click();
  await page.getByRole("menuitem", { name: "Models" }).click();
  return page.getByRole("group", { name: "Models setting", exact: true });
}

test.describe("chains and model lists", () => {
  test("a chain and a model after a persona's first choice; an in-use chain cannot be deleted", async ({
    page,
  }) => {
    const client = adminApiClient();
    let deps: Awaited<ReturnType<typeof seedMinimalSkillDependencies>> | undefined;
    const modelIds: string[] = [];
    let chainId: string | undefined;
    try {
      deps = await seedMinimalSkillDependencies(client);
      const stamp = Date.now();
      const provider = deps.provider;
      const persona = deps.persona;
      const backupModel = await client.admin.createModel(provider.id, {
        model_identifier: `e2e-model-lists-backup-${stamp}`,
        display_name: `E2E model-lists Backup ${stamp}`,
      });
      modelIds.push(backupModel.id);
      const chainModel = await client.admin.createModel(provider.id, {
        model_identifier: `e2e-model-lists-chain-${stamp}`,
        display_name: `E2E model-lists Chain Member ${stamp}`,
      });
      modelIds.push(chainModel.id);
      const chainName = `E2E model-lists Chain ${stamp}`;
      const backupLabel = `${provider.name} / ${backupModel.display_name}`;

      await loginAsDevAdmin(page);

      // 1. Create the chain on Providers → Chains.
      await page.goto("/admin/providers/chains");
      await page.getByRole("button", { name: "New chain" }).click();
      await page.getByLabel("Name", { exact: true }).fill(chainName);
      await page
        .getByLabel("Model 1", { exact: true })
        .selectOption({ label: `${provider.name} / ${chainModel.display_name}` });
      await page.getByRole("button", { name: "Create chain" }).click();
      const card = page.getByRole("region", { name: `Chain ${chainName}` });
      await expect(card).toBeVisible();
      chainId = (await client.admin.listModelChains()).find((c) => c.name === chainName)?.id;
      expect(chainId).toBeDefined();

      // 2. The Models panel: the persona's first choice is its model; add
      // the chain, then the model, after it.
      let setting = await openPersonaEditor(page, persona.id, persona.name);
      await expect(setting.getByLabel("Entry 1 model", { exact: true })).toHaveValue(deps.model.id);
      await setting.getByRole("button", { name: "Add model or chain" }).click();
      await setting.getByRole("listitem").nth(1).getByRole("radio", { name: "Chain" }).click();
      await setting
        .getByLabel("Entry 2 chain", { exact: true })
        .selectOption({ label: `${chainName} (1 model)` });
      await setting.getByRole("button", { name: "Add model or chain" }).click();
      await setting
        .getByLabel("Entry 3 model", { exact: true })
        .selectOption({ label: backupLabel });
      await page.getByRole("button", { name: "Save" }).click();
      await expect(setting).toBeHidden();

      // 3. Reload: persisted, in order — in the editor and in the API.
      await page.reload();
      setting = await openPersonaEditor(page, persona.id, persona.name);
      await expect(setting.getByLabel("Entry 1 model", { exact: true })).toHaveValue(deps.model.id);
      await expect(setting.getByLabel("Entry 2 chain", { exact: true })).toHaveValue(
        chainId as string
      );
      await expect(setting.getByLabel("Entry 3 model", { exact: true })).toHaveValue(
        backupModel.id
      );
      expect((await client.admin.getPersona(persona.id)).models).toEqual([
        { model_id: deps.model.id },
        { chain_id: chainId },
        { model_id: backupModel.id },
      ]);
      await page.getByRole("button", { name: "Cancel" }).click();

      // 4. Deleting the chain is refused inline, naming the persona.
      await page.goto("/admin/providers/chains");
      await card.getByRole("button", { name: `Delete ${chainName}` }).click();
      await page.getByRole("dialog").getByRole("button", { name: "Delete" }).click();
      const refusal = card.getByRole("alert");
      await expect(refusal).toContainText("Can’t delete — this chain is still used by:");
      await expect(refusal).toContainText(`Persona: ${persona.name}`);
      await expect(card).toBeVisible();

      // 5. Remove it from the persona, then the delete goes through.
      setting = await openPersonaEditor(page, persona.id, persona.name);
      await setting.getByRole("button", { name: `Remove ${chainName}` }).click();
      await expect(setting.getByLabel("Entry 2 model", { exact: true })).toHaveValue(
        backupModel.id
      );
      await page.getByRole("button", { name: "Save" }).click();
      await expect(setting).toBeHidden();
      expect((await client.admin.getPersona(persona.id)).models).toEqual([
        { model_id: deps.model.id },
        { model_id: backupModel.id },
      ]);

      await page.goto("/admin/providers/chains");
      await card.getByRole("button", { name: `Delete ${chainName}` }).click();
      await page.getByRole("dialog").getByRole("button", { name: "Delete" }).click();
      await expect(card).toBeHidden();
      expect((await client.admin.listModelChains()).some((c) => c.id === chainId)).toBe(false);
      chainId = undefined;
    } finally {
      if (deps) await client.admin.deletePersona(deps.persona.id).catch(() => {});
      if (chainId) await client.admin.deleteModelChain(chainId).catch(() => {});
      for (const id of modelIds) {
        if (deps) await client.admin.deleteModel(deps.provider.id, id).catch(() => {});
      }
      await deps?.cleanup();
    }
  });

  test("Admin → Models: the guard tab saves a list", async ({ page }) => {
    const client = adminApiClient();
    let deps: Awaited<ReturnType<typeof seedMinimalSkillDependencies>> | undefined;
    let backupId: string | undefined;
    const before = await client.admin.getSystemConfig();
    try {
      deps = await seedMinimalSkillDependencies(client);
      const stamp = Date.now();
      const backup = await client.admin.createModel(deps.provider.id, {
        model_identifier: `e2e-model-lists-guard-backup-${stamp}`,
        display_name: `E2E model-lists Guard Backup ${stamp}`,
      });
      backupId = backup.id;

      await loginAsDevAdmin(page);
      await page.goto("/admin/models?tab=guard");
      const guard = page.getByRole("group", {
        name: "Guard Model (Chat Policy) setting",
        exact: true,
      });
      // Replace whatever the guard had with exactly two entries.
      const remove = guard.getByRole("button", { name: /^Remove / });
      while ((await remove.count()) > 0) await remove.first().click();
      await guard.getByRole("button", { name: "Add model or chain" }).click();
      await guard
        .getByLabel("Entry 1 model", { exact: true })
        .selectOption({ label: `${deps.provider.name} / ${deps.model.display_name}` });
      await guard.getByRole("button", { name: "Add model or chain" }).click();
      await guard
        .getByLabel("Entry 2 model", { exact: true })
        .selectOption({ label: `${deps.provider.name} / ${backup.display_name}` });
      await page.getByRole("button", { name: "Save" }).click();
      // Saved: the sticky bar's Save is disabled again (nothing dirty).
      await expect(page.getByRole("button", { name: "Save" })).toBeDisabled();

      await page.reload();
      await expect(guard.getByLabel("Entry 1 model", { exact: true })).toHaveValue(deps.model.id);
      await expect(guard.getByLabel("Entry 2 model", { exact: true })).toHaveValue(backup.id);
      const saved = await client.admin.getSystemConfig();
      expect(saved.guard_models).toEqual([{ model_id: deps.model.id }, { model_id: backup.id }]);
    } finally {
      // Put the guard back as it was (the e2e models are deleted below, and a
      // list that holds a model blocks its delete).
      await client.admin.patchSystemConfig({ guard_models: before.guard_models }).catch(() => {});
      if (deps && backupId)
        await client.admin.deleteModel(deps.provider.id, backupId).catch(() => {});
      await deps?.cleanup();
    }
  });
});
