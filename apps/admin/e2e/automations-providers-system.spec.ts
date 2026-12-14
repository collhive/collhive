import { expect, test } from "@playwright/test";
import { adminApiClient, seedMinimalSkillDependencies } from "./fixtures/adminApi";
import { seedAuditToolCallEvent } from "./fixtures/db";
import { loginAsDevAdmin } from "./fixtures/login";

/**
 * Automations (Blocks/Skills/Workflows), Providers/Models,
 * System, Audit, Branding without form modals: the new route pages
 * (`/admin/automations/blocks/new`, `/admin/automations/blocks/{id}/edit`,
 * `/admin/automations/workflows/new`, `/admin/providers/new`) and the
 * inline bands/editors that replaced `BlockForm`'s old rail panel,
 * `NewBlueprintModal`,
 * `AddProviderModal`/`AddEditModelModal`, and `AuthSourcesModal`, through
 * the real backend + real admin portal (not mocked fetch — see
 * docs/claude-roles/CLAUDE-CODER.md's "e2e (admin portal)"). Mirrors
 * `users-access.spec.ts`'s own shape/conventions.
 */

test.describe("Blocks: create/edit are routes, delete is a ConfirmModal", () => {
  test("New block -> /admin/automations/blocks/new creates a block; the list row opens it for edit; delete confirms via dialog", async ({
    page,
  }) => {
    const client = adminApiClient();
    const blockName = `E2E Automations Block ${Date.now()}`;
    let blockId: string | null = null;

    try {
      await loginAsDevAdmin(page);
      await page.goto("/admin/automations/blocks");

      await page.getByRole("button", { name: "New block" }).click();
      await expect(page).toHaveURL(/\/admin\/automations\/blocks\/new$/);
      await expect(page.getByRole("dialog")).toHaveCount(0);

      await page.getByLabel(/Display Name/i).fill(blockName);
      await page.getByText("Free prompt").click();
      await page.getByRole("button", { name: "Save block" }).click();

      await expect(page).toHaveURL(/\/admin\/automations\/blocks\/[^/]+\/edit$/);
      blockId = page.url().split("/").slice(-2, -1)[0];
      await expect(page.getByRole("heading", { name: blockName })).toBeVisible();

      // Back on the list, the row opens the SAME edit route. Cancel here
      // navigates away (`goToList()`) rather than reverting a draft, so it
      // stays enabled even on a completely untouched page (`StickySaveBar`'s
      // `cancelAlwaysEnabled`) — no edit needed first.
      await page.getByRole("button", { name: "Cancel" }).click();
      await expect(page).toHaveURL(/\/admin\/automations\/blocks$/);
      await page.getByText(blockName).click();
      await expect(page).toHaveURL(new RegExp(`/admin/automations/blocks/${blockId}/edit$`));

      // Delete — a real ConfirmModal, not a bare confirm().
      await page.getByRole("button", { name: /^Delete$/i }).click();
      const dialog = page.getByRole("dialog");
      await expect(dialog).toBeVisible();
      await expect(dialog.getByText(blockName)).toBeVisible();
      await dialog.getByRole("button", { name: "Delete" }).click();

      await expect(page).toHaveURL(/\/admin\/automations\/blocks$/);
      await expect(page.getByText(blockName)).toHaveCount(0);
      blockId = null; // already deleted through the UI
    } finally {
      if (blockId) await client.admin.deleteAutomationBlock(blockId).catch(() => {});
    }
  });
});

// The "Skills: group create/edit are InlineEditorBands" case
// went with skill groups; the group-less Skills
// page is covered by skills-personas.spec.ts.

