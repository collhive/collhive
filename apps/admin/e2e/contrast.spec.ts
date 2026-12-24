import { expect, type Page, test } from "@playwright/test";
import {
  adminApiClient,
  seedContrastWalkFixtures,
  seedMinimalSkillDependencies,
} from "./fixtures/adminApi";
import { type ContrastFailure, collectContrastFailures } from "./fixtures/contrast";
import { psql, sqlQuote } from "./fixtures/db";
import { loginAsDevAdmin } from "./fixtures/login";

/**
 * This change's acceptance test: "both themes readable on
 * every admin page (>=4.5:1 on text), verified per page with the contrast
 * probe". Walks every admin route in both the
 * explicit dark and explicit light theme and samples EVERY visible text
 * node's computed colour against its actual composited background — the
 * same WCAG 2.2 formula `packages/brand/src/tokens.contrast.test.ts` uses
 * for the token PAIRS, run here over the real rendered DOM instead, so a
 * component that composites two otherwise-fine tokens into a bad pair (or
 * a raw literal the colour-token sweep's static lint can't see, e.g. a
 * value injected from an API response) still gets caught.
 *
 * Routes (widened from the original static
 * list — see below): the ten sidebar-nav items
 * (AdminShell.tsx's NAV_GROUPS), every OTHER static route under
 * `apps/admin/app/admin/**\/page.tsx`, AND — now that `beforeAll` below
 * seeds real entities — dynamic routes the original version of this spec
 * excluded for lack of a real id/token to visit them with:
 * `/admin/setup/{token}` (the token is the seeded user's own one-time
 * setup link — viewing that page with GET doesn't consume it; only the
 * form's own POST does) and `/admin/tools/mcp-servers/local/{id}/
 * edit` (the seeded local server's own edit route). The old dynamic
 * `/admin/personas/{id}/attach-skills` route is GONE (personas
 * migrated onto a `DataTable`+`InlinePanel` list with no
 * separate attach-skills route) — its contrast is now covered by
 * `visitPersonaPanels` below instead. The blueprint composer canvas
 * (`/admin/automations/workflows/{id}`) is walked too.
 *
 * `api-wrappers/**` and `local-mcp-servers/**` are not routes with their own URL — both render INSIDE
 * `/admin/tools/mcp-servers` (a `DataTable`+`RowMenu`+
 * `InlinePanel` page). `/admin/tools/mcp-servers/new`
 * (the "Add server" route) is sampled directly via `routes()`;
 * `visitMcpServerNewFlow` below additionally walks its three kind
 * cards (a client-side-only flow, no mutation) so Local's/API Wrapper's
 * own larger field sets get sampled too. `visitMcpServerPanels` and
 * `visitPersonaPanels` below walk the new row-level `InlinePanel`s each
 * page's rewrite added, alongside the three OTHER "dialog/panel that
 * opens without a mutation" flows (Users'
 * "+ New user", Providers' "+ Add Provider"; Access's "+ New role" went
 * with the Access page).
 */

test.describe.configure({ mode: "serial" });

const client = adminApiClient();
let deps: Awaited<ReturnType<typeof seedMinimalSkillDependencies>>;
let fixtures: Awaited<ReturnType<typeof seedContrastWalkFixtures>>;

test.beforeAll(async () => {
  deps = await seedMinimalSkillDependencies(client);
  fixtures = await seedContrastWalkFixtures(client, deps);
});

test.afterAll(async () => {
  await fixtures?.cleanup();
  await deps?.cleanup();
});

