import { expect, type Page, test } from "@playwright/test";
import { adminApiClient } from "../../admin/e2e/fixtures/adminApi";
import {
  type ContrastFailure,
  collectContrastFailures,
  placeholderContrast,
} from "../../admin/e2e/fixtures/contrast";
import { psql } from "../../admin/e2e/fixtures/db";
import { pointModelAtMockLlm } from "../../admin/e2e/fixtures/mockLlm";
import { loginAsDevAdmin, waitForChatReady } from "./fixtures/login";
import { getMockModelId } from "./fixtures/mockModel";
import { expandWorkforcePersona, selectPersona } from "./fixtures/personaPicker";
import { seedConversation } from "./fixtures/seedConversation";
import { seedDeliveryForDevAdmin } from "./fixtures/seedDelivery";
import {
  devAdminUserId,
  type SeededPersona,
  seedPersonaForDevAdmin,
} from "./fixtures/seedPersonas";
import { sendMessage } from "./fixtures/sendMessage";

/**
 * The acceptance test: "every chat screen renders
 * both themes with >=4.5:1 text contrast, verified per screen with the
 * contrast probe" (the same probe `apps/admin/e2e/contrast.spec.ts`
 * runs over the admin, shared through `apps/admin/e2e/fixtures/contrast.ts`:
 * every visible text node's computed colour against its real composited
 * background, WCAG 2.2).
 *
 * Screens, each sampled in the explicit dark and the explicit light theme
 * (the stored `collhive_web_theme` choice, applied before first paint):
 * the new-conversation persona picker with the sidebar (a persona card with
 * its Recent conversations, Automations and Skills sections and their + buttons, plus the Tools list of a persona that
 * attaches a server, shown only with the DEBUG switch on) and the empty composer; the
 * settings menu; the `/` skill picker; a thread with a real assistant turn
 * (user and assistant bubbles, persona indicator),
 * with the DETAILED trace panel (collapsed and expanded) and the DEBUG switch
 * on (a second turn, its payload `<details>` expanded). The second test per
 * theme samples the states that need a fixture: the disconnected-socket banner
 * (the chat socket refused), the persona card's "Couldn't load results."
 * (the history route aborted), a restricted skill on the active `/` row (a
 * security profile denying one of the skill's tools), the tool-limit pause,
 * the credential prompt and the inline consent card (server frames injected
 * over a proxied `/ws/chat`, since each needs a live OAuth or per-user MCP
 * server), the title-generated system note, a file card from the built-in
 * `download_file`, composer attachment thumbnails, a delivery thread
 * (DeliveryThreadStrip and RunDivider) and the persona re-pick panel. Not
 * reachable here: none of the above; see UX.md's "Contrast probe" list.
 *
 * Set `E2E_SHOTS_DIR` to also write one screenshot per screen and theme.
 */

test.describe.configure({ mode: "serial" });

const client = adminApiClient();
let mockLlm: Awaited<ReturnType<typeof pointModelAtMockLlm>>;
const seeded: SeededPersona[] = [];
let restrictedPersona: SeededPersona;
let profileId: string | undefined;
let userId: string | undefined;

test.beforeAll(async () => {
  mockLlm = await pointModelAtMockLlm(client, ["supervisor"]);
  const modelId = await getMockModelId(client);
  seeded.push(
    await seedPersonaForDevAdmin(client, modelId, {
      label: "Contrast A",
      attachServer: true,
      tools: ["freebusy.query", "events.list"],
    }),
    await seedPersonaForDevAdmin(client, modelId, { label: "Contrast B" })
  );
  // A personal skill on Contrast A, so its card's skill row shows the
  // lock icon and the pencil icon button (deleted with the persona).
  await client.createPersonalSkill({
    display_name: `E2E Chat contrast Mine ${Date.now()}`,
    description: "E2E: contrast of the personal skill row icons.",
    persona_id: seeded[0].personaId,
    tools: [{ mcp_server_id: seeded[0].serverId, mcp_tool: "events.list" }],
  });
  // Contrast R: a skill with a profile-denied tool (shows "restricted" in the
  // `/` picker) and the built-in `download_file` (a file card in the reply).
  const restricted = await seedPersonaForDevAdmin(client, modelId, {
    label: "Contrast R",
    tools: ["read_notes", "delete_notes"],
    attachServer: true,
  });
  seeded.push(restricted);
  const builtin = await client.admin.getBuiltinTools();
  await client.admin.setPersonaServer(restricted.personaId, builtin.server_id, {
    tool_names: ["download_file", "suggest_next_prompt"],
  });
  restrictedPersona = restricted;
  userId = await devAdminUserId(client);
  const profile = await client.admin.createSecurityProfile({
    name: `E2E Chat contrast No deletes ${Date.now()}`,
    tools: [{ mcp_server_id: restricted.serverId, mcp_tool: "delete_notes", effect: "deny" }],
  });
  profileId = profile.id;
  await client.admin.setUserSecurityProfile(userId, profile.id);
});