test.describe("Providers: create is a route, rotate key is a guarded inline Change, models are an InlineEditorBand", () => {
  test("New provider -> /admin/providers/new; Change rotates the key inline; Add model opens a band above the table", async ({
    page,
  }) => {
    const client = adminApiClient();
    const providerName = `e2e-automations-provider-${Date.now()}`;
    let providerId: string | null = null;

    try {
      await loginAsDevAdmin(page);
      await page.goto("/admin/providers");

      await page.locator('[data-agent-id="btn-add-provider"]').click();
      await expect(page).toHaveURL(/\/admin\/providers\/new$/);
      await expect(page.getByRole("dialog")).toHaveCount(0);

      await page.getByLabel("Name", { exact: true }).fill(providerName);
      await page.getByLabel("Base URL").fill("https://example.invalid/v1");
      await page.getByLabel("API Key", { exact: true }).fill("e2e-fake-key-not-real");
      await page.getByRole("button", { name: "Add Provider" }).click();

      await expect(page).toHaveURL(/\/admin\/providers$/);
      // Scoped to the provider CARD specifically (`div[role="button"]`),
      // not a bare `getByText`: the
      // Providers page auto-selects `list[0]` on every load (`page.tsx`'s
      // own `load()`), and on a fresh database this new provider IS
      // `list[0]`, so its name renders TWICE at once — once on the list
      // card, once on the now-auto-shown detail pane's own `<h2>` — the
      // instant the list finishes loading, with no click needed. A bare
      // `getByText(providerName)` is ambiguous between the two (measured
      // live: "strict mode violation ... resolved to 2 elements").
      const card = page.locator('div[role="button"]').filter({ hasText: providerName });
      await expect(card).toBeVisible();
      await card.click();

      // Rotate key — a guarded inline Change, not window.prompt. Scoped to
      // the InlinePanel's own region — the page ALSO has an unrelated
      // "Save" button next to the Model Discovery URL field.
      await page.locator('[data-agent-id="btn-rotate-key"]').click();
      await expect(page.getByRole("dialog")).toHaveCount(0);
      const keyPanel = page.getByRole("region", { name: "Change API key" });
      await keyPanel.getByLabel("New key").fill("e2e-rotated-key-not-real");
      await keyPanel.getByRole("button", { name: "Save" }).click();
      await expect(page.getByText("Change API key")).toHaveCount(0);
      // saveKey calls
      // closeChangeKey from an async continuation after `await` -- a
      // setTimeout(0)-based focus restore raced React's real commit
      // timing in Chromium and landed on <body> (a unit test alone
      // didn't catch it, since RTL's act() flushes synchronously). This
      // guards the real browser ordering the unit test can't.
      await expect(page.locator('[data-agent-id="btn-rotate-key"]')).toBeFocused();

      // Add model — an InlineEditorBand above the table. Scoped to the
      // band's own "Inline editor" region for the identical reason.
      await page.getByRole("button", { name: "Add model" }).click();
      await expect(page.getByRole("dialog")).toHaveCount(0);
      const addModelBand = page.getByRole("region", { name: "Inline editor" });
      const modelId = `e2e-automations-model-${Date.now()}`;
      await addModelBand.getByLabel("Model Identifier").fill(modelId);
      await addModelBand.getByLabel("Display Name").fill("E2E Automations Model");
      await addModelBand.getByRole("button", { name: "Save" }).click();
      await expect(page.getByText("E2E Automations Model")).toBeVisible();

      const providers = await client.admin.listProviders();
      providerId = providers.find((p) => p.name === providerName)?.id ?? null;
    } finally {
      if (providerId) await client.admin.deleteProvider(providerId).catch(() => {});
    }
  });

  // The kind — not the name — picks the SDK. Created through the
  // real create page with a kind the name would never have selected, it
  // prefills the SDK's default Base URL, is stored, and reads back on the
  // card and in the Provider block after a full reload.
  test("the Kind select creates a provider of a non-default kind; the card shows its label", async ({
    page,
  }) => {
    const client = adminApiClient();
    const providerName = `e2e-automations-providers-system-provider-${Date.now()}`;
    let providerId: string | null = null;

    try {
      await loginAsDevAdmin(page);
      await page.goto("/admin/providers/new");

      const kind = page.getByLabel("Kind", { exact: true });
      await expect(kind.locator("option", { hasText: "Mistral AI" })).toHaveCount(1);
      await page.getByLabel("Name", { exact: true }).fill(providerName);
      // The name pre-selects the generic kind (no default Base URL).
      await expect(kind).toHaveValue("openai_compatible");
      await expect(page.getByLabel("Base URL")).toHaveValue("");
      await kind.selectOption({ label: "Mistral AI" });
      // Prefilled from the SDK's own default (GET /api/admin/providers/kinds).
      await expect(page.getByLabel("Base URL")).toHaveValue("https://api.mistral.ai");
      await expect(page.getByLabel("Org ID (optional)")).toHaveCount(0);
      await page.getByLabel("API Key", { exact: true }).fill("e2e-fake-key-not-real");
      await page.getByRole("button", { name: "Add Provider" }).click();
      await expect(page).toHaveURL(/\/admin\/providers$/);

      const stored = (await client.admin.listProviders()).find((p) => p.name === providerName);
      providerId = stored?.id ?? null;
      expect(stored?.kind).toBe("mistral");
      expect(stored?.base_url).toBe("https://api.mistral.ai");

      await page.reload();
      // Scoped to the card — see the first providers case for why.
      const card = page.locator('div[role="button"]').filter({ hasText: providerName });
      await expect(card.locator('[data-agent-id="provider-card-kind"]')).toHaveText("Mistral AI");
      await card.click();
      await expect(page.getByRole("heading", { name: providerName })).toBeVisible();
      await expect(page.locator('[data-agent-id="provider-kind-select"]')).toHaveValue("mistral");
      await expect(page.getByPlaceholder("https://api.mistral.ai/v1/models")).toBeVisible();
    } finally {
      if (providerId) await client.admin.deleteProvider(providerId).catch(() => {});
    }
  });

  // Name / Base URL / Org ID are editable after creation, in
  // the detail's inline "Provider" block (no dialog) — here the Base URL,
  // saved through the real PATCH and read back after a full reload.
  test("the Provider block edits the Base URL inline; it survives a reload", async ({ page }) => {
    const client = adminApiClient();
    const providerName = `e2e-automations-providers-system-provider-${Date.now()}`;
    let providerId: string | null = null;

    try {
      const provider = await client.admin.createProvider({
        name: providerName,
        kind: "openai_compatible",
        base_url: "https://example.invalid/v1",
        api_key: "e2e-fake-key-not-real",
      });
      providerId = provider.id;

      await loginAsDevAdmin(page);
      await page.goto("/admin/providers");
      // Scoped to the card — see the case above for why a bare getByText is ambiguous.
      await page.locator('div[role="button"]').filter({ hasText: providerName }).click();
      await expect(page.getByRole("heading", { name: providerName })).toBeVisible();

      const baseUrl = page.locator('[data-agent-id="provider-base-url-input"]');
      const save = page.locator('[data-agent-id="btn-save-provider-details"]');
      await expect(baseUrl).toHaveValue("https://example.invalid/v1");
      await expect(save).toBeDisabled();

      await baseUrl.fill("https://edited.example.invalid/v1");
      await save.click();
      await expect(page.getByRole("dialog")).toHaveCount(0);
      await expect(page.locator('[data-agent-id="provider-details-test-hint"]')).toBeVisible();
      await expect(save).toBeDisabled();

      await page.reload();
      await page.locator('div[role="button"]').filter({ hasText: providerName }).click();
      await expect(page.getByRole("heading", { name: providerName })).toBeVisible();
      await expect(baseUrl).toHaveValue("https://edited.example.invalid/v1");
      // The backend's default discovery URL for an OpenAI-compatible provider
      // (its Base URL carries /v1): {base}/models, not {base}/v1/models.
      await expect(page.getByPlaceholder("https://edited.example.invalid/v1/models")).toBeVisible();
    } finally {
      if (providerId) await client.admin.deleteProvider(providerId).catch(() => {});
    }
  });
});