function routes(): string[] {
  const setupToken = fixtures.user.setup_link.split("/").filter(Boolean).pop();
  return [
    "/admin",
    "/admin/login",
    "/admin/personas",
    "/admin/personas/new",
    // Create pages that replaced form dialogs (`CreateUserModal`,
    // `RoleFormModal`'s create mode) — same "route, not a dialog" pattern as
    // the persona-new route just above.
    "/admin/users/new",
    // The MCP Servers "Add server" route (replaces
    // `AddServerModal`/`AddServerKindPicker`) and the local-server edit
    // route (replaces `EditLocalServerModal`) — the latter needs a real
    // seeded local server id, from `seedContrastWalkFixtures`.
    "/admin/tools/mcp-servers/new",
    `/admin/tools/mcp-servers/local/${fixtures.localServer.id}/edit`,
    "/admin/automations/blocks",
    "/admin/automations/blocks/new",
    `/admin/automations/blocks/${fixtures.block.id}/edit`,
    // A trigger/scheduled block's own
    // edit route never renders AiStepSourceFields.tsx at all (that
    // component is action/ai_step only) — visiting only the fixture
    // above meant the walk could never see its "context envelope" chip's
    // real light-theme failure. `fixtures.aiStepBlock` is
    // action/ai_step/free_prompt specifically so this route renders it.
    `/admin/automations/blocks/${fixtures.aiStepBlock.id}/edit`,
    "/admin/automations/skills",
    "/admin/automations/workflows",
    "/admin/automations/workflows/new",
    // The blueprint composer follows the admin theme (decision
    // 2026-10-21): its --color-composer-* palette has a light value, so it is
    // walked like any other route; its interactive states (armed add card,
    // block picker, dirty draft, step config panel) are in visitBlueprintComposer.
    `/admin/automations/workflows/${fixtures.blueprint.id}`,
    "/admin/tools/mcp-servers",
    // The Built-in and Environments tabs (their Input schema and
    // View tools states are in visitToolsTabPanels).
    "/admin/tools/built-in",
    "/admin/tools/environments",
    "/admin/users",
    "/admin/groups",
    "/admin/security-profiles",
    "/admin/providers",
    "/admin/providers/new",
    "/admin/models",
    "/admin/audit",
    "/admin/branding",
    "/admin/system",
    `/admin/setup/${setupToken}`,
    // The primitives gallery (`apps/admin/app/admin/
    // gallery/page.tsx`) — dev-only (always reachable in this harness,
    // since `globalSetup.ts` already asserts `dev_auth_enabled`), and
    // exactly the kind of "every state at once" surface this walk is
    // best placed to catch a bad token pairing on early.
    "/admin/gallery",
  ];
}

async function settle(page: Page) {
  await page
    .waitForSelector('[data-testid="admin-loading"]', { state: "detached" })
    .catch(() => {});
  // A fixed, generous settle rather than networkidle, since the Admin MCP
  // Assistant panel keeps a live WebSocket open on every page (never
  // "idle" in Playwright's network sense).
  await page.waitForTimeout(400);
}

async function sample(page: Page, label: string, failures: ContrastFailure[]) {
  const routeFailures = await page.evaluate(collectContrastFailures);
  for (const f of routeFailures) failures.push({ ...f, route: label });
}

/**
 * The `/admin/tools/mcp-servers/new` route's kind cards (Native and API Wrapper while local servers are parked; replaces
 * the old kind-picker/embedded-create-view flow this function
 * used to walk; api-wrappers/** is the API Wrapper's own larger form below
 * the cards, and the Local card is absent while local servers are parked). A client-side-only flow, no mutation.
 */
async function visitMcpServerNewFlow(page: Page, failures: ContrastFailure[]) {
  // Local servers are parked: once the features answer has arrived the page
  // offers Native and API Wrapper only, so there is no Local form to sample.
  const features = page.waitForResponse("**/api/admin/system/features", { timeout: 60_000 });
  await page.goto("/admin/tools/mcp-servers/new");
  await features;
  await settle(page);
  await sample(page, "/admin/tools/mcp-servers/new (Native MCP, default)", failures);

  await expect(page.locator('[data-agent-id="mcp-new-kind-wrapper"]')).toBeVisible();
  await expect(page.locator('[data-agent-id="mcp-new-kind-local"]')).toHaveCount(0);

  await page.locator('[data-agent-id="mcp-new-kind-wrapper"]').click();
  await settle(page);
  await sample(
    page,
    "/admin/tools/mcp-servers/new (API Wrapper picker — api-wrappers/**)",
    failures
  );
}

/**
 * The MCP Servers table's row-level `InlinePanel`s:
 * native's "Edit" (+ the always-visible Authentication sub-card) and
 * "Test Connection", and the wrapper row's "Edit wrapper"/"Test
 * operation"/"Refresh spec". Assumes `fixtures` (native `deps.server`,
 * `fixtures.wrapper`) are seeded. Each panel is closed again before the
 * next opens, matching the InlineEditorBand/InlinePanel convention
 * elsewhere in this file.
 */
