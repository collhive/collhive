"use client";

import { CredentialForm } from "@collhive/chat-ui";
import type { McpServerResponse, McpTestResult } from "@collhive/types";
import { useEffect, useState } from "react";
import { Btn } from "@/app/admin/_components/Btn";

/**
 * The admin-as-a-user credential affordance for a `credential_scope=per_user`
 * `native_mcp` server with `auth_type=static_api_key`. Since
 * a per-user server never uses a stored shared key (one left on
 * a row from before that decision is ignored by the backend), so the gate
 * no longer looks at `has_static_api_key`. Lives inside the MCP Servers "Test
 * Connection" `InlinePanel`, next to `TestResultBadge`.
 *
 * There is no admin-only credential-storage endpoint — an admin is just a
 * user, so this reuses the SAME `PUT /api/me/tokens/{server_id}` /
 * `DELETE /api/me/tokens/{server_id}` calls (and the SAME `CredentialForm`
 * from `@collhive/chat-ui`) the employee-facing chat surfaces already use;
 * the credential is stored as the calling admin's own per-user row, never
 * written to `mcp_servers.static_api_key`.
 *
 * **The gate checks `auth_type` AND `kind`, not just `credential_scope`/
 * `has_static_api_key`.** `credential_scope` is an
 * independent column with no CHECK tying it to `auth_type='static_api_key'`
 * — switching a server away from `static_api_key` (e.g. to `oauth`) leaves
 * `credential_scope='per_user'` behind unless the service resets it (see
 * `backend.services.mcp_servers`'s `_normalize_credential_scope`, the
 * root-cause fix landed alongside this one). Without the `auth_type`/`kind`
 * check here too, that stale combination made this component render
 * "Replace / Remove my credential" for an OAUTH server, and clicking
 * "Remove" called `DELETE /api/me/tokens/{id}` — which deletes WHATEVER
 * `oauth_tokens` row exists for (admin, server), no `auth_type` guard of
 * its own — i.e. the admin's REAL OAuth token, silently. Gating here on
 * `auth_type === "static_api_key" && kind === "native_mcp"` means this
 * component (and therefore the only UI call site of `onRemoveCredential`)
 * structurally never renders for that server, old bad rows included — the
 * "or the UI never calls it" side of the fix, backed by the
 * service-level fix so new rows can't reach the bad state either.
 *
 * Two states, driven entirely by the LAST test result (never a separate
 * "do I have one stored" fetch — `McpTestResult.needs_admin_credential`
 * already says everything the first state needs):
 *   - `needs_admin_credential` — nothing usable is stored (or nothing at
 *     all): render `CredentialForm` inline (no dialog with typed input —
 *     this panel is a plain `InlinePanel` `<section>`, not a `role="dialog"`
 *     tree). Dismiss hides the form (and, since it unmounts `CredentialForm`,
 *     clears whatever was typed) until the next Test Connection run reopens
 *     it — `onDismiss` used to be a no-op, a dead
 *     button `CredentialForm` renders unconditionally.
 *   - any OTHER test result (`reachable`, or a failure that ISN'T
 *     `needs_admin_credential` — e.g. a stored credential that's simply
 *     WRONG and 401s) — a credential IS stored either way, so this always
 *     offers "Replace / Remove my credential" rather than asking again.
 *     This used to key on `reachable` alone, so a
 *     stored-but-wrong credential rendered NOTHING — no way back to
 *     Replace short of disconnecting some other way.
 * No test run yet renders nothing.
 *
 * **The failed-test message distinguishes an auth-shaped failure from any
 * other one.** A stored-but-WRONG
 * credential and a stored-but-fine credential against a server that's
 * simply DOWN both land in the second bullet above (`reachable=false`,
 * `needs_admin_credential=false`) — generalising both to "Your stored
 * credential didn't work." would blame the credential for a plain
 * timeout/connection error. `isAuthShapedFailure` below only calls it
 * out when the upstream server itself rejected the request (HTTP
 * 401/403 — `backend.mcp_client.manifest.fetch_manifest`'s `ManifestFetchError`
 * message, `"tools/list returned HTTP 401 from ..."`); anything else
 * gets the honest, non-accusatory "Test connection failed."
 */