test.describe("a model's retry settings save from the edit band", () => {
  test("the Retries tab: a changed count and a fixed wait save and show in the list", async ({
    page,
  }) => {
    const client = adminApiClient();
    const providerName = `e2e-automations-providers-system-provider-${Date.now()}`;
    let providerId: string | null = null;

    try {
      const provider = await client.admin.createProvider({
        name: providerName,
        kind: "openai_compatible",
        base_url: "https://example.invalid/v1",
        api_key: "e2e-fake-key-not-real",
      });
      providerId = provider.id;
      const model = await client.admin.createModel(provider.id, {
        model_identifier: `e2e-automations-providers-system-model-${Date.now()}`,
        display_name: "E2E automations-providers-system Model",
      });
      // The create defaults: 3 retries, exponential backoff.
      expect(model.max_retries).toBe(3);
      expect(model.retry_wait_strategy).toBe("exponential_jitter");

      await loginAsDevAdmin(page);
      await page.goto("/admin/providers");
      await page.locator('div[role="button"]').filter({ hasText: providerName }).click();
      await expect(page.getByRole("heading", { name: providerName })).toBeVisible();
      const row = page
        .getByRole("row")
        .filter({ hasText: "E2E automations-providers-system Model" });
      await expect(row.getByText("3 retries")).toBeVisible();

      await page
        .getByRole("button", { name: "Actions for E2E automations-providers-system Model" })
        .click();
      await page.getByRole("menuitem", { name: "Edit" }).click();
      const band = page.getByRole("region", { name: "Inline editor" });
      // The band opens on General; the retries are on their own tab.
      await expect(band.getByRole("tab", { name: "General" })).toHaveAttribute(
        "aria-selected",
        "true"
      );
      await band.getByRole("tab", { name: "Retries" }).click();

      await band.getByLabel("Retries before moving on").fill("21");
      await expect(band.getByText("Enter a whole number from 0 to 20.")).toBeVisible();
      await expect(band.getByRole("button", { name: "Save" })).toBeDisabled();
      await band.getByLabel("Retries before moving on").fill("7");
      await expect(band.getByLabel("Fixed wait (seconds)")).toBeDisabled();
      await band.getByRole("radio", { name: "Fixed" }).check();
      await band.getByLabel("Fixed wait (seconds)").fill("30");
      await band.getByRole("button", { name: "Save" }).click();
      await expect(band).toHaveCount(0);
      await expect(row.getByText("7 retries")).toBeVisible();

      const saved = (await client.admin.listModels(provider.id)).find((m) => m.id === model.id);
      expect(saved?.max_retries).toBe(7);
      expect(saved?.retry_wait_strategy).toBe("fixed");
      expect(saved?.retry_fixed_wait_seconds).toBe(30);
      // Untouched settings keep their defaults.
      expect(saved?.honor_retry_after).toBe(true);
      expect(saved?.retry_after_max_seconds).toBe(120);
    } finally {
      if (providerId) await client.admin.deleteProvider(providerId).catch(() => {});
    }
  });
});

