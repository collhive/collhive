import { type OAuthPopupResult, openOAuthPopupAndAwaitHandle } from "@collhive/api-client";
import type { McpAuthSkipDetail } from "@collhive/types";

/**
 * The admin's own OAuth connect for an MCP server.
 *
 * A manifest refresh of an OAuth server runs as the calling admin's own
 * token; with none stored the refresh answers 400 with a structured
 * `detail` — `McpAuthSkipDetail`, `code: "needs_admin_oauth_connect"` —
 * and Test connection sets `McpTestResult.needs_admin_oauth_connect`.
 * Either way the page offers "Connect your account", which runs the SAME
 * consent flow the chat uses: `POST /api/admin/tools/mcp-servers/{id}/connect-
 * my-account` returns the authorize URL, the IdP redirects to the backend's
 * `/api/oauth/mcp/{id}/callback`, and its done page posts
 * `{type: "collhive-oauth-callback", success, server_id, claim_handle}` to its
 * opener. nothing is stored until this portal claims the handle
 * as the signed-in admin — `finishOAuthConsent` from @collhive/api-client, the
 * same helper the chat engine uses.
 */

/** The structured refusal on a failed refresh, or null for any other error. */
export function oauthConnectSkipOf(e: unknown): McpAuthSkipDetail | null {
  if (!e || typeof e !== "object" || !("detail" in e)) return null;
  const detail = (e as { detail?: unknown }).detail;
  if (!detail || typeof detail !== "object") return null;
  const { code, message } = detail as { code?: unknown; message?: unknown };
  if (code !== "needs_admin_oauth_connect" || typeof message !== "string") return null;
  return { code, message };
}

const POPUP_NAME_PREFIX = "collhive-mcp-oauth";
const POPUP_FEATURES = "popup,width=600,height=800,top=100,left=100";

/**
 * The popup window name for one prompt instance: the server id plus a
 * nonce, so two prompts (the row's and the Test panel's) never share — and
 * re-navigate — one window, which would orphan the first consent's `state`.
 */
export function oauthPopupName(serverId: string): string {
  return `${POPUP_NAME_PREFIX}-${serverId}-${Math.random().toString(36).slice(2, 10)}`;
}

/**
 * Opens an empty popup window named *name*. Called synchronously from the
 * click handler — before the authorize URL has been fetched — so a
 * browser's popup blocker treats it as user-initiated; `runOAuthPopup`
 * then navigates it. Returns null when the popup was blocked.
 */
export function openBlankOAuthPopup(name: string): Window | null {
  const popup = window.open("", name, POPUP_FEATURES);
  if (!popup || popup.closed) return null;
  return popup;
}

/**
 * Navigates *popup* to *authorizeUrl* and resolves when the consent ends —
 * the shared `openOAuthPopupAndAwaitHandle` (the web chat's loop too): `success: true` with the one-time `claimHandle` on the callback
 * page's message for *serverId* from the callback's own origin, `false` on
 * its failure message or when the popup is closed first. Rejects (closing the
 * popup) for an authorize URL that is not http(s). The caller claims the
 * handle (`finishOAuthConsent`) — until then nothing is stored.
 */
export function runOAuthPopup(
  popup: Window,
  authorizeUrl: string,
  serverId: string
): Promise<OAuthPopupResult> {
  return openOAuthPopupAndAwaitHandle(authorizeUrl, { popup, serverId });
}