test.afterAll(async () => {
  if (userId) await client.admin.setUserSecurityProfile(userId, null).catch(() => {});
  if (profileId) await client.admin.deleteSecurityProfile(profileId).catch(() => {});
  await client.deleteAllConversations().catch(() => {});
  for (const s of seeded) await s.cleanup();
  await mockLlm?.restore();
});

function formatFailures(failures: ContrastFailure[]): string {
  return failures
    .map(
      (f) =>
        `${f.route}: <${f.tag}> "${f.text}" ${f.ratio}:1 < ${f.threshold}:1 ` +
        `(${f.color} on ${f.background}, ${f.fontSize}px/${f.fontWeight})`
    )
    .join("\n");
}

async function sample(
  page: Page,
  theme: string,
  label: string,
  failures: ContrastFailure[],
  report: string[]
) {
  await page.waitForTimeout(250);
  const found = await page.evaluate(collectContrastFailures);
  const worst = found.length === 0 ? "ok" : `${Math.min(...found.map((f) => f.ratio))}:1`;
  report.push(`${theme} | ${label} | ${found.length} failing | worst ${worst}`);
  for (const f of found) failures.push({ ...f, route: `${theme} ${label}` });
  const dir = process.env.E2E_SHOTS_DIR;
  if (dir) await page.screenshot({ path: `${dir}/${theme}-${label.replace(/\W+/g, "_")}.png` });
}

/**
 * Opens every collapsible section (Recent conversations, Automations, Skills) of
 * every open persona card, so a sample covers their rows too (all
 * three are open by default; a stored collapse would hide them).
 */
async function openCardSections(page: Page, sections = ["recent", "automations", "skills"]) {
  for (const id of sections) {
    for (const toggle of await page.getByTestId(`workforce-${id}-toggle`).all()) {
      if ((await toggle.getAttribute("aria-expanded")) !== "true") await toggle.click();
    }
  }
}

for (const theme of ["dark", "light"] as const) {
  test(`chat screens are >=4.5:1 in the ${theme} theme`, async ({ page }) => {
    const failures: ContrastFailure[] = [];
    const report: string[] = [];
    await page.addInitScript((t) => localStorage.setItem("collhive_web_theme", t), theme);
    await page.setViewportSize({ width: 1440, height: 900 });
    await loginAsDevAdmin(page);
    await client.deleteAllConversations().catch(() => {});
    await page.goto("/");

    // 1. New conversation: persona picker (nothing selected), sidebar, composer.
    await expect(page.getByTestId("persona-selector")).toBeVisible();
    await sample(page, theme, "new conversation", failures, report);

    // 2. One persona selected: expanded persona card (+ Tools).
    await selectPersona(page, seeded[0].personaName);
    // The Tools list renders only with the DEBUG grant and the switch on (the seeded dev admin has the grant). Turn DEBUG on, open the card of
    // the persona that attaches a server, and expand its Tools so the tool rows
    // (mono names, struck "(restricted)") are sampled.
    const debugSwitchEarly = page
      .locator("span", { hasText: /^DEBUG$/ })
      .locator("..")
      .getByRole("switch");
    await expect(debugSwitchEarly).toBeVisible();
    if ((await debugSwitchEarly.getAttribute("aria-checked")) !== "true") {
      await debugSwitchEarly.click();
    }
    await expect(debugSwitchEarly).toHaveAttribute("aria-checked", "true");
    await page
      .getByRole("button", { name: `Expand persona ${restrictedPersona.personaName}` })
      .click();
    // Both Contrast A (selected, its card is open) and Contrast R attach a
    // server, so two cards render a Tools section: expand and sample every one.
    const toolsToggles = page.getByTestId("workforce-tools-toggle");
    await expect(toolsToggles).toHaveCount(2);
    for (const toggle of await toolsToggles.all()) {
      await expect(toggle).toBeVisible();
      if ((await toggle.getAttribute("aria-expanded")) !== "true") await toggle.click();
    }
    const toolsLists = page.getByTestId("workforce-tools-list");
    await expect(toolsLists).toHaveCount(2);
    for (const list of await toolsLists.all()) await expect(list).toBeVisible();
    await openCardSections(page);
    await sample(page, theme, "persona selected, sidebar card", failures, report);
    // Back to DEBUG off, so the thread steps below start as they always did.
    await debugSwitchEarly.click();
    await expect(debugSwitchEarly).toHaveAttribute("aria-checked", "false");

    // 3. Settings menu.
    await page.getByTitle("dev@collhive.local").click();
    await expect(page.getByRole("menu", { name: "Settings" })).toBeVisible();
    await sample(page, theme, "settings menu", failures, report);
    await page.keyboard.press("Escape");

    // 4. The `/` skill picker.
    const composer = page.getByPlaceholder("Message…");
    await composer.fill("/");
    await expect(page.getByTestId("skill-picker")).toBeVisible();
    await sample(page, theme, "skill picker", failures, report);
    await composer.fill("");

    // 5. A real turn: user + assistant bubble, then DETAILED trace and DEBUG.
    mockLlm.script([{ type: "text", content: `Contrast reply ${theme}` }]);
    await composer.fill("Find 45 minutes with Dana on Thursday.");
    await composer.press("Enter");
    await expect(page.getByText(`Contrast reply ${theme}`)).toBeVisible({ timeout: 15000 });
    await sample(page, theme, "thread", failures, report);

    // DETAILED shows only when the tenant's detailed-view mode lets the employee
    // toggle it; the trace itself renders either way once it is on.
    const detailed = page
      .locator("span", { hasText: /^DETAILED$/ })
      .locator("..")
      .getByRole("switch");
    if (await detailed.isVisible().catch(() => false)) {
      if ((await detailed.getAttribute("aria-checked")) !== "true") await detailed.click();
    }
    await expect(page.getByText(/^Trace · /)).toBeVisible();
    await sample(page, theme, "thread with trace", failures, report);

    // The trace expanded: every event row, icon and label.
    await page
      .getByText(/view full trace/)
      .first()
      .click();
    await expect(page.getByText(/collapse/).first()).toBeVisible();
    await sample(page, theme, "trace expanded", failures, report);

    // The DEBUG switch exists only with the grant (the seeded dev admin has
    // it): turn it on if it is off, then send a turn so the payload
    // `<details>` exist, and expand them.
    const debugSwitch = page
      .locator("span", { hasText: /^DEBUG$/ })
      .locator("..")
      .getByRole("switch");
    await expect(debugSwitch).toBeVisible();
    if ((await debugSwitch.getAttribute("aria-checked")) !== "true") await debugSwitch.click();
    await expect(debugSwitch).toHaveAttribute("aria-checked", "true");
    mockLlm.script([{ type: "text", content: `Contrast debug reply ${theme}` }]);
    await sendMessage(page, composer, "And with DEBUG on?");
    await expect(page.getByText(`Contrast debug reply ${theme}`, { exact: true })).toBeVisible({
      timeout: 15000,
    });
    const payloads = page.locator("details > summary");
    await expect(payloads.first()).toBeVisible({ timeout: 10000 });
    for (const summary of await payloads.all()) await summary.click();
    await sample(page, theme, "thread with debug payloads", failures, report);

    // eslint-disable-next-line no-console
    console.log(report.join("\n"));
    expect(failures.length, formatFailures(failures)).toBe(0);
  });
}

