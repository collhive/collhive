/**
 * LocalToolsTab — shows persistently-granted local MCP server consents with
 * a Revoke button per entry. Rendered inside TokensPanel when the
 * localConsents / onRevokeLocal props are supplied (Electron only).
 */

import type { GrantedLocalConsent } from "@collhive/chat-core";
import { useState } from "react";
import { chatButtonStyle, chatPillStyle } from "../chatControlStyles";

interface Props {
  consents: GrantedLocalConsent[];
  onRevoke: (serverId: string) => Promise<void>;
}

export default function LocalToolsTab({ consents, onRevoke }: Props) {
  const [confirming, setConfirming] = useState<string | null>(null);
  const [revoking, setRevoking] = useState<string | null>(null);

  async function handleRevoke(serverId: string) {
    setRevoking(serverId);
    try {
      await onRevoke(serverId);
    } finally {
      setRevoking(null);
      setConfirming(null);
    }
  }

  if (consents.length === 0) {
    return (
      <div
        style={{
          fontSize: 12,
          color: "var(--color-text-secondary)",
          fontFamily: "var(--font-mono)",
          padding: "8px 0",
          lineHeight: 1.6,
        }}
      >
        No remembered local tool servers.
      </div>
    );
  }

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: 10 }}>
      {consents.map((consent) => (
        <div
          key={consent.serverId}
          style={{
            background: "var(--color-surface)",
            border: "1px solid var(--color-border-dark)",
            padding: "16px",
            display: "flex",
            flexDirection: "column",
            gap: 6,
          }}
        >
          {/* Server name + granted badge */}
          <div
            style={{
              display: "flex",
              alignItems: "center",
              gap: 8,
              justifyContent: "space-between",
            }}
          >
            <span
              style={{
                fontSize: 14,
                fontWeight: 500,
                color: "var(--color-text-primary)",
              }}
            >
              {consent.displayName}
            </span>
            <span style={chatPillStyle("success")}>ALLOWED</span>
          </div>

          {/* Granted at */}
          <div
            style={{
              fontSize: 11,
              fontFamily: "var(--font-mono)",
              color: "var(--color-text-secondary)",
            }}
          >
            Granted {new Date(consent.grantedAt).toLocaleDateString()}
          </div>

          {/* Revoke / confirm row */}
          {confirming === consent.serverId ? (
            <div
              style={{
                display: "flex",
                alignItems: "center",
                gap: 8,
                marginTop: 4,
              }}
            >
              <span
                style={{
                  fontSize: 12,
                  color: "var(--color-text-secondary)",
                  flex: 1,
                }}
              >
                Revoke access for this server?
              </span>
              <button
                type="button"
                onClick={() => setConfirming(null)}
                style={chatButtonStyle("ghost", { small: true })}
              >
                Cancel
              </button>
              <button
                type="button"
                disabled={revoking === consent.serverId}
                onClick={() => void handleRevoke(consent.serverId)}
                style={chatButtonStyle("danger", {
                  small: true,
                  disabled: revoking === consent.serverId,
                })}
              >
                {revoking === consent.serverId ? "Revoking…" : "Revoke"}
              </button>
            </div>
          ) : (
            <div style={{ display: "flex", justifyContent: "flex-end", marginTop: 2 }}>
              <button
                type="button"
                onClick={() => setConfirming(consent.serverId)}
                style={chatButtonStyle("secondary", { small: true })}
              >
                Revoke
              </button>
            </div>
          )}
        </div>
      ))}
    </div>
  );
}