async function openMcpRowMenu(page: Page, serverId: string) {
  await page.locator(`[data-agent-id="${serverId}"]`).getByRole("button").last().click();
}

/**
 * A stored manifest for the seeded native server, so "View
 * tools" renders a populated list — one tool per classification pill, one
 * with an input schema, and `e2e_contrast_tool` (declared by the seeded
 * shared skill, so its row carries a Used-by link). Written directly: the
 * seeded server's base URL is not a live MCP server, and a stored manifest
 * is exactly what a refresh would leave.
 */
function seedContrastManifest() {
  const manifest = {
    tools: [
      {
        name: "e2e_contrast_tool",
        description: "Read-only, declared by the contrast skill",
        inputSchema: { type: "object", properties: { q: { type: "string" } } },
        annotations: { readOnlyHint: true },
      },
      {
        name: "e2e_contrast_write",
        description: "Writes something",
        annotations: { readOnlyHint: false },
      },
      { name: "e2e_contrast_plain", description: "Carries no annotations" },
    ],
  };
  psql(
    `UPDATE mcp_servers SET capability_manifest = '${sqlQuote(JSON.stringify(manifest))}'::jsonb, ` +
      `manifest_refreshed_at = now() WHERE id = '${deps.server.id}';`
  );
}

/**
 * The blueprint composer's interactive states: an armed add
 * card with the block picker open, a dirty draft (the DRAFT label turns
 * EDITING-style text on a gold wash), the step config panel and the discard
 * confirm. Gold text must read --color-composer-accent-text in light.
 */
async function visitBlueprintComposer(page: Page, failures: ContrastFailure[]) {
  await page.goto(`/admin/automations/workflows/${fixtures.blueprint.id}`);
  await settle(page);
  await page.getByRole("button", { name: "+ Step" }).click();
  const picker = page.locator("[data-automation-block-picker]");
  await expect(picker).toBeVisible();
  await settle(page);
  await sample(page, "blueprint composer (armed add card, block picker)", failures);
  await picker.locator("button:not([disabled]):not([aria-label])").first().click();
  await settle(page);
  await sample(page, "blueprint composer (dirty draft)", failures);
  const stepPanel = page.locator("[data-automation-step-config-panel]");
  if (!(await stepPanel.isVisible().catch(() => false))) {
    await page.locator("[data-automation-board-card]").first().click();
  }
  await expect(stepPanel).toBeVisible();
  await settle(page);
  await sample(page, "blueprint composer (step config panel)", failures);
}

/** The Built-in tab with an Input schema open (the code block's tokens). */
async function visitToolsTabPanels(page: Page, failures: ContrastFailure[]) {
  await page.goto("/admin/tools/built-in");
  await settle(page);
  const card = page.getByRole("region", { name: "download_file" });
  await card.getByRole("button", { name: "Input schema" }).click();
  await expect(card.locator("pre")).toBeVisible();
  await sample(page, "/admin/tools/built-in (Input schema open)", failures);
}