function isAuthShapedFailure(error: string | null | undefined): boolean {
  if (!error) return false;
  return /\b(401|403)\b/.test(error);
}

export function OwnAdminCredentialInline({
  server,
  testResult,
  onSetCredential,
  onRemoveCredential,
}: {
  server: McpServerResponse;
  testResult: McpTestResult | null;
  /** Resolves to an error message string on failure, or void/undefined on success. */
  onSetCredential: (credential: string) => Promise<string | undefined>;
  onRemoveCredential: () => Promise<void>;
}) {
  const [replacing, setReplacing] = useState(false);
  const [removing, setRemoving] = useState(false);
  const [removeError, setRemoveError] = useState<string | null>(null);
  const [dismissed, setDismissed] = useState(false);

  // A fresh Test Connection result (a new object every call — see
  // McpServersPageInner's testConnection) reopens a previously-dismissed
  // CredentialForm; dismissing only ever suppresses THIS result.
  // biome-ignore lint/correctness/useExhaustiveDependencies: reset-on-new-result is deliberate; only testResult's identity matters, nothing inside it is read here
  useEffect(() => {
    setDismissed(false);
  }, [testResult]);

  // auth_type/kind are load-bearing, not redundant
  // with credential_scope: see the module docstring. No has_static_api_key
  // check: a per-user server never uses a stored shared key.
  const isPerUserStaticNative =
    server.auth_type === "static_api_key" &&
    server.kind === "native_mcp" &&
    server.credential_scope === "per_user";
  if (!isPerUserStaticNative) return null;

  async function handleRemove() {
    setRemoving(true);
    setRemoveError(null);
    try {
      await onRemoveCredential();
      setReplacing(false);
    } catch (e) {
      setRemoveError(e instanceof Error ? e.message : "Failed to remove credential");
    } finally {
      setRemoving(false);
    }
  }

  async function handleSubmit(credential: string): Promise<string | undefined> {
    const result = await onSetCredential(credential);
    if (result === undefined) setReplacing(false);
    return result;
  }

  if (testResult?.needs_admin_credential) {
    if (dismissed) return null;
    return (
      <div className="mt-3">
        <CredentialForm
          serverName={server.display_name}
          scheme={(server.credential_scheme as "bearer" | "basic" | "header") ?? "bearer"}
          onSubmit={handleSubmit}
          onDismiss={() => setDismissed(true)}
        />
      </div>
    );
  }

  if (testResult) {
    // Reachable via the admin's own stored credential, or ANY failure
    // that isn't needs_admin_credential (a wrong credential, or the
    // server simply being down) — a credential IS stored either way, so
    // Replace/Remove is the right offer, never "nothing". Which message renders is isAuthShapedFailure's call, not
    // this branch's.
    return (
      <div className="mt-3">
        {replacing ? (
          <CredentialForm
            serverName={server.display_name}
            scheme={(server.credential_scheme as "bearer" | "basic" | "header") ?? "bearer"}
            onSubmit={handleSubmit}
            onDismiss={() => setReplacing(false)}
          />
        ) : (
          <div className="flex items-center gap-2">
            <span className="text-xs" style={{ color: "var(--color-text-muted)" }}>
              {testResult.reachable
                ? "Using your own stored credential."
                : isAuthShapedFailure(testResult.error)
                  ? "Your stored credential didn't work."
                  : "Test connection failed."}
            </span>
            <Btn variant="ghost" size="sm" onClick={() => setReplacing(true)}>
              Replace my credential
            </Btn>
            <Btn variant="ghost" size="sm" disabled={removing} onClick={handleRemove}>
              {removing ? "Removing…" : "Remove my credential"}
            </Btn>
          </div>
        )}
        {removeError && (
          <p className="mt-1.5 text-xs" style={{ color: "var(--color-error)" }}>
            {removeError}
          </p>
        )}
      </div>
    );
  }

  return null;
}
