"use client";

import type { McpServerResponse, OAuthRediscoverResult } from "@collhive/types";
import { Loader2, RefreshCw } from "lucide-react";
import { useState } from "react";
import { Btn } from "@/app/admin/_components/Btn";
import { apiErrorText } from "@/lib/apiErrorText";
import { useClient } from "@/lib/client";
import {
  changeValueText,
  ISSUER_CHANGED_GUIDANCE,
  OAUTH_FIELD_LABELS,
  oauthRefusal,
  SIGN_OUT_WARNING,
} from "./oauthForm";

interface Props {
  server: McpServerResponse;
  /** The OAuth fields hold unsaved edits — the button waits for a save. */
  dirty: boolean;
  onRediscovered: (updated: McpServerResponse) => void;
}

const UNSAVED = "Save or discard your changes first";

/**
 * Re-discover: re-runs OAuth discovery for a server whose
 * settings were discovered, through `POST …/rediscover-oauth`. Only values
 * discovery supplied are updated — never a typed one. Shows what changed
 * inline (no modal), the sign-out warning, and the server's refusals by
 * their `code` — the issuer-changed one with what to do, secret included.
 * Disabled while the form has unsaved edits, so it never silently replaces
 * typed values.
 */
export function OAuthRediscover({ server, dirty, onRediscovered }: Props) {
  const client = useClient();
  const [busy, setBusy] = useState(false);
  const [result, setResult] = useState<OAuthRediscoverResult | null>(null);
  const [error, setError] = useState<{ message: string; issuerChanged: boolean } | null>(null);

  async function rediscover() {
    setBusy(true);
    setError(null);
    setResult(null);
    try {
      const outcome = await client.admin.rediscoverMcpServerOAuth(server.id);
      setResult(outcome);
      onRediscovered(outcome.server);
    } catch (e: unknown) {
      const refusal = oauthRefusal(e);
      setError({
        message: refusal?.message ?? apiErrorText(e, "Re-discover failed"),
        issuerChanged: refusal?.code === "oauth_issuer_changed",
      });
    } finally {
      setBusy(false);
    }
  }

  const muted = { color: "var(--color-text-muted)" };

  if (!server.oauth_discovered_at) {
    return (
      <p className="text-xs" style={muted}>
        Re-discover is available once a value was discovered: clear the authorize and token URLs and
        save.
      </p>
    );
  }

  return (
    <div className="space-y-2">
      <div className="flex items-center gap-3">
        <Btn
          variant="secondary"
          size="sm"
          onClick={rediscover}
          disabled={busy || dirty}
          aria-describedby={dirty ? "oauth-rediscover-unsaved" : "oauth-rediscover-warning"}
          icon={busy ? <Loader2 size={12} className="animate-spin" /> : <RefreshCw size={12} />}
        >
          Re-discover
        </Btn>
        {dirty ? (
          <p id="oauth-rediscover-unsaved" className="text-xs" style={muted}>
            {UNSAVED}
          </p>
        ) : (
          <p id="oauth-rediscover-warning" className="text-xs" style={muted}>
            Updates only discovered values. {SIGN_OUT_WARNING}
          </p>
        )}
      </div>

      <div aria-live="polite">
        {result && (
          <div
            className="rounded-none px-3 py-2 text-xs"
            style={{
              background: "color-mix(in srgb, var(--color-success) 8%, transparent)",
              color: "var(--color-text-secondary)",
            }}
          >
            {result.changes && result.changes.length > 0 ? (
              <ul className="space-y-0.5">
                {result.changes.map((change) => (
                  <li key={change.field}>
                    <span className="font-semibold">
                      {OAUTH_FIELD_LABELS[change.field] ?? change.field}
                    </span>
                    : <span className="break-all">{changeValueText(change.old)}</span> →{" "}
                    <span className="break-all">{changeValueText(change.new)}</span>
                  </li>
                ))}
              </ul>
            ) : (
              <p>Nothing changed — the stored values match the server's metadata.</p>
            )}
            {result.client_registered && (
              <p className="mt-1">A new client was registered automatically.</p>
            )}
            {result.tokens_invalidated && (
              <p className="mt-1" style={{ color: "var(--color-attention)" }}>
                Every employee connected to this server was signed out and will reconnect on next
                use.
              </p>
            )}
          </div>
        )}
      </div>

      {error && (
        <div
          role="alert"
          className="rounded-none px-3 py-2 text-xs"
          style={{
            background: "color-mix(in srgb, var(--color-error) 10%, transparent)",
            color: "var(--color-error)",
          }}
        >
          <p>{error.message}</p>
          {error.issuerChanged && <p className="mt-1">{ISSUER_CHANGED_GUIDANCE}</p>}
        </div>
      )}
    </div>
  );
}
