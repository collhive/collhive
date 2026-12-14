"use client";

import { finishOAuthConsent, type OAuthPopupResult } from "@collhive/api-client";
import type { McpServerResponse } from "@collhive/types";
import { KeyRound } from "lucide-react";
import { useRef, useState } from "react";
import { Btn } from "@/app/admin/_components/Btn";
import { apiErrorText } from "@/lib/apiErrorText";
import { useClient } from "@/lib/client";
import { oauthPopupName, openBlankOAuthPopup, runOAuthPopup } from "@/lib/oauthConnect";

/**
 * "Connect your account" for an OAuth MCP server — the OAuth
 * counterpart of `OwnAdminCredentialInline`. Admin-initiated
 * calls to an OAuth server (Refresh Manifest, Test Connection) run as the
 * calling admin's own OAuth token; when they have none the backend says so
 * (`needs_admin_oauth_connect`) and the page renders this prompt.
 *
 * Connecting is the SAME consent flow an employee goes through in chat —
 * no second OAuth implementation: `connectMyMcpAccount` asks the backend
 * for the authorize URL (`begin_consent`), the IdP redirects to the
 * backend's `/api/oauth/mcp/{id}/callback`, whose page posts
 * `collhive-oauth-callback` with a one-time claim handle back to this window;
 * claiming it (`finishOAuthConsent`) stores the token as the
 * admin's own row.
 * The popup is opened blank, synchronously in the click, so a popup
 * blocker lets it through, then pointed at the authorize URL.
 *
 * On success `onConnected` runs — the page retries whichever action asked
 * for the connect; if that retry fails, its error is shown here. A popup
 * closed early, or a failed consent, leaves the prompt in place with a
 * short note. Each prompt instance has its own popup window name. Inline (a `role="status"` block, no
 * dialog and no typed input).
 */
export function OwnAdminOAuthConnect({
  server,
  onConnected,
  onDismiss,
  message,
}: {
  /** An MCP server row, or a service (its id IS its server's id): only the id and name are read. */
  server: Pick<McpServerResponse, "id" | "display_name">;
  /** Replaces the default sentence (a service's Try it asks for a different thing). */
  message?: string;
  /** Retries the refresh or Test connection that needed the connect. */
  onConnected: () => Promise<unknown>;
  onDismiss?: () => void;
}) {
  const client = useClient();
  const [connecting, setConnecting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const popupName = useRef<string | null>(null);

  async function handleConnect() {
    setError(null);
    popupName.current ??= oauthPopupName(server.id);
    const popup = openBlankOAuthPopup(popupName.current);
    if (!popup) {
      setError(
        `Popup blocked. Allow popups for ${window.location.origin} in your browser, then try again.`
      );
      return;
    }
    setConnecting(true);
    try {
      let authorizeUrl: string;
      try {
        ({ authorize_url: authorizeUrl } = await client.admin.connectMyMcpAccount(server.id));
      } catch (e) {
        popup.close();
        setError(apiErrorText(e, "Could not start the connection."));
        return;
      }
      let result: OAuthPopupResult;
      try {
        result = await runOAuthPopup(popup, authorizeUrl, server.id);
      } catch (e) {
        setError(apiErrorText(e, "Could not open the connection."));
        return;
      }
      // The token is stored once this admin claims the handle.
      const outcome = await finishOAuthConsent(
        (handle) => client.claimOAuthConsent(handle),
        result
      );
      if (outcome.status === "not_completed") {
        setError("The connection was not completed. Try again.");
        return;
      }
      if (outcome.status === "claim_failed") {
        setError(outcome.message);
        return;
      }
      try {
        await onConnected();
      } catch (e) {
        setError(apiErrorText(e, "Connected, but the retry failed."));
      }
    } finally {
      setConnecting(false);
    }
  }

  return (
    <div
      role="status"
      data-agent-id={`oauth-connect-prompt-${server.id}`}
      className="mt-3 flex flex-col gap-2 border px-4 py-3 text-xs"
      style={{
        borderColor: "var(--color-border-dark)",
        color: "var(--color-text-primary)",
      }}
    >
      <span className="inline-flex items-center gap-1.5">
        <KeyRound size={13} style={{ color: "var(--color-text-muted)" }} />
        {message ?? `${server.display_name} uses OAuth. Connect your account to load its tools.`}
      </span>
      <div className="flex items-center gap-2">
        <Btn
          variant="primary"
          size="sm"
          data-agent-id={`btn-oauth-connect-${server.id}`}
          disabled={connecting}
          onClick={() => {
            handleConnect().catch(() => {});
          }}
        >
          {connecting ? "Connecting…" : "Connect your account"}
        </Btn>
        {onDismiss && (
          <Btn variant="ghost" size="sm" onClick={onDismiss}>
            Dismiss
          </Btn>
        )}
      </div>
      {error && (
        <p className="text-xs" style={{ color: "var(--color-error)" }}>
          {error}
        </p>
      )}
    </div>
  );
}