// A 1x1 PNG, for the composer's attachment thumbnail.
const PNG_1X1 = Buffer.from(
  "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==",
  "base64"
);

for (const theme of ["dark", "light"] as const) {
  test(`chat states are >=4.5:1 in the ${theme} theme`, async ({ page }) => {
    test.setTimeout(240000);
    const failures: ContrastFailure[] = [];
    const report: string[] = [];
    const deliveries: Awaited<ReturnType<typeof seedDeliveryForDevAdmin>>[] = [];

    // A proxied `/ws/chat`: real by default; `refuse` closes new sockets at
    // once (the disconnected banner); `synthetic` swallows the next message
    // and answers it with the queued server frames instead (states that need
    // a live OAuth or per-user MCP server).
    let chatWs: import("@playwright/test").WebSocketRoute | undefined;
    let refuse = false;
    let synthetic: Record<string, unknown>[] | undefined;
    let conversationId: string | undefined;
    await page.routeWebSocket(/\/ws\/chat/, (ws) => {
      if (refuse) {
        ws.close({ code: 1011, reason: "e2e refused" });
        return;
      }
      chatWs = ws;
      const server = ws.connectToServer();
      server.onMessage((m) => {
        try {
          const f = JSON.parse(String(m)) as { conversation_id?: string };
          if (f.conversation_id) conversationId = f.conversation_id;
        } catch {
          // not JSON — forward untouched
        }
        ws.send(m);
      });
      ws.onMessage((m) => {
        if (synthetic) {
          const frames = synthetic;
          synthetic = undefined;
          setTimeout(() => {
            for (const frame of frames) ws.send(JSON.stringify(frame));
          }, 150);
          return;
        }
        server.send(m);
      });
    });

    await page.addInitScript((t) => localStorage.setItem("collhive_web_theme", t), theme);
    await page.setViewportSize({ width: 1440, height: 900 });
    await loginAsDevAdmin(page);
    await client.deleteAllConversations().catch(() => {});
    const composer = page.getByPlaceholder("Message…");
    // A new conversation: the app reopens the latest one otherwise.
    const fresh = async () => {
      await client.deleteAllConversations().catch(() => {});
      await page.goto("/");
    };

    try {
      // 1. A restricted skill on the active `/` row.
      await fresh();
      await selectPersona(page, restrictedPersona.personaName);
      await composer.fill("/");
      await expect(page.getByTestId("skill-picker")).toBeVisible();
      await expect(page.getByText("· restricted").first()).toBeVisible();
      await sample(page, theme, "skill picker, restricted skill", failures, report);
      await composer.fill("");

      // 2. Composer attachment thumbnails (an image and a text file).
      await page
        .locator('input[type="file"]')
        .first()
        .setInputFiles([
          { name: "chart.png", mimeType: "image/png", buffer: PNG_1X1 },
          { name: "notes.txt", mimeType: "text/plain", buffer: Buffer.from("hello") },
        ]);
      await expect(page.getByText("notes.txt").first()).toBeVisible({ timeout: 10000 });
      await sample(page, theme, "composer attachments", failures, report);

      // 3. A file card from the built-in download_file.
      await fresh();
      await selectPersona(page, restrictedPersona.personaName);
      mockLlm.script([
        {
          type: "tool_calls",
          calls: [
            {
              name: "download_file",
              arguments: { filename: "totals", extension: "csv", content: "a,b\n1,2\n" },
            },
            // The next-prompt ghost, sampled below.
            { name: "suggest_next_prompt", arguments: { prompt: "Now split it by region" } },
          ],
        },
        { type: "text", content: `Contrast file reply ${theme}` },
      ]);
      await composer.fill("Give me the totals as a file.");
      await composer.press("Enter");
      await expect(page.getByRole("button", { name: /^Download totals\.csv, / })).toBeVisible({
        timeout: 20000,
      });
      await sample(page, theme, "file card", failures, report);

      // The suggestion's ghost is the empty composer's placeholder (not a text
      // node, so the probe above never sees it): >=4.5:1 against its field.
      await expect(page.getByPlaceholder("Now split it by region")).toBeVisible();
      const ghost = await page.evaluate(placeholderContrast, "textarea.chat-input");
      report.push(`${theme} | suggestion ghost | ${ghost?.ratio}:1 ${ghost?.color}`);
      if (!ghost || ghost.ratio < 4.5) {
        failures.push({
          route: `${theme} suggestion ghost`,
          tag: "TEXTAREA::placeholder",
          text: ghost?.text ?? "(no composer)",
          ratio: ghost?.ratio ?? 0,
          threshold: 4.5,
          color: ghost?.color ?? "",
          background: "composer field",
          fontSize: 13,
          fontWeight: 400,
        });
      }

      // 3b. The saved-draft pill and the save button (part 2).
      // (The composer's placeholder is the suggestion ghost here: use the field.)
      const field = page.locator("textarea.chat-input");
      await field.fill("Remember to ask about the budget");
      await page.getByRole("button", { name: "Save as draft", exact: true }).click();
      await expect(page.getByTestId("draft-pill")).toBeVisible();
      await sample(page, theme, "saved draft pill", failures, report);
      await page.getByRole("button", { name: "Discard draft", exact: true }).click();
      await expect(page.getByTestId("draft-pill")).toHaveCount(0);
      // "Draft discarded · Undo" takes the pill's place.
      await expect(page.getByTestId("draft-discarded")).toBeVisible();
      await sample(page, theme, "draft discarded notice", failures, report);
      await field.fill("");

      // 4. The title-generated system note (DETAILED on), on this thread.
      const detailed = page
        .locator("span", { hasText: /^DETAILED$/ })
        .locator("..")
        .getByRole("switch");
      if (await detailed.isVisible().catch(() => false)) {
        if ((await detailed.getAttribute("aria-checked")) !== "true") await detailed.click();
      }
      await expect.poll(() => conversationId).toBeTruthy();
      chatWs?.send(
        JSON.stringify({
          type: "title_updated",
          conversation_id: conversationId,
          title: "Totals",
        })
      );
      await expect(page.getByText(/Title generated/)).toBeVisible();
      await sample(page, theme, "system note", failures, report);

      // 5. Injected server frames on a fresh conversation: tool-limit pause,
      // credential prompt, the inline consent card.
      const injected: [string, Record<string, unknown>[], RegExp][] = [
        [
          "tool-limit pause",
          [
            {
              type: "tool_limit_prompt",
              request_id: "e2e-chat-contrast",
              calls_made: 12,
              soft_limit: 12,
              hard_limit: 40,
            },
          ],
          /tool calls/,
        ],
        [
          "credential prompt",
          [
            {
              type: "needs_credential",
              mcp_server_id: "e2e-chat-contrast-cred",
              mcp_server_name: "Notes MCP",
              credential_scheme: "bearer",
            },
          ],
          /Notes MCP/,
        ],
        [
          "inline consent card",
          [
            {
              type: "needs_consent",
              mcp_server_id: "e2e-chat-contrast-consent",
              mcp_server_name: "Gmail MCP",
              reason: "initial",
              authorize_url: "http://127.0.0.1:9/never",
            },
          ],
          /Gmail MCP/,
        ],
      ];
      for (const [label, frames, expected] of injected) {
        await fresh();
        await page.evaluate(() =>
          localStorage.setItem(
            "collhive:declined-consents",
            JSON.stringify({
              "e2e-chat-contrast-consent": {
                declined_at: new Date().toISOString(),
                server_name: "Gmail MCP",
              },
            })
          )
        );
        await page.reload();
        await selectPersona(page, seeded[0].personaName);
        synthetic = frames;
        await composer.fill(`Trigger ${label}`);
        await composer.press("Enter");
        await expect(page.getByText(expected).first()).toBeVisible({ timeout: 10000 });
        await sample(page, theme, label, failures, report);
      }

      // 6. A delivery thread: DeliveryThreadStrip + RunDivider.
      const delivery = await seedDeliveryForDevAdmin(client, seeded[0].personaId, {
        label: "chat-contrast",
        pinPersona: true,
        withRunLog: true,
      });
      deliveries.push(delivery);
      await page.goto("/");
      await waitForChatReady(page);
      await expandWorkforcePersona(page, seeded[0].personaName).catch(() => {});
      await page
        .getByRole("button", { name: new RegExp(`^Open the thread of ${delivery.displayName}`) })
        .click();
      await expect(page.getByTestId("delivery-thread-strip")).toBeVisible();
      await expect(page.getByTestId("run-divider")).toBeVisible();
      await sample(page, theme, "delivery thread", failures, report);

      // 6b. The persona card: the three + buttons, the automation
      // row with its result-thread row selected (the thread is the open
      // conversation), and Recent conversations without that thread.
      await openCardSections(page);
      const threadRow = page.getByTestId("automation-thread-row").first();
      await expect(threadRow).toBeVisible({ timeout: 15000 });
      await expect(threadRow).toHaveAttribute("aria-current", "true");
      await expect(
        page.getByRole("button", { name: `New chat with ${seeded[0].personaName}` })
      ).toBeVisible();
      await sample(page, theme, "persona card automation thread selected", failures, report);

      // 6c. The automation's Run log row, unselected then selected.
      const runLogRow = page.getByTestId("automation-run-log-row").first();
      await expect(runLogRow).toBeVisible();
      await sample(page, theme, "persona card run log row", failures, report);
      await runLogRow.click();
      await expect(runLogRow).toHaveAttribute("aria-current", "true");
      await sample(page, theme, "persona card run log selected", failures, report);

      // 7. The persona re-pick panel (a conversation that never had a persona).
      const orphan = seedConversation(userId ?? "", {
        title: `E2E Chat contrast orphan ${theme}`,
        personaIds: [],
      });
      await page.goto("/");
      await waitForChatReady(page);
      // The group may be collapsed or already open (the sidebar opens the group of
      // the selected conversation), so open it only when it is collapsed; either
      // way the orphan row must then be there.
      const expandOther = page.getByRole("button", { name: "Expand group Other conversations" });
      const collapseOther = page.getByRole("button", {
        name: "Collapse group Other conversations",
      });
      await expect(expandOther.or(collapseOther)).toBeVisible({ timeout: 15000 });
      if (await expandOther.isVisible()) await expandOther.click();
      await expect(page.getByText(orphan.title).first()).toBeVisible();
      await page.getByText(orphan.title).first().click();
      await page.getByTestId("persona-repick-open").click();
      await expect(page.getByText(/Choose/i).first()).toBeVisible();
      await sample(page, theme, "persona re-pick", failures, report);

      // 8. The automation threads failed to load: abort the route, expand the card.
      await page.route(/\/api\/personas\/[^/]+\/history/, (route) => route.abort());
      await fresh();
      await waitForChatReady(page);
      await selectPersona(page, seeded[1].personaName);
      await expandWorkforcePersona(page, seeded[1].personaName).catch(() => {});
      await openCardSections(page, ["automations"]);
      await expect(page.getByText("Couldn't load results.").first()).toBeVisible({
        timeout: 15000,
      });
      await sample(page, theme, "automation results load failure", failures, report);
      await page.unroute(/\/api\/personas\/[^/]+\/history/);

      // 9. The socket refused: the disconnected banner and its Reconnect button.
      await fresh();
      await waitForChatReady(page);
      refuse = true;
      chatWs?.close({ code: 1011, reason: "e2e dropped" });
      await expect(page.getByText(/Disconnected/).first()).toBeVisible({ timeout: 60000 });
      await sample(page, theme, "disconnected banner", failures, report);
    } finally {
      refuse = false;
      for (const d of deliveries) await d.cleanup().catch(() => {});
    }

    // eslint-disable-next-line no-console
    console.log(report.join("\n"));
    expect(failures.length, formatFailures(failures)).toBe(0);
  });
}