test.describe("System: auth-sources Change is a guarded inline editor, not a dialog", () => {
  test("Change expands the segmented options inline; a guard-rail 409 renders inline without closing", async ({
    page,
  }) => {
    await loginAsDevAdmin(page);
    await page.goto("/admin/system");
    await page.getByRole("button", { name: "Identity & SSO" }).click();

    await page.locator('[data-agent-id="set-auth-sources-open"]').click();
    // `AuthSourcesChange` is built on the real shared `SegmentedControl`
    // primitive, wrapped in the real `InlineEditorBand` — options are targeted by role + visible label,
    // Save/Cancel scoped to the band's own "Inline editor" region (the
    // page-level StickySaveBar ALSO renders Cancel/Save buttons, disabled
    // since this tab's ordinary fields aren't dirty).
    const options = page.getByRole("radiogroup", { name: "Authentication method" });
    await expect(options).toBeVisible();
    await expect(page.getByRole("dialog")).toHaveCount(0);
    const editor = page.getByRole("region", { name: "Inline editor" });

    // Switching to SSO-only without OIDC configured trips the real backend
    // guard rail — the 409 renders inline, nothing closes.
    await options.getByRole("radio", { name: "SSO only" }).click();
    await editor.getByRole("button", { name: "Save" }).click();
    await expect(page.locator('[data-agent-id="set-auth-sources-error"]')).toBeVisible();
    await expect(options).toBeVisible();

    // Cancel leaves the setting untouched and closes the editor.
    await editor.getByRole("button", { name: "Cancel" }).click();
    await expect(options).toHaveCount(0);
  });
});

