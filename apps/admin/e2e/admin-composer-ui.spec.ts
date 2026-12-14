import { expect, test } from "@playwright/test";
import { adminApiClient, seedMinimalSkillDependencies } from "./fixtures/adminApi";
import { loginAsDevAdmin } from "./fixtures/login";

/**
 * (frontend) — the admin blueprint composer UI, driven
 * end to end through the real browser: create -> compose (Board picker
 * wires trigger -> action -> delivery) -> Validate -> Save -> Publish ->
 * the blueprint appears on the EMPLOYEE-facing `GET /api/automations/
 * blueprints` surface. Complements `blueprints-api.spec.ts` (REST-only,
 * predates this UI) by proving the same lifecycle through the actual
 * composer a real admin clicks through, not just the API it calls.
 *
 * An employee (the dev admin here) sees a published blueprint
 * only through a persona they are connected to that offers it — step 6
 * attaches it to a fresh persona and connects the dev admin first.
 *
 * Naming convention: `E2E ` prefix on every seeded block/blueprint display
 * name (globalTeardown sweep relies on it). Cleanup runs in a `finally`,
 * seeded from inside the `try`.
 */

const BACKEND_URL = process.env.E2E_BACKEND_URL ?? "http://localhost:8000";

test.describe("admin composer UI end to end: create -> compose -> validate -> publish -> visible to employees", () => {
  test("a real admin composes and publishes a blueprint through the UI; it then appears on the employee blueprint listing", async ({
    page,
  }) => {
    const client = adminApiClient();
    const blueprintName = `E2E admin-composer-ui UI Blueprint ${Date.now()}`;
    const triggerName = `E2E admin-composer-ui UI Scheduled Trigger ${Date.now()}`;
    const actionName = `E2E admin-composer-ui UI AI Step ${Date.now()}`;
    const deliveryName = `E2E admin-composer-ui UI Chat Delivery ${Date.now()}`;

    let triggerBlockId: string | undefined;
    let actionBlockId: string | undefined;
    let deliveryBlockId: string | undefined;
    let createdBlueprintId: string | undefined;
    let deps: Awaited<ReturnType<typeof seedMinimalSkillDependencies>> | undefined;

    try {
      // --- Seed the three blocks the composer's picker will offer --------
      const triggerBlock = await client.admin.createAutomationBlock({
        kind: "trigger",
        subtype: "scheduled",
        display_name: triggerName,
        // Mirrors the real seeded "Scheduled Trigger" block's own schema —
        // needed so the step config panel actually renders a `cron`
        // field to fill in below; the graph validator refuses a scheduled
        // trigger with neither `cron` nor `interval_seconds` set,
        // regardless of what the schema exposes.
        parameter_schema: {
          type: "object",
          properties: {
            cron: {
              type: "string",
              description: '5-field cron expression, e.g. "0 9 * * *".',
            },
          },
        },
      });
      triggerBlockId = triggerBlock.id;

      const actionBlock = await client.admin.createAutomationBlock({
        kind: "action",
        subtype: "ai_step",
        display_name: actionName,
        config: { prompt_template: "Say hello." },
        source: "free_prompt",
      });
      actionBlockId = actionBlock.id;

      const deliveryBlock = await client.admin.createAutomationBlock({
        kind: "delivery",
        subtype: "chat",
        display_name: deliveryName,
      });
      deliveryBlockId = deliveryBlock.id;

      // --- 1. Create shell -> composer, through the real UI --------------
      await loginAsDevAdmin(page);
      await page.goto("/admin/automations/workflows");

      await page.getByRole("button", { name: "New blueprint" }).click();
      // Regression fix: this used to wait for the URL to
      // match `/\/admin\/automations\/workflows\/[^/]+$/` and read the id
      // off `page.url()` — but the `/admin/automations/workflows/new`
      // route (replacing `NewBlueprintModal`) ALSO matches that pattern
      // ("new" satisfies `[^/]+`), so `waitForURL` resolved against the
      // create-shell page itself, before Create was even clicked, and
      // `createdBlueprintId` came back as the literal string "new" — a
      // real regression (measured: 3/3 red on this branch, 3/3 green on
      // master, where that route never existed). Reading the id straight
      // off the real POST response sidesteps the URL-matching ambiguity
      // entirely, rather than tightening the regex to a UUID shape (which
      // would still be one incidental route-name collision away from the
      // same failure mode).
      await page.getByPlaceholder("Daily Digest").fill(blueprintName);
      const [createResponse] = await Promise.all([
        page.waitForResponse(
          (res) =>
            res.url().includes("/api/admin/automation-blueprints") &&
            res.request().method() === "POST"
        ),
        page.getByRole("button", { name: "Create" }).click(),
      ]);
      const created = (await createResponse.json()) as { id: string };
      createdBlueprintId = created.id;
      await page.waitForURL(new RegExp(`/admin/automations/workflows/${createdBlueprintId}$`));
      await expect(page.getByText(blueprintName)).toBeVisible();
      await expect(page.getByText("DRAFT")).toBeVisible();

      // --- 2. Compose: wire trigger -> action -> delivery via the picker -
      await page.getByRole("button", { name: "+ Trigger" }).click();
      // The picker is scoped to the type of the "+" that opened it.
      await expect(page.getByText("ADD A TRIGGER")).toBeVisible();
      await expect(page.getByText(actionName)).toHaveCount(0);
      await page.getByText(triggerName).click();

      // Select the just-inserted trigger card and fill its schedule — the
      // graph validator refuses a scheduled trigger with no cron/
      // interval_seconds set (a real business rule, not the JSON schema).
      await page.getByRole("button", { name: new RegExp(triggerName) }).click();
      // The schedule editor — Weekly, weekdays, 09:00, in
      // an explicit zone; the backend's own summary is what it shows.
      await page.getByLabel("Repeat", { exact: true }).selectOption("weekly");
      await page.getByRole("button", { name: "Weekdays" }).click();
      await page.getByLabel("Time", { exact: true }).fill("09:00");
      await page.getByLabel("Timezone").fill("Europe/Berlin");
      await expect(page.getByTestId("schedule-preview-summary")).toHaveText(
        "Weekdays at 09:00 (Europe/Berlin)"
      );
      await expect(page.getByTestId("schedule-preview-runs").locator("li")).toHaveCount(3);
      // Deselect (Escape) so the picker's own click-away/anchor logic sees
      // no stale selection before the next insertion.
      await page.keyboard.press("Escape");

      await page.getByRole("button", { name: "+ Step" }).click();
      await page.getByText(actionName).click();

      await page.getByRole("button", { name: "+ Delivery" }).click();
      await page.getByText(deliveryName).click();

      await expect(page.getByText("3 steps · 1 trigger · 1 delivery")).toBeVisible();

      // --- 3. Validate — a clean graph shows the "no issues" confirmation
      await page.getByRole("button", { name: "Validate" }).click();
      await expect(page.getByText("Validated — no issues found.")).toBeVisible({ timeout: 10000 });

      // --- 4. Save --------------------------------------------------------
      const saveButton = page.getByRole("button", { name: "Save" });
      await expect(saveButton).toBeEnabled();
      await saveButton.click();
      await expect(page.getByRole("button", { name: "Saving…" })).toHaveCount(0, {
        timeout: 10000,
      });
      // A successful save clears dirty — the toolbar's Save button
      // disables again (nothing left to save).
      await expect(saveButton).toBeDisabled();

      // --- 5. Back to the list, publish ------------------------------------
      await page.getByRole("button", { name: "Automations", exact: true }).click();
      await page.waitForURL(/\/admin\/automations\/workflows$/);
      await expect(page.getByText(blueprintName)).toBeVisible();
      // `exact: true`, a regression fix: a bare
      // `getByText("Unpublished"/"Published")` is Playwright's default
      // case-insensitive SUBSTRING match, and "published" is a substring
      // of "unpublished" — so `getByText("Published")` was vacuously true
      // regardless of which pill was actually showing (measured: it
      // stayed green with the click removed entirely). Both sides now
      // match the Pill's own exact text content.
      await expect(page.getByText("Unpublished", { exact: true })).toBeVisible();

      // The row menu's Edit opens the same composer as the name does.
      await page.getByRole("button", { name: `Actions for ${blueprintName}` }).click();
      await page.getByRole("menuitem", { name: "Edit" }).click();
      await page.waitForURL(new RegExp(`/admin/automations/workflows/${createdBlueprintId}$`));
      await page.goBack();
      await page.waitForURL(/\/admin\/automations\/workflows$/);
      await expect(page.getByText(blueprintName)).toBeVisible();

      await page.getByRole("button", { name: "Publish" }).click();
      await expect(page.getByText("Published", { exact: true })).toBeVisible({ timeout: 10000 });

      // --- 6. Assert through the API too: once a persona the dev admin is
      // connected to offers it, the employee-facing listing
      // carries this blueprint, published, with the graph just composed.
      deps = await seedMinimalSkillDependencies(client);
      await client.admin.attachAutomationToPersona(deps.persona.id, createdBlueprintId as string);
      await client.admin.connectUserPersona((await client.getMe()).id, deps.persona.id);
      const listResp = await fetch(`${BACKEND_URL}/api/automations/blueprints`, {
        headers: { Authorization: "Bearer dev" },
      });
      expect(listResp.status).toBe(200);
      const listed = (await listResp.json()) as Array<{
        id: string;
        display_name: string;
        published: boolean;
      }>;
      const row = listed.find((b) => b.id === createdBlueprintId);
      expect(row, "the published blueprint must be visible on the employee listing").toBeTruthy();
      expect(row?.display_name).toBe(blueprintName);
      expect(row?.published).toBe(true);

      const detail = await client.admin.getBlueprint(createdBlueprintId as string);
      expect(detail.steps).toHaveLength(3);
      expect(detail.edges).toHaveLength(2);
      const triggerStep = detail.steps?.find((st) => st.role === "trigger");
      expect(triggerStep?.params).toMatchObject({ cron: "0 9 * * 1-5", timezone: "Europe/Berlin" });
    } finally {
      if (createdBlueprintId) {
        await client.admin.deleteBlueprint(createdBlueprintId).catch(() => {});
      }
      if (deliveryBlockId)
        await client.admin.deleteAutomationBlock(deliveryBlockId).catch(() => {});
      if (actionBlockId) await client.admin.deleteAutomationBlock(actionBlockId).catch(() => {});
      if (triggerBlockId) await client.admin.deleteAutomationBlock(triggerBlockId).catch(() => {});
      await deps?.cleanup();
    }
  });
});