/**
 * The remaining web screens, each sampled in both themes:
 * login (the local form, an SSO-error line, the dev-admin button), the
 * first-password setup page (an invalid link, a client-side error), signed-out;
 * then, signed in, Connected Integrations (every row state, an open credential
 * form, the inline Disconnect confirm), the Automations list (grouped by
 * persona, the inline name prompt), an own automation in the graph composer,
 * the new-automation blueprint strip, an enabled blueprint's detail (params
 * form, a finished run), and Teach a skill. Backend-unavailable needs a web
 * app whose backend is down: set `E2E_UNAVAILABLE_URL` to one (the spec skips
 * that page otherwise). The root error boundary cannot be raised from here;
 * UX.md's list says so.
 */
for (const theme of ["dark", "light"] as const) {
  test(`auth and state pages are >=4.5:1 in the ${theme} theme`, async ({ page }) => {
    const failures: ContrastFailure[] = [];
    const report: string[] = [];
    await page.addInitScript((t) => localStorage.setItem("collhive_web_theme", t), theme);
    await page.setViewportSize({ width: 1440, height: 900 });

    await page.goto("/login");
    await expect(page.getByRole("button", { name: "Sign in as dev admin" })).toBeVisible();
    await sample(page, theme, "login", failures, report);

    await page.goto("/login?error=oidc_unavailable");
    await expect(page.getByText(/SSO is temporarily unavailable/)).toBeVisible();
    await sample(page, theme, "login error", failures, report);

    await page.goto("/setup/e2e-chat-contrast-not-a-real-token");
    await expect(page.getByRole("button", { name: /set password/i })).toBeVisible();
    await sample(page, theme, "setup", failures, report);
    await page.getByLabel("New password", { exact: true }).fill("a-long-enough-password");
    await page.getByLabel("Confirm password", { exact: true }).fill("a-long-enough-password");
    await page.getByRole("button", { name: /set password/i }).click();
    await expect(page.getByText(/invalid|expired|Could not reach/i).first()).toBeVisible();
    await sample(page, theme, "setup error", failures, report);

    await page.goto("/signed-out");
    await expect(
      page.getByText("You\u2019ve signed out.").or(page.getByText("You've signed out."))
    ).toBeVisible();
    await sample(page, theme, "signed out", failures, report);

    const unavailable = process.env.E2E_UNAVAILABLE_URL;
    if (unavailable) {
      await page.goto(`${unavailable}/login`);
      await expect(
        page.getByText("Can't reach the server").or(page.getByText("Can\u2019t reach the server"))
      ).toBeVisible();
      await sample(page, theme, "backend unavailable", failures, report);
    }

    // eslint-disable-next-line no-console
    console.log(report.join("\n"));
    if (!process.env.E2E_CONTRAST_REPORT_ONLY) {
      expect(failures.length, formatFailures(failures)).toBe(0);
    } else if (failures.length) {
      // eslint-disable-next-line no-console
      console.log(formatFailures(failures));
    }
  });
}

