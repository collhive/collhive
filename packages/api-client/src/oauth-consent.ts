/**
 * The client half of the MCP OAuth consent claim — one place for
 * every app (web chat, desktop, mobile and the admin portal).
 *
 * The backend's consent callback stores no token. It hands a one-time claim
 * handle to the window that completed the consent, and the app that STARTED
 * the consent claims it with an authenticated call; the token is stored only
 * for the user who started it. Each platform only gets the handle out of its
 * own consent window:
 *
 * - web chat and admin: the callback page posts
 *   `{type: "collhive-oauth-callback", success, server_id, claim_handle}` to its
 *   opener (only to CollHive's own origins) — `readOAuthCallbackMessage`;
 * - desktop: the main process reads the URL its own consent window lands on —
 *   `claimHandleFromUrl`;
 * - mobile: the auth session's return URL — `claimHandleFromUrl`.
 *
 * Then `finishOAuthConsent` claims it, the same way everywhere.
 */

import { ApiError } from "./types";

/** The `type` of the callback page's postMessage (backend/constants.py). */
export const OAUTH_CALLBACK_MESSAGE_TYPE = "collhive-oauth-callback";
/** The fragment parameter carrying the claim handle (backend/constants.py). */
export const OAUTH_CLAIM_PARAM = "collhive_claim";

/** What a platform's consent window reports back. */
export interface OAuthPopupResult {
  closed: true;
  /** The consent completed at the IdP and the callback handed out a handle. */
  success: boolean;
  /** The one-time claim handle — required for the connection to be stored. */
  claimHandle?: string | null;
}

/**
 * Reads a callback page's postMessage payload. Returns null when *data* is
 * not a consent callback (or is one for a server other than *serverId*, when
 * that is known); the caller has already checked the event's origin.
 */
export function readOAuthCallbackMessage(
  data: unknown,
  serverId: string | null
): { success: boolean; claimHandle: string | null } | null {
  if (!data || typeof data !== "object") return null;
  const msg = data as {
    type?: unknown;
    success?: unknown;
    server_id?: unknown;
    claim_handle?: unknown;
  };
  if (msg.type !== OAUTH_CALLBACK_MESSAGE_TYPE) return null;
  if (serverId && msg.server_id !== serverId) return null;
  const claimHandle =
    typeof msg.claim_handle === "string" && msg.claim_handle ? msg.claim_handle : null;
  return { success: msg.success === true && claimHandle !== null, claimHandle };
}