async function visitMcpServerPanels(page: Page, failures: ContrastFailure[]) {
  seedContrastManifest();
  await page.goto("/admin/tools/mcp-servers");
  await settle(page);

  // "View tools": the list with its three pills and a Used-by
  // link, one input-schema disclosure open, and the raw JSON open.
  await openMcpRowMenu(page, deps.server.id);
  await page.locator(`[data-agent-id="btn-view-tools-${deps.server.id}"]`).click();
  const toolsPanel = page.locator(`[data-agent-id="mcp-tools-panel-${deps.server.id}"]`);
  const declared = toolsPanel.locator(
    `[data-agent-id="mcp-tool-${deps.server.id}-e2e_contrast_tool"]`
  );
  await expect(declared.getByRole("link", { name: fixtures.skill.display_name })).toBeVisible();
  await expect(toolsPanel.getByText("Mutating", { exact: true })).toBeVisible();
  await expect(toolsPanel.getByText("Unclassified", { exact: true })).toBeVisible();
  await declared.getByRole("button", { name: "Input schema" }).click();
  await toolsPanel.getByRole("button", { name: "View raw JSON" }).click();
  await expect(
    toolsPanel.locator(`[data-agent-id="raw-manifest-${deps.server.id}"]`)
  ).toContainText("e2e_contrast_write");
  await settle(page);
  await sample(page, "/admin/tools/mcp-servers (View tools — InlinePanel)", failures);
  await page.getByRole("button", { name: "Close" }).click();

  await openMcpRowMenu(page, deps.server.id);
  await page.locator(`[data-agent-id="btn-edit-server-${deps.server.id}"]`).click();
  await settle(page);
  await sample(
    page,
    "/admin/tools/mcp-servers (native Edit — InlinePanel + Authentication)",
    failures
  );
  await page.getByRole("button", { name: "Cancel" }).click();

  await openMcpRowMenu(page, deps.server.id);
  await page.locator(`[data-agent-id="btn-test-mcp-server-${deps.server.id}"]`).click();
  await settle(page);
  await sample(page, "/admin/tools/mcp-servers (Test Connection — InlinePanel)", failures);
  await page.getByRole("button", { name: "Close" }).click();

  const wrapperId = fixtures.wrapper.mcp_server_id;
  await openMcpRowMenu(page, wrapperId);
  await page.locator(`[data-agent-id="btn-edit-wrapper-${wrapperId}"]`).click();
  await settle(page);
  await sample(page, "/admin/tools/mcp-servers (Edit wrapper — InlinePanel)", failures);
  await page.getByRole("button", { name: "Close" }).click();

  await openMcpRowMenu(page, wrapperId);
  await page.locator(`[data-agent-id="btn-test-wrapper-operation-${wrapperId}"]`).click();
  await settle(page);
  await sample(page, "/admin/tools/mcp-servers (Test operation — InlinePanel)", failures);
  await page.getByRole("button", { name: "Close" }).click();

  await openMcpRowMenu(page, wrapperId);
  await page.locator(`[data-agent-id="btn-refresh-spec-${wrapperId}"]`).click();
  await settle(page);
  await sample(page, "/admin/tools/mcp-servers (Refresh spec — InlinePanel)", failures);
  await page.getByRole("button", { name: "Close" }).click();
}

/**
 * The Personas table's row-level `InlinePanel`s: "Edit",
 * "Attach skills", "Servers & tools" and "Attach automation" — the replacements for the old
 * detail pane's inline edit form, the standalone attach-skills route,
 * and `AttachAutomationModal`.
 */
async function openPersonaRowMenu(page: Page, personaId: string) {
  await page.locator(`[data-agent-id="${personaId}"]`).getByRole("button").last().click();
}

async function visitPersonaPanels(page: Page, failures: ContrastFailure[]) {
  await page.goto("/admin/personas");
  await settle(page);

  await openPersonaRowMenu(page, fixtures.persona.id);
  await page.locator(`[data-agent-id="persona-edit-${fixtures.persona.id}"]`).click();
  await settle(page);
  await sample(page, "/admin/personas (Edit — InlinePanel)", failures);
  await page.getByRole("button", { name: "Cancel" }).click();

  // The "Models" panel (moved out of Edit).
  await openPersonaRowMenu(page, fixtures.persona.id);
  await page.locator(`[data-agent-id="persona-models-${fixtures.persona.id}"]`).click();
  await settle(page);
  await sample(page, "/admin/personas (Models — InlinePanel)", failures);
  await page.getByRole("button", { name: "Cancel" }).click();

  await openPersonaRowMenu(page, fixtures.persona.id);
  await page.locator(`[data-agent-id="persona-attach-skills-${fixtures.persona.id}"]`).click();
  await settle(page);
  await sample(page, "/admin/personas (Attach skills — InlinePanel)", failures);
  await page.getByRole("button", { name: "Close" }).click();

  // The "Servers & tools" panel.
  await openPersonaRowMenu(page, fixtures.persona.id);
  await page.locator(`[data-agent-id="persona-servers-${fixtures.persona.id}"]`).click();
  await settle(page);
  await sample(page, "/admin/personas (Servers & tools — InlinePanel)", failures);
  await page.getByRole("button", { name: "Close" }).click();

  await openPersonaRowMenu(page, fixtures.persona.id);
  await page.locator(`[data-agent-id="btn-attach-automation-${fixtures.persona.id}"]`).click();
  await settle(page);
  await sample(page, "/admin/personas (Attach automation — InlinePanel)", failures);
  await page.getByRole("button", { name: "Close" }).click();
}

