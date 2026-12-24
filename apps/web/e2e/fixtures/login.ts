import type { Page } from "@playwright/test";
// The composer notices, imported from their single source (a pure module, no
// React) so this regex cannot fall out of date with them again.
import {
  DROPPED_OUT_NOTICE,
  MONITORING_NOTICE,
  NEVER_SELECTED_NOTICE,
} from "../../../../packages/chat-core/src/personaSelection";

/**
 * Signs in as the dev-admin user via the real employee web app UI — the harness
 * never talks to a real IdP (same posture as the admin harness's
 * `loginAsDevAdmin`, `apps/admin/e2e/fixtures/login.ts`). Requires the backend
 * to be running with `DEV_AUTH_BYPASS=true` (asserted up front by
 * `globalSetup.ts`) and `tenant_config.frontend_url` pointed at this app's
 * own origin (also asserted/patched by `globalSetup.ts`).
 *
 * ## Why drive the real button rather than request the endpoint directly
 *
 * Two ways to get a signed-in browser context were considered: (a) click through the real `/login` page's "Sign in as
 * dev admin" button, or (b) request `GET /api/auth/web/dev-login` directly
 * in the Playwright browser context and let the `Set-Cookie` response
 * headers land. Chose (a):
 *
 *   - The employee web app's auth is COOKIE-based, not the admin portal's
 *     `localStorage` Bearer token — the cookie's `HttpOnly`/`SameSite=Lax`
 *     attributes and the redirect chain (`/login` -> `GET
 *     /api/auth/web/dev-login` -> 302 to `{frontend_url}/` with
 *     `Set-Cookie: collhive_web_session`) are exactly the seam a browser-level
 *     harness exists to exercise —
 *     `page.goto()` following that chain for real is a more faithful (and
 *     no slower) test than constructing an equivalent `page.request.get()`
 *     call and hoping the cookie jar behaves identically for the page's own
 *     subsequent navigation.
 *   - `proxy.ts` (this app's middleware) redirects any cookie-less request
 *     under `/` to `/login` — so option (b) would still need a page
 *     navigation afterward to actually reach the chat UI, at which point
 *     the button click is the shorter path, not a longer one.
 *   - This mirrors the admin harness's own choice for the identical
 *     decision (`loginAsDevAdmin`'s docstring), so both harnesses answer
 *     "how do you authenticate" the same way for anyone reading both.
 */
export async function loginAsDevAdmin(page: Page): Promise<void> {
  await page.goto("/login");
  await page.getByRole("button", { name: "Sign in as dev admin" }).click();
  // Lands on `/` after the dev-login redirect sets the session cookie —
  // wait for the real chat UI's message textarea (enabled once the WS
  // connects), not just the URL.
  await waitForChatReady(page);
}

/** Escapes *text* for use as a literal inside a RegExp. */
const escapeRegExp = (text: string) => text.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");

/**
 * Every placeholder the composer shows once the chat socket is connected
 * (`ChatScreen.tsx`). a NEW conversation cannot be sent until a
 * persona is selected, so the connected composer reads "Message…" only when
 * a persona is selected (the caller's only persona is pre-selected), "Choose
 * who to talk to above…" when several are connected and none is picked yet,
 * and "No persona to talk to yet" when the caller is connected to none. An
 * OPEN conversation with no reachable persona (e.g. a reload restoring an
 * unpinned automation delivery thread) shows the disabled composer's block
 * notice instead (`conversationPersonaBlockNotice` in @collhive/chat-core;
 * copy points at the re-pick) — including
 * an automation's read-only monitoring conversation (`MONITORING_NOTICE`),
 * so a reload that auto-selects one cannot hang here.
 */
export const CONNECTED_COMPOSER_PLACEHOLDER = new RegExp(
  `^(${[
    "Message…",
    "Choose who to talk to above…",
    "No persona to talk to yet",
    NEVER_SELECTED_NOTICE,
    DROPPED_OUT_NOTICE,
    MONITORING_NOTICE,
  ]
    .map(escapeRegExp)
    .join("|")})$`
);

/**
 * Waits for the chat UI's composer to be connected, whatever the caller's
 * persona connections are. Use `getByPlaceholder("Message…")` instead when
 * the spec needs a persona actually selected (i.e. sending is possible).
 */
export async function waitForChatReady(page: Page): Promise<void> {
  await page.getByPlaceholder(CONNECTED_COMPOSER_PLACEHOLDER).waitFor({ timeout: 60_000 });
}
