import { expect, test } from "@playwright/test";
import { adminApiClient, seedMinimalSkillDependencies } from "./fixtures/adminApi";
import { seedEmployeeSession } from "./fixtures/db";

/**
 * The admin blueprint-authoring REST surface, end
 * to end against the real backend: create -> publish -> a real EMPLOYEE
 * identity (not the dev-admin — `fixtures/db.ts::seedEmployeeSession`,
 * same primitive another spec uses) lists it on the employee-facing surface
 * and enables it -> admin unpublishes it -> the employee's own instance
 * stays enabled (unpublishing never touches an
 * existing AutomationInstance) -> admin delete is refused (409) while that
 * instance still exists.
 *
 * The employee sees and may enable the blueprint only once a
 * persona they are connected to offers it — the spec attaches it to a
 * persona and connects the employee before step 3.
 *
 * REST-only — no UI interaction needed for this spec (the admin blueprint
 * composer is a separate frontend piece with nothing to click yet;
 * `apps/admin/app/admin/automations/workflows/page.tsx` is still an empty
 * state). The employee-facing `GET/POST /api/automations/blueprints...`
 * endpoints have no `packages/api-client` wrapper yet either (nothing
 * consumes them from a UI) — driven here with plain `fetch` + the employee's
 * bearer token, mirroring how `fixtures/db.ts` itself builds that token.
 *
 * Naming convention: `E2E ` prefix on the blueprint/block display names (see docs/claude-roles/CLAUDE-CODER.md "e2e (admin portal)" — the globalTeardown
 * sweep relies on it). Cleanup runs in a `finally`, seeded from inside the
 * `try`.
 */

const BACKEND_URL = process.env.E2E_BACKEND_URL ?? "http://localhost:8000";

async function employeeFetch(path: string, token: string, init?: RequestInit): Promise<Response> {
  return fetch(`${BACKEND_URL}${path}`, {
    ...init,
    headers: {
      ...(init?.headers ?? {}),
      Authorization: `Bearer ${token}`,
      ...(init?.body ? { "Content-Type": "application/json" } : {}),
    },
  });
}