/** The non-default tabs named explicitly: audit's OAuth
 * Events/Explorer and system's Identity & SSO/Chat & Data. (The role
 * detail tabs went with the Access page.) */
async function visitTabs(page: Page, failures: ContrastFailure[]) {
  await page.goto("/admin/audit");
  await settle(page);
  for (const label of ["Admin Actions", "OAuth Events", "Explorer"]) {
    await page.getByRole("button", { name: label }).click();
    await settle(page);
    await sample(page, `/admin/audit (${label} tab)`, failures);
  }

  await page.goto("/admin/system");
  await settle(page);
  for (const label of ["Identity & SSO", "Chat & Data"]) {
    await page.getByRole("button", { name: label }).click();
    await settle(page);
    await sample(page, `/admin/system (${label} tab)`, failures);
  }
}

/** One representative non-mutating "+ New ..." panel for each
 * remaining table page. Users' "+ New user" is now a route page
 * — sampled directly via `routes()` above
 * (`/admin/users/new`), not opened as a panel here; Providers' is still a
 * dialog. */
async function visitCreatePanels(page: Page, failures: ContrastFailure[]) {
  await page.goto("/admin/providers");
  await settle(page);
  await page.locator('[data-agent-id="btn-add-provider"]').click();
  await settle(page);
  await sample(page, "/admin/providers (+ Add Provider)", failures);
}

/**
 * The inline surfaces that replaced form dialogs on
 * `/admin/users` — a Change-role `InlineEditorBand` and a
 * Reset-credential `InlineRevealBand` (the new user-flow surface these
 * form dialogs used to be). Both are reversible: Cancel for the first,
 * Done for the second (a reset credential is a real, if inconsequential,
 * mutation on a throwaway e2e fixture — no undo needed). (The Edit-role
 * `InlinePanel` went with the Access page.)
 */
async function openUserRowMenu(page: Page, userId: string) {
  await page.locator(`[data-agent-id="${userId}"]`).getByRole("button").last().click();
}

async function visitInlineBands(page: Page, failures: ContrastFailure[]) {
  await page.goto("/admin/users");
  await settle(page);

  await openUserRowMenu(page, fixtures.user.id);
  await page.locator(`[data-agent-id="user-change-role-${fixtures.user.id}"]`).click();
  await settle(page);
  await sample(page, "/admin/users (Change role — InlineEditorBand)", failures);
  await page.getByRole("button", { name: "Cancel" }).click();

  await openUserRowMenu(page, fixtures.user.id);
  await page.locator(`[data-agent-id="user-reset-credential-${fixtures.user.id}"]`).click();
  await settle(page);
  await page.getByRole("dialog").getByRole("button", { name: "Reset" }).click();
  await settle(page);
  await sample(page, "/admin/users (Reset credential — InlineRevealBand)", failures);
  await page.getByRole("button", { name: "Done" }).click();
}

/**
 * The ORIGINAL walk never
 * opened a danger-variant `ConfirmModal` — every "dialog/panel without a
 * mutation" flow it drove (`visitCreatePanels`/`visitMcpServerNewFlow`
 * above) is `variant="primary"`. That's exactly why the danger Confirm
 * button's 4.24:1 dark-theme failure shipped invisibly. Opens the real
 * "Deactivate user" `ConfirmModal` on the seeded contrast-walk user
 * (via the row's kebab `RowMenu` — the per-action text
 * buttons this used to be a plain click on are gone), then dismisses with
 * Cancel so nothing is mutated and the rest of the walk runs against
 * unchanged fixtures.
 */