const e2cAutomationIds: string[] = [];
const e2cBlueprintIds: string[] = [];

for (const theme of ["dark", "light"] as const) {
  test(`signed-in screens are >=4.5:1 in the ${theme} theme`, async ({ page }) => {
    test.setTimeout(240000);
    const failures: ContrastFailure[] = [];
    const report: string[] = [];
    const shortSuffix = `${theme}-${Date.now()}`;
    const blueprintName = `E2E Chat contrast Blueprint ${shortSuffix}`;
    await page.addInitScript((t) => localStorage.setItem("collhive_web_theme", t), theme);
    await page.setViewportSize({ width: 1440, height: 900 });
    await loginAsDevAdmin(page);
    await client.deleteAllConversations().catch(() => {});

    // Seeds: two own automations (one disabled) on persona A, and a published
    // blueprint offered through it (the same chain automation-view builds).
    const persona = seeded[0];
    const actionBlocks = await client.listAutomationBlocks("action");
    const digest = actionBlocks.find((b) => b.display_name === "Daily Digest");
    const triggers = await client.listAutomationBlocks("trigger");
    const scheduled = triggers.find((b) => b.subtype === "scheduled");
    const deliveries = await client.listAutomationBlocks("delivery");
    const chat = deliveries.find((b) => b.subtype === "chat");
    if (!digest || !scheduled || !chat) throw new Error("seeded automation blocks not found");
    const own = await client.createAutomation({
      display_name: `Renewal heads-up ${shortSuffix}`,
      persona_id: persona.personaId,
      trigger_block_id: scheduled.id,
      action_block_id: digest.id,
      action_params: {},
      schedule: { cron: "30 8 * * *" },
      delivery_block_id: chat.id,
    });
    const second = await client.createAutomation({
      display_name: `Untitled automation ${shortSuffix}`,
      persona_id: persona.personaId,
      trigger_block_id: scheduled.id,
      action_block_id: digest.id,
      action_params: {},
      schedule: { cron: "0 9 * * *" },
      delivery_block_id: chat.id,
    });
    e2cAutomationIds.push(own.id, second.id);
    const blueprint = await client.createAutomation({
      display_name: blueprintName,
      persona_id: persona.personaId,
      trigger_block_id: scheduled.id,
      action_block_id: digest.id,
      action_params: {},
      schedule: { cron: "0 9 * * *" },
      delivery_block_id: chat.id,
    });
    e2cBlueprintIds.push(blueprint.id);
    psql(
      `UPDATE automations SET user_id = NULL, persona_id = NULL, published = true WHERE id = '${blueprint.id}';`
    );
    psql(`DELETE FROM automation_instances WHERE blueprint_id = '${blueprint.id}';`);
    await client.admin.attachAutomationToPersona(persona.personaId, blueprint.id);

    // Connected Integrations rows: a per-user static credential, an OAuth
    // integration, an expired one (the real route needs a live OAuth server).
    await page.route(/\/api\/me\/tokens$/, (route) => {
      if (route.request().method() !== "GET") return route.fallback();
      return route.fulfill({
        json: [
          {
            mcp_server_id: "e2e-contrast-accounts",
            server_display_name: "inventory",
            scopes: [],
            expires_at: null,
            last_refreshed_at: null,
            valid: true,
            is_static_credential: true,
            credential_scheme: "bearer",
          },
          {
            mcp_server_id: "e2e-contrast-calendar",
            server_display_name: "google-calendar",
            scopes: ["openid", "email", "https://www.googleapis.com/auth/calendar.events"],
            expires_at: "2027-10-05T09:00:00Z",
            last_refreshed_at: null,
            valid: true,
          },
          {
            mcp_server_id: "e2e-contrast-mail",
            server_display_name: "mail",
            scopes: ["mail.read"],
            expires_at: "2025-10-05T09:00:00Z",
            last_refreshed_at: null,
            valid: false,
          },
        ],
      });
    });

    await page.goto("/");
    await waitForChatReady(page);
    await expandWorkforcePersona(page, persona.personaName).catch(() => {});

    // 1. Connected Integrations.
    await page.getByTitle("dev@collhive.local").click();
    await page.getByRole("menuitem", { name: /Tokens/ }).click();
    await expect(page.getByText("google-calendar")).toBeVisible();
    await sample(page, theme, "tokens", failures, report);
    await page
      .getByRole("button", { name: /^Replace/ })
      .first()
      .click();
    await sample(page, theme, "tokens credential form", failures, report);
    await page
      .getByRole("button", { name: /^Disconnect/ })
      .first()
      .click();
    await sample(page, theme, "tokens disconnect confirm", failures, report);
    await page.keyboard.press("Escape");

    // 2. Automations: the list (grouped by persona), then the inline name prompt.
    await page.getByTitle("dev@collhive.local").click();
    await page.getByRole("menuitem", { name: /Automations/ }).click();
    await expect(page.getByText(`Renewal heads-up ${shortSuffix}`)).toBeVisible();
    await sample(page, theme, "automations list", failures, report);
    await page.getByTestId("chat-panel-screen").getByRole("button", { name: "+ New" }).click();
    await sample(page, theme, "automations new (persona picker)", failures, report);
    const picker = page.getByTestId("automation-persona-picker");
    await picker.getByRole("button").first().click();
    await expect(page.getByTestId("automation-create-persona")).toBeVisible();
    await sample(page, theme, "automations name prompt", failures, report);
    await page.getByRole("button", { name: "Cancel" }).click();

    // 3. An own automation in the graph composer shell (board, then canvas).
    await page
      .getByTestId("chat-panel-screen")
      .getByRole("button", { name: "Open automation" })
      .first()
      .click();
    const backToList = page
      .getByTestId("chat-panel-screen")
      .getByRole("button", { name: /Automations$/ })
      .first();
    await expect(backToList).toBeVisible();
    await sample(page, theme, "automation composer board", failures, report);
    await page.getByRole("button", { name: "Canvas", exact: true }).click();
    await sample(page, theme, "automation composer canvas", failures, report);

    // The interactive states the static view never shows: an armed add card with
    // the block picker open, a dirty draft (EDITING status label), the step config
    // panel, and the discard confirm. The light accent is a fill, so each of these
    // draws gold TEXT that has to read --color-composer-accent-text instead.
    await page.getByRole("button", { name: "Board", exact: true }).click();
    await page.getByRole("button", { name: "+ Step" }).click();
    const blockPicker = page.locator("[data-automation-block-picker]");
    await expect(blockPicker).toBeVisible();
    await sample(page, theme, "composer block picker, armed add card", failures, report);
    // The first pickable (enabled) block row: a click adds a step -> dirty draft.
    await blockPicker.locator("button:not([disabled]):not([aria-label])").first().click();
    await expect(page.getByText("EDITING", { exact: true })).toBeVisible();
    await sample(page, theme, "composer dirty draft (EDITING)", failures, report);
    const stepPanel = page.locator("[data-automation-step-config-panel]");
    if (!(await stepPanel.isVisible().catch(() => false))) {
      await page.locator("[data-automation-board-card]").first().click();
    }
    await expect(stepPanel).toBeVisible();
    await sample(page, theme, "composer step config panel", failures, report);
    await backToList.click();
    await expect(page.getByRole("button", { name: "Discard", exact: true })).toBeVisible();
    await sample(page, theme, "composer discard confirm", failures, report);
    await page.getByRole("button", { name: "Discard", exact: true }).click();
    await page
      .getByRole("button", { name: /Back to chat/ })
      .first()
      .click();
    await waitForChatReady(page);

    // 4. New automation: the blueprint strip, the params form, then the detail.
    await expandWorkforcePersona(page, persona.personaName).catch(() => {});
    await page.getByRole("button", { name: /^New automation on / }).click();
    const pill = page.getByTestId(`blueprint-pill-${blueprint.id}`);
    await expect(pill).toBeVisible();
    await sample(page, theme, "new automation", failures, report);
    await pill.click();
    await expect(page.getByTestId("automation-params-form")).toBeVisible();
    await page.getByLabel("focus").fill("E2E automation focus");
    await sample(page, theme, "enable blueprint form", failures, report);
    mockLlm.script([{ type: "text", content: `Contrast run ${theme}` }]);
    await page
      .getByTestId("automation-params-form")
      .getByRole("button", { name: "Enable" })
      .click();
    await expect(page.getByTestId("automation-status-pill")).toBeVisible();
    await sample(page, theme, "automation detail", failures, report);
    await page.getByTestId("automation-run-now-button").click();
    await expect(page.getByText("open thread ›")).toBeVisible({ timeout: 20000 });
    await sample(page, theme, "automation detail with run", failures, report);
    await page.getByRole("button", { name: /^Edit$/ }).click();
    await sample(page, theme, "automation detail edit", failures, report);
    await page
      .getByRole("button", { name: /Back to chat/ })
      .first()
      .click();
    await waitForChatReady(page);

    // 5. Teach a skill.
    await expandWorkforcePersona(page, persona.personaName).catch(() => {});
    await page.getByRole("button", { name: /^Teach .+ a skill$/ }).click();
    await expect(page.getByLabel("Name")).toBeVisible();
    await page.getByLabel("Name").fill("Weekly territory recap");
    await page.getByLabel("What it should do").fill("Summarise my accounts by territory.");
    await page
      .getByLabel(/Use tool /)
      .first()
      .check();
    await sample(page, theme, "teach a skill", failures, report);

    // eslint-disable-next-line no-console
    console.log(report.join("\n"));
    if (!process.env.E2E_CONTRAST_REPORT_ONLY) {
      expect(failures.length, formatFailures(failures).slice(0, 6000)).toBe(0);
    } else if (failures.length) {
      // eslint-disable-next-line no-console
      console.log(formatFailures(failures));
    }
  });
}