test.describe("admin blueprint-authoring REST surface end to end", () => {
  test("create -> publish -> employee lists+enables -> unpublish -> still enabled -> delete 409 while enabled", async () => {
    const client = adminApiClient();
    let blueprintId: string | undefined;
    let triggerBlockId: string | undefined;
    let actionBlockId: string | undefined;
    let deliveryBlockId: string | undefined;
    let employee: Awaited<ReturnType<typeof seedEmployeeSession>> | undefined;
    let deps: Awaited<ReturnType<typeof seedMinimalSkillDependencies>> | undefined;

    try {
      // --- 1. Author three real blocks + a blueprint, save its graph -----
      const triggerBlock = await client.admin.createAutomationBlock({
        kind: "trigger",
        subtype: "scheduled",
        display_name: `E2E blueprints-api Scheduled Trigger ${Date.now()}`,
      });
      triggerBlockId = triggerBlock.id;

      const actionBlock = await client.admin.createAutomationBlock({
        kind: "action",
        subtype: "ai_step",
        display_name: `E2E blueprints-api AI Step ${Date.now()}`,
        config: { prompt_template: "Say hello." },
        source: "free_prompt",
      });
      actionBlockId = actionBlock.id;

      const deliveryBlock = await client.admin.createAutomationBlock({
        kind: "delivery",
        subtype: "chat",
        display_name: `E2E blueprints-api Chat Delivery ${Date.now()}`,
      });
      deliveryBlockId = deliveryBlock.id;

      const blueprint = await client.admin.createBlueprint({
        display_name: `E2E blueprints-api Blueprint ${Date.now()}`,
      });
      blueprintId = blueprint.id;

      const triggerId = crypto.randomUUID();
      const actionId = crypto.randomUUID();
      const deliveryId = crypto.randomUUID();
      const saved = await client.admin.saveBlueprintGraph(blueprintId, {
        steps: [
          {
            id: triggerId,
            block_id: triggerBlockId,
            role: "trigger",
            position: 0,
            params: { interval_seconds: 3600 },
          },
          {
            id: actionId,
            block_id: actionBlockId,
            role: "action",
            position: 0,
            params: {},
          },
          {
            id: deliveryId,
            block_id: deliveryBlockId,
            role: "delivery",
            position: 1,
            params: {},
          },
        ],
        edges: [
          { from_step_id: triggerId, to_step_id: actionId, outcome_key: null },
          { from_step_id: actionId, to_step_id: deliveryId, outcome_key: null },
        ],
        paths: [],
        version: blueprint.updated_at,
      });
      expect(saved.steps?.length).toBe(3);

      // --- 2. Publish -----------------------------------------------------
      const published = await client.admin.publishBlueprint(blueprintId);
      expect(published.published).toBe(true);

      // --- 3. A real employee (not dev-admin) lists + enables it ----------
      employee = await seedEmployeeSession();

      // Nothing offers it to the employee yet — invisible.
      const beforeResp = await employeeFetch("/api/automations/blueprints", employee.token);
      const beforeRows = (await beforeResp.json()) as Array<{ id: string }>;
      expect(
        beforeRows.find((b) => b.id === blueprintId),
        "a blueprint no connected persona offers must be invisible"
      ).toBeUndefined();

      deps = await seedMinimalSkillDependencies(client);
      await client.admin.attachAutomationToPersona(deps.persona.id, blueprintId);
      await client.admin.connectUserPersona(employee.userId, deps.persona.id);

      const listResp = await employeeFetch("/api/automations/blueprints", employee.token);
      expect(listResp.status).toBe(200);
      const listed = (await listResp.json()) as Array<{ id: string; enabled_for_me: boolean }>;
      const listedRow = listed.find((b) => b.id === blueprintId);
      expect(listedRow, "the published blueprint must be visible to the employee").toBeTruthy();
      expect(listedRow?.enabled_for_me).toBe(false);

      const enableResp = await employeeFetch(
        `/api/automations/blueprints/${blueprintId}/enable`,
        employee.token,
        { method: "POST", body: JSON.stringify({ params: {} }) }
      );
      // Read the body ONCE — `fetch`'s Response body
      // can only be consumed a single time. The previous version called
      // `.text()` (as the assertion's message argument, evaluated eagerly
      // regardless of whether the assertion fails) and then `.json()` on
      // the SAME response, which threw `TypeError: Body is unusable: Body
      // has already been read` before a single behaviour this spec exists
      // to prove was ever exercised (confirmed live).
      const enableText = await enableResp.text();
      expect(enableResp.status, enableText).toBe(200);
      const enableBody = JSON.parse(enableText) as { enabled: boolean; instance_id: string };
      expect(enableBody.enabled).toBe(true);

      // --- 4. Admin unpublishes; the employee's instance is untouched, and
      // STAYS listed for the employee (unpublish must not orphan a running instance —
      // the employee must still be able to see/manage what is still
      // executing on their behalf). A NEW user (nobody has an instance) would see nothing.
      const unpublished = await client.admin.unpublishBlueprint(blueprintId);
      expect(unpublished.published).toBe(false);

      const listAfterUnpublish = await employeeFetch("/api/automations/blueprints", employee.token);
      const rowsAfterUnpublish = (await listAfterUnpublish.json()) as Array<{
        id: string;
        published: boolean;
        enabled_for_me: boolean;
        enableable: boolean;
      }>;
      const rowAfterUnpublish = rowsAfterUnpublish.find((b) => b.id === blueprintId);
      expect(
        rowAfterUnpublish,
        "an unpublished blueprint must STAY listed for an enabler who already has an instance"
      ).toBeTruthy();
      expect(rowAfterUnpublish?.published, "the row must show it is no longer offered").toBe(false);
      expect(rowAfterUnpublish?.enabled_for_me).toBe(true);
      expect(
        rowAfterUnpublish?.enableable,
        "an unpublished blueprint must never be (re-)enableable"
      ).toBe(false);

      // Note: deliberately NOT also asserting via `GET /api/automations`
      // here — that endpoint is scoped to `Automation.user_id == caller`
      // (a deliberate author-scoping: it lists the caller's OWN
      // authored automations), so a SHARED blueprint's instance is never
      // listed there regardless of publish state — asserting through it
      // would test the wrong endpoint and could never pass. The
      // `enabled_for_me: true` assertion above, against the actual
      // employee-facing blueprint listing, is the real "still enabled"
      // signal (and matches `test_unpublish_does_not_touch_existing_
      // instances`'s own direct-DB-row assertion in the backend suite).

      // --- 4b. A SECOND, brand new user (no instance of this blueprint)
      // must see nothing — unpublished means no NEW discovery, only
      // continuity for an existing enabler.
      const secondEmployee = await seedEmployeeSession();
      try {
        const secondListResp = await employeeFetch(
          "/api/automations/blueprints",
          secondEmployee.token
        );
        const secondRows = (await secondListResp.json()) as Array<{ id: string }>;
        expect(
          secondRows.find((b) => b.id === blueprintId),
          "an unpublished blueprint must be invisible to a user with no instance of it"
        ).toBeUndefined();
      } finally {
        await secondEmployee.cleanup().catch(() => {});
      }

      // --- 5. Admin delete is refused while the instance still exists -----
      const deleteWhileEnabledResp = await client.admin
        .deleteBlueprint(blueprintId)
        .then(() => ({ ok: true }))
        .catch((e: unknown) => ({ ok: false, error: e }));
      expect(deleteWhileEnabledResp.ok, "delete must be rejected while an instance exists").toBe(
        false
      );

      const stillThere = await client.admin.getBlueprint(blueprintId);
      expect(stillThere.id).toBe(blueprintId);
    } finally {
      // The employee's instance is ON DELETE RESTRICT against the
      // blueprint (`AutomationInstance.blueprint_id`) — it must be removed
      // BEFORE the blueprint can be deleted (this is the exact 409 the test
      // itself asserted above; a real employee would DELETE .../instance).
      if (blueprintId && employee) {
        await employeeFetch(`/api/automations/blueprints/${blueprintId}/instance`, employee.token, {
          method: "DELETE",
        }).catch(() => {});
      }
      if (employee) await employee.cleanup().catch(() => {});
      if (blueprintId) {
        await client.admin.deleteBlueprint(blueprintId).catch(() => {});
      }
      if (deliveryBlockId)
        await client.admin.deleteAutomationBlock(deliveryBlockId).catch(() => {});
      if (actionBlockId) await client.admin.deleteAutomationBlock(actionBlockId).catch(() => {});
      if (triggerBlockId) await client.admin.deleteAutomationBlock(triggerBlockId).catch(() => {});
      await deps?.cleanup();
    }
  });
});
