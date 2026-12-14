import type { McpOAuthRefusal } from "@collhive/types";

/**
 * Pure helpers for the MCP server OAuth form: reading
 * a structured server refusal, comparing scopes, and the labels for the discovered
 * metadata the server returns (`oauth_discovered_fields`,
 * `oauth_token_endpoint_auth_method`). No React, no I/O.
 */

/**
 * A refused OAuth save or Re-discover: the backend's structured
 * `detail` (`McpOAuthRefusal` — `{code, field, message}`), or null when the
 * error carries none (any other refusal keeps a plain string). The form maps
 * on `code` and `field`, never on the English `message`.
 */
export function oauthRefusal(e: unknown): McpOAuthRefusal | null {
  if (!e || typeof e !== "object" || !("detail" in e)) return null;
  const detail = (e as { detail?: unknown }).detail;
  if (!detail || typeof detail !== "object") return null;
  const { code, message } = detail as { code?: unknown; message?: unknown };
  if (typeof code !== "string" || !code.startsWith("oauth_") || typeof message !== "string") {
    return null;
  }
  return detail as McpOAuthRefusal;
}

/** What the admin must do after `oauth_issuer_changed`: the stored secret
 *  was entered for the previous server and is never carried over. */
export const ISSUER_CHANGED_GUIDANCE =
  "Nothing was changed. Enter the Client ID and the Client Secret issued by the new " +
  "authorization server — the stored secret is not carried over — or clear the Client ID " +
  "and save to register CollHive there automatically.";

/** Scopes as typed (space or comma separated) → the list the API takes. */
export function parseScopes(text: string): string[] {
  return text
    .trim()
    .split(/[\s,]+/)
    .filter(Boolean);
}

/** Typed scopes vs stored ones, compared as sets — as the backend does. */
export function sameScopes(text: string, stored: string[] | null | undefined): boolean {
  const typed = new Set(parseScopes(text));
  const saved = new Set(stored ?? []);
  return typed.size === saved.size && [...typed].every((scope) => saved.has(scope));
}

/** How the server authenticates CollHive at the token endpoint, in words. */
export const AUTH_METHOD_LABELS: Record<string, string> = {
  client_secret_post: "Client secret in the request body (client_secret_post)",
  client_secret_basic: "Client secret as HTTP Basic (client_secret_basic)",
  none: "Public client — no secret (none)",
};

/** Labels for `oauth_discovered_fields` and Re-discover's changed fields. */
export const OAUTH_FIELD_LABELS: Record<string, string> = {
  authorize_url: "Authorize URL",
  token_url: "Token URL",
  scopes: "Scopes",
  client_id: "Client ID",
  issuer: "Authorization server",
  resource: "Resource",
  pkce_s256: "PKCE (S256)",
};

/** A Re-discover change value as text. */
export function changeValueText(value: unknown): string {
  if (value === null || value === undefined || value === "") return "(none)";
  if (Array.isArray(value)) return value.length ? value.join(" ") : "(none)";
  if (typeof value === "boolean") return value ? "used" : "not used";
  return String(value);
}

/** The sign-out warning shared by the save and Re-discover paths. */
export const SIGN_OUT_WARNING =
  "Changing the scopes, issuer, token URL or client signs out every employee connected to " +
  "this server — they will need to re-authorise.";