/** The claim handle in a callback URL's fragment (`#collhive_claim=…`), or null. */
export function claimHandleFromUrl(url: string): string | null {
  try {
    const hash = new URL(url).hash.replace(/^#/, "");
    return new URLSearchParams(hash).get(OAUTH_CLAIM_PARAM) || null;
  } catch {
    return null;
  }
}

/** The callback's `redirect_uri` an authorize URL carries, parsed, or null. */
function redirectUriOf(authorizeUrl: string): URL | null {
  try {
    const redirectUri = new URL(authorizeUrl).searchParams.get("redirect_uri");
    return redirectUri ? new URL(redirectUri) : null;
  } catch {
    return null;
  }
}

/** The MCP server id in an authorize URL's `redirect_uri`
 * (`…/api/oauth/mcp/{id}/callback`), or null. */
export function oauthServerIdFromAuthorizeUrl(authorizeUrl: string): string | null {
  const m = redirectUriOf(authorizeUrl)?.pathname.match(/\/oauth\/mcp\/([0-9a-f-]+)\/callback$/);
  return m?.[1] ?? null;
}

/** The origin the callback (and so its postMessage) is served from — the
 * authorize URL's own `redirect_uri`, built by the backend from its public URL. */
export function oauthCallbackOrigin(authorizeUrl: string): string | null {
  return redirectUriOf(authorizeUrl)?.origin ?? null;
}

/** Only an http(s) authorize URL is ever loaded into a consent popup —
 * never a `javascript:` or `data:` URL, which would run in a window this
 * origin opened (defence in depth: the URL comes from our own backend). */
function isHttpUrl(url: string): boolean {
  try {
    const { protocol } = new URL(url);
    return protocol === "https:" || protocol === "http:";
  } catch {
    return false;
  }
}

const DEFAULT_POPUP_FEATURES = "popup,width=600,height=800,top=100,left=100";
const POPUP_CLOSED_POLL_MS = 500;

export interface OAuthPopupOptions {
  /** A window the caller already opened (the admin portal opens it blank,
   * synchronously in the click, so a popup blocker lets it through); it is
   * navigated to the authorize URL. Without one, the helper opens it. */
  popup?: Window;
  /** `window.open` features when the helper opens the popup itself. */
  features?: string;
  /** The rejection message when the browser blocks the popup. */
  blockedMessage?: string;
  /** The server whose callback counts. Default: read from the authorize
   * URL's redirect_uri (null there: any server's). */
  serverId?: string | null;
  /** The callback page's origin when the authorize URL has no readable
   * redirect_uri (e.g. the web app's backend origin); otherwise no message
   * is accepted. */
  fallbackOrigin?: string;
}

/**
 * Opens (or navigates) the consent popup at *authorizeUrl* and resolves when
 * the consent ends — the web chat and admin portal's one popup-and-message
 * loop. Resolves `{success: true, claimHandle}` on the callback
 * page's message — accepted only from the callback's own origin (the
 * authorize URL's `redirect_uri`) and for the server — `{success: false}` on
 * its failure message or when the popup closes first. Rejects for a non-http(s)
 * authorize URL (closing a supplied popup) or a blocked popup. The caller
 * then claims the handle with `finishOAuthConsent`.
 */
export function openOAuthPopupAndAwaitHandle(
  authorizeUrl: string,
  opts: OAuthPopupOptions = {}
): Promise<OAuthPopupResult> {
  if (!isHttpUrl(authorizeUrl)) {
    opts.popup?.close();
    return Promise.reject(new Error("Refused to open a non-http(s) authorize URL."));
  }
  let popup: Window | null;
  if (opts.popup) {
    popup = opts.popup;
  } else {
    popup = window.open(authorizeUrl, "_blank", opts.features ?? DEFAULT_POPUP_FEATURES);
    if (!popup || popup.closed) {
      return Promise.reject(new Error(opts.blockedMessage ?? "Popup blocked."));
    }
  }
  const win: Window = popup;
  const serverId =
    opts.serverId !== undefined ? opts.serverId : oauthServerIdFromAuthorizeUrl(authorizeUrl);
  const expectedOrigin = oauthCallbackOrigin(authorizeUrl) ?? opts.fallbackOrigin ?? null;
  return new Promise((resolve) => {
    let settled = false;
    function finish(result: OAuthPopupResult) {
      if (settled) return;
      settled = true;
      clearInterval(poll);
      window.removeEventListener("message", onMessage);
      resolve(result);
    }
    function onMessage(event: MessageEvent) {
      if (expectedOrigin === null || event.origin !== expectedOrigin) return;
      const message = readOAuthCallbackMessage(event.data, serverId);
      if (message) finish({ closed: true, ...message });
    }
    const poll = setInterval(() => {
      if (win.closed) finish({ closed: true, success: false });
    }, POPUP_CLOSED_POLL_MS);
    window.addEventListener("message", onMessage);
    if (opts.popup) win.location.href = authorizeUrl;
  });
}

export type OAuthConsentOutcome =
  | { status: "connected" }
  /** The window closed, or the consent was declined or failed at the IdP. */
  | { status: "not_completed" }
  /** The consent completed but storing it failed — say so; retrying is safe. */
  | { status: "claim_failed"; message: string };

const CLAIM_FAILED =
  "The connection could not be finished. Try again — if this keeps happening, update the app.";

/** The refusal's own message (`detail.message`), else the default. */
function claimErrorMessage(e: unknown): string {
  if (e instanceof ApiError) {
    const detail = e.detail as unknown;
    if (detail && typeof detail === "object") {
      const message = (detail as { message?: unknown }).message;
      if (typeof message === "string" && message) return message;
    }
  }
  return CLAIM_FAILED;
}

/**
 * Finishes a consent from what the platform's window reported: claims the
 * handle with *claim* (the client's `claimOAuthConsent`) so the token is stored
 * as the calling user's own. Never throws.
 */
export async function finishOAuthConsent(
  claim: (handle: string) => Promise<unknown>,
  result: { success: boolean; claimHandle?: string | null }
): Promise<OAuthConsentOutcome> {
  if (!result.success) return { status: "not_completed" };
  if (!result.claimHandle) return { status: "claim_failed", message: CLAIM_FAILED };
  try {
    await claim(result.claimHandle);
    return { status: "connected" };
  } catch (e) {
    return { status: "claim_failed", message: claimErrorMessage(e) };
  }
}