test.describe("Branding/Models: StickySaveBar, not a header button", () => {
  test("Branding: Save is disabled until dirty, and there is exactly one Save button on the page", async ({
    page,
  }) => {
    await loginAsDevAdmin(page);
    await page.goto("/admin/branding");

    const saveButton = page.getByRole("button", { name: "Save", exact: true });
    await expect(saveButton).toHaveCount(1);
    await expect(saveButton).toBeDisabled();

    const nameField = page.getByLabel("Tenant Name");
    const original = await nameField.inputValue();
    await nameField.fill(`${original} (e2e)`);
    await expect(saveButton).toBeEnabled();

    await page.getByRole("button", { name: "Cancel", exact: true }).click();
    await expect(nameField).toHaveValue(original);
    await expect(saveButton).toBeDisabled();
  });
});

test.describe("Audit: the tool-calls table is a DataTable with an InlinePanel expand", () => {
  test("clicking a row expands its Event Details panel via InlinePanel, and Close collapses it", async ({
    page,
  }) => {
    const event = await seedAuditToolCallEvent();
    try {
      await loginAsDevAdmin(page);
      await page.goto("/admin/audit");
      const table = page.getByRole("table", { name: "Employee tool calls" });
      await expect(table).toBeVisible();

      const row = table.locator("tbody tr", { hasText: event.skillName });
      await expect(row).toBeVisible();
      await expect(page.getByText("Event Details")).toHaveCount(0);

      await row.getByRole("button").first().click();
      const panel = page.getByRole("region", { name: "Event Details" });
      await expect(panel).toBeVisible();
      await expect(panel.getByText(event.skillName, { exact: true })).toBeVisible();

      await panel.getByRole("button", { name: "Close" }).click();
      await expect(page.getByText("Event Details")).toHaveCount(0);
    } finally {
      await event.cleanup();
    }
  });
});

test.describe("keyboard-only: delete a block via the kebab RowMenu", () => {
  test("Tab to the kebab, open with the keyboard, activate Delete, and confirm — no mouse", async ({
    page,
  }) => {
    const client = adminApiClient();
    const deps = await seedMinimalSkillDependencies(client);
    const blockName = `E2E Automations Keyboard Block ${Date.now()}`;
    const block = await client.admin.createAutomationBlock({
      kind: "trigger",
      subtype: "scheduled",
      display_name: blockName,
    });

    try {
      await loginAsDevAdmin(page);
      await page.goto("/admin/automations/blocks");
      const row = page.locator(`[data-agent-id="${block.id}"]`);
      await expect(row).toBeVisible();

      const kebab = page.getByRole("button", { name: `Actions for ${blockName}` });
      await kebab.focus();
      await page.keyboard.press("Enter");
      const deleteItem = page.getByRole("menuitem", { name: "Delete" });
      await expect(deleteItem).toBeFocused();
      await page.keyboard.press("Enter");

      const dialog = page.getByRole("dialog");
      await expect(dialog).toBeVisible();
      // Confirm via Enter on the focused Delete button, not a mouse click.
      await page.keyboard.press("Tab");
      await expect(dialog.getByRole("button", { name: "Delete" })).toBeFocused();
      await page.keyboard.press("Enter");

      await expect(page.getByText(blockName)).toHaveCount(0);
    } finally {
      await client.admin.deleteAutomationBlock(block.id).catch(() => {});
      await deps.cleanup();
    }
  });
});