async function visitDangerConfirmModal(page: Page, failures: ContrastFailure[]) {
  await page.goto("/admin/users");
  await settle(page);
  await openUserRowMenu(page, fixtures.user.id);
  await page.locator(`[data-agent-id="user-deactivate-${fixtures.user.id}"]`).click();
  await settle(page);
  await sample(page, "/admin/users (Deactivate — danger ConfirmModal)", failures);
  await page.getByRole("button", { name: "Cancel" }).click();

  // Native/unknown-kind MCP server delete used to be an
  // UNCONFIRMED direct call with no dialog at all — now a real danger
  // `ConfirmModal` (`DeleteMcpServerModal`). A throwaway server, not
  // `deps.server`, since other routes/fixtures depend on that one
  // surviving the whole walk.
  const throwawayServer = await client.admin.createMcpServer({
    display_name: `E2E Contrast Throwaway Server ${Date.now()}`,
    base_url: "https://example.invalid/throwaway",
  });
  await page.goto("/admin/tools/mcp-servers");
  await settle(page);
  await openMcpRowMenu(page, throwawayServer.id);
  await page.locator(`[data-agent-id="btn-delete-mcp-server-${throwawayServer.id}"]`).click();
  await settle(page);
  await sample(page, "/admin/tools/mcp-servers (Delete server — danger ConfirmModal)", failures);
  await page.getByRole("dialog").getByRole("button", { name: "Delete" }).click();
  await settle(page);
}

function formatFailures(failures: ContrastFailure[]): string {
  const worst = [...failures].sort((a, b) => a.ratio - b.ratio).slice(0, 20);
  const lines = worst.map(
    (f) =>
      `  ${f.route}  <${f.tag.toLowerCase()}> "${f.text}"  ratio=${f.ratio} (needs >=${f.threshold})  color=${f.color} on ${f.background}  ${f.fontSize}px/${f.fontWeight}`
  );
  return `${failures.length} contrast failure(s) — worst ${worst.length} shown:\n${lines.join("\n")}`;
}

for (const theme of ["dark", "light"] as const) {
  test.describe(`contrast walk, ${theme} theme`, () => {
    test(`every visible text node clears the WCAG AA text-contrast floor (${theme})`, async ({
      page,
    }) => {
      // ~20 routes plus several extra panel/dialog/band states x (a page
      // load/click + a settle wait + a full-DOM contrast walk) per theme
      // comfortably exceeds Playwright's 30s default — this is a sweep,
      // not a single-page assertion. 180s -> 300s:
      // visitInlineBands' three round trips (a real reset-credential POST
      // + its own confirm dialog, a real change-role PATCH, an edit-role
      // PATCH) pushed a dark-theme run right up against the old ceiling —
      // measured timing out mid-walk, not a missing element. 300s -> 420s
      //`visitMcpServerPanels` (four open/close round
      // trips) and `visitPersonaPanels` (three) added real time without
      // adding a single new ROUTE (routes() only grew by two).
      test.setTimeout(420_000);

      await loginAsDevAdmin(page);
      await page.getByRole("button", { name: theme === "dark" ? "Dark" : "Light" }).click();
      await expect(page.locator("html")).toHaveAttribute("data-theme", theme);

      const failures: ContrastFailure[] = [];
      for (const route of routes()) {
        await page.goto(route);
        await settle(page);
        // The walk seeded audit_tool_calls/
        // audit_admin_actions rows specifically so `error`/`rbac_denied`/
        // `failed` StatusBadge variants get sampled for real (proven by
        // hand: reverting the token fix reproduces the exact 4.23:1
        // failure at these two routes — see this file's own header
        // comment) — but nothing asserted the seeded rows actually
        // rendered, so a future change that made seeding silently insert
        // nothing that renders would fall back to an empty state and
        // stay GREEN, the exact failure mode this walk exists to catch.
        // One assertion per seeded surface, before sampling.
        if (route === "/admin") {
          await expect(page.getByText("RBAC Denied")).toBeVisible();
          await expect(page.getByText("Error", { exact: true })).toBeVisible();
        }
        if (route === "/admin/audit") {
          // The rows arrive after the route renders: poll, do not count once.
          await expect.poll(() => page.locator("tbody tr").count()).toBeGreaterThanOrEqual(2);
        }
        await sample(page, route, failures);
      }

      await visitMcpServerNewFlow(page, failures);
      await visitBlueprintComposer(page, failures);
      await visitMcpServerPanels(page, failures);
      await visitToolsTabPanels(page, failures);
      await visitPersonaPanels(page, failures);
      await visitCreatePanels(page, failures);
      await visitInlineBands(page, failures);
      await visitDangerConfirmModal(page, failures);
      await visitTabs(page, failures);

      expect(failures, formatFailures(failures)).toEqual([]);
    });
  });
}