test.afterAll(async () => {
  for (const id of e2cAutomationIds) await client.deleteAutomation(id).catch(() => {});
  for (const id of e2cBlueprintIds) {
    psql(
      `DELETE FROM automation_run_deliveries WHERE step_id IN (SELECT id FROM automation_steps WHERE automation_id = '${id}');`
    );
    psql(
      `DELETE FROM automation_runs WHERE instance_id IN (SELECT id FROM automation_instances WHERE blueprint_id = '${id}');`
    );
    psql(`DELETE FROM automation_instances WHERE blueprint_id = '${id}';`);
    psql(`DELETE FROM automations WHERE id = '${id}';`);
  }
});

// At phone width the header's brand text used to run into the
// DEBUG switch. The brand now gives way (ellipsis); the switch stays reachable.
// Each width runs in each theme, and asserts the STORED theme is the one
// painted after sign-in: a hydration mismatch at phone width used to drop
// `<html data-theme>` (the "light" run then silently measured the OS default).
for (const width of [320, 390, 768] as const) {
  for (const theme of ["dark", "light"] as const) {
    test(`the header's brand text never overlaps the right-hand group at ${width}px (${theme})`, async ({
      page,
    }) => {
      await page.addInitScript((t) => localStorage.setItem("collhive_web_theme", t), theme);
      await page.setViewportSize({ width, height: 844 });
      await loginAsDevAdmin(page);
      await expect(page.locator("html")).toHaveAttribute("data-theme", theme);
      const debugSwitch = page
        .locator("span", { hasText: /^DEBUG$/ })
        .locator("..")
        .getByRole("switch");
      await expect(debugSwitch).toBeVisible();
      const m = await page.evaluate(() => {
        const brand = [...document.querySelectorAll("span")].find(
          (el) => /collhive platform/i.test(el.textContent ?? "") && el.children.length === 0
        );
        const group = brand?.nextElementSibling;
        const b = brand?.getBoundingClientRect();
        const g = group?.getBoundingClientRect();
        return {
          brandRight: b ? b.right : null,
          groupLeft: g ? g.left : null,
          groupRight: g ? g.right : null,
          scrollWidth: document.documentElement.scrollWidth,
          innerWidth: window.innerWidth,
        };
      });
      expect(m.brandRight, "brand text not found").not.toBeNull();
      expect(m.groupLeft, "right-hand header group not found").not.toBeNull();
      expect(m.brandRight as number).toBeLessThanOrEqual((m.groupLeft as number) + 0.5);
      expect(m.groupRight as number).toBeLessThanOrEqual(m.innerWidth);
      const switchBox = await debugSwitch.boundingBox();
      expect(switchBox).not.toBeNull();
      expect(switchBox?.x ?? -1).toBeGreaterThanOrEqual(0);
      expect((switchBox?.x ?? 0) + (switchBox?.width ?? 0)).toBeLessThanOrEqual(width);
      expect(m.scrollWidth, "horizontal overflow").toBeLessThanOrEqual(m.innerWidth);
      const dir = process.env.E2E_SHOTS_DIR;
      if (dir) await page.screenshot({ path: `${dir}/${theme}-header_${width}.png` });
    });
  }
}
