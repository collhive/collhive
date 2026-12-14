import type { GrantedLocalConsent } from "@collhive/chat-core";
import type { MeTokenOut } from "@collhive/types";
import { useState } from "react";
import { chatButtonStyle, chatPillStyle } from "../chatControlStyles";
import ConfirmModal from "./ConfirmModal";
import CredentialForm from "./CredentialForm";
import LocalToolsTab from "./LocalToolsTab";

interface Props {
  tokens: MeTokenOut[];
  loading: boolean;
  onDisconnect: (serverId: string) => Promise<void>;
  onClose: () => void;
  /** Electron-only: list of persistently-granted local MCP consents. */
  localConsents?: GrantedLocalConsent[];
  /** Electron-only: revoke a persistent local MCP consent. */
  onRevokeLocal?: (serverId: string) => Promise<void>;
  /** Replaces a per-user static credential
   * (token.is_static_credential) in place, no Disconnect needed first.
   * Optional so an existing caller/test needs no change; ChatScreen always
   * supplies a real implementation. */
  onSetCredential?: (serverId: string, credential: string) => Promise<string | undefined>;
}

type Tab = "integrations" | "local-tools";

function formatExpiry(expiresAt: string | null, valid: boolean): string {
  if (expiresAt === null) return "No expiry";
  const d = new Date(expiresAt);
  if (Number.isNaN(d.getTime())) return "Unknown";
  return valid ? `Expires ${d.toLocaleDateString()}` : `Expired ${d.toLocaleDateString()}`;
}

/**
 * Built on the shared `ConfirmModal` primitive — the panel
 * itself (tabs + a scrollable list, no single confirm/cancel action pair)
 * supplies its own header/body and an empty footer slot (custom-footer
 * mode, `footer={<div />}`, same pattern `AddServerModal` uses) while
 * getting Escape/focus-trap/focus-restore/`aria-labelledby` for free. The
 * per-row "Disconnect this integration?" confirm below is a plain inline
 * row swap, not its own dialog — out of scope for this migration.
 */
export default function TokensPanel({
  tokens,
  loading,
  onDisconnect,
  onClose,
  localConsents,
  onRevokeLocal,
  onSetCredential,
}: Props) {
  const [confirming, setConfirming] = useState<string | null>(null);
  const [disconnecting, setDisconnecting] = useState<string | null>(null);
  const [replacing, setReplacing] = useState<string | null>(null);

  // Show tabs only when local consent props are supplied (Electron).
  const showTabs = localConsents !== undefined && onRevokeLocal !== undefined;
  const [activeTab, setActiveTab] = useState<Tab>("integrations");

  async function handleReplace(serverId: string, credential: string): Promise<string | undefined> {
    const result = await onSetCredential?.(serverId, credential);
    if (result === undefined) {
      // Success (the undefined sentinel) — close the form so the just-typed
      // secret leaves the field, matching how the in-chat CredentialForm's
      // own turn disappears on a successful submit (a successful Replace used to leave the form
      // open with no success signal).
      setReplacing(null);
    }
    return result;
  }

  async function handleDisconnect(serverId: string) {
    setDisconnecting(serverId);
    try {
      await onDisconnect(serverId);
    } finally {
      setDisconnecting(null);
      setConfirming(null);
    }
  }

  const tabButtonStyle = (active: boolean): React.CSSProperties => ({
    background: "none",
    border: "none",
    borderBottom: active ? "2px solid var(--color-accent-text)" : "2px solid transparent",
    color: active ? "var(--color-accent-text)" : "var(--color-text-secondary)",
    cursor: "pointer",
    fontSize: 13,
    fontFamily: "inherit",
    padding: "6px 0",
    marginRight: 16,
    transition: "color 0.15s, border-color 0.15s",
  });

  return (
    <ConfirmModal
      title="Connected Integrations"
      onCancel={onClose}
      showCloseButton
      maxWidth={440}
      footer={<div />}
    >
      {/* Tab bar — shown only when local consent props are supplied */}
      {showTabs && (
        <div
          style={{
            display: "flex",
            borderBottom: "1px solid var(--color-border-dark)",
            marginBottom: 8,
          }}
        >
          <button
            type="button"
            style={tabButtonStyle(activeTab === "integrations")}
            onClick={() => setActiveTab("integrations")}
          >
            Integrations
          </button>
          <button
            type="button"
            style={tabButtonStyle(activeTab === "local-tools")}
            onClick={() => setActiveTab("local-tools")}
          >
            Local Tools
          </button>
        </div>
      )}

      {/* Content — ConfirmModal's own scroll region already provides the scroll containment; a second,
          inner scroller here was redundant. */}
      <div>
        {/* Local Tools tab */}
        {showTabs && activeTab === "local-tools" ? (
          <LocalToolsTab consents={localConsents} onRevoke={onRevokeLocal} />
        ) : loading ? (
          <div
            style={{
              fontSize: 12,
              color: "var(--color-text-secondary)",
              fontFamily: "var(--font-mono)",
              padding: "8px 0",
            }}
          >
            Loading…
          </div>
        ) : tokens.length === 0 ? (
          <div
            style={{
              fontSize: 12,
              color: "var(--color-text-secondary)",
              fontFamily: "var(--font-mono)",
              padding: "8px 0",
              lineHeight: 1.6,
            }}
          >
            No connected integrations.
          </div>
        ) : (
          <div style={{ display: "flex", flexDirection: "column", gap: 10 }}>
            {tokens.map((token) => (
              <div
                key={token.mcp_server_id}
                style={{
                  background: "var(--color-surface)",
                  border: "1px solid var(--color-border-dark)",
                  padding: "16px",
                  display: "flex",
                  flexDirection: "column",
                  gap: 6,
                }}
              >
                {/* Name + status badge */}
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
                    {token.server_display_name}
                  </span>
                  <span style={chatPillStyle(token.valid ? "success" : "error")}>
                    {token.valid ? "CONNECTED" : "EXPIRED"}
                  </span>
                </div>

                {/* Scopes */}
                {token.scopes.length > 0 && (
                  <div style={{ display: "flex", flexWrap: "wrap", gap: 4 }}>
                    {token.scopes.map((scope) => (
                      <span
                        key={scope}
                        style={{
                          fontSize: 10,
                          fontFamily: "var(--font-mono)",
                          padding: "1px 6px",
                          background:
                            "color-mix(in srgb, var(--color-text-primary) 6%, transparent)",
                          color: "var(--color-text-secondary)",
                        }}
                      >
                        {scope}
                      </span>
                    ))}
                  </div>
                )}

                {/* Expiry */}
                <div
                  style={{
                    fontSize: 11,
                    fontFamily: "var(--font-mono)",
                    color: "var(--color-text-secondary)",
                  }}
                >
                  {formatExpiry(token.expires_at, token.valid)}
                </div>

                {/* Replace credential —
                    a per-user static credential row only; a real OAuth
                    token has no equivalent "replace" concept. */}
                {token.is_static_credential && replacing === token.mcp_server_id && (
                  <div style={{ marginTop: 4 }}>
                    <CredentialForm
                      serverName={token.server_display_name}
                      scheme={
                        (token.credential_scheme as "bearer" | "basic" | "header" | null) ??
                        "bearer"
                      }
                      onSubmit={(credential) => handleReplace(token.mcp_server_id, credential)}
                      onDismiss={() => setReplacing(null)}
                    />
                  </div>
                )}

                {/* Disconnect / confirm row */}
                {confirming === token.mcp_server_id ? (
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
                      Disconnect this integration?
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
                      disabled={disconnecting === token.mcp_server_id}
                      onClick={() => void handleDisconnect(token.mcp_server_id)}
                      style={chatButtonStyle("danger", {
                        small: true,
                        disabled: disconnecting === token.mcp_server_id,
                      })}
                    >
                      {disconnecting === token.mcp_server_id ? "Disconnecting…" : "Disconnect"}
                    </button>
                  </div>
                ) : (
                  !(token.is_static_credential && replacing === token.mcp_server_id) && (
                    <div
                      style={{
                        display: "flex",
                        justifyContent: "flex-end",
                        gap: 8,
                        marginTop: 2,
                      }}
                    >
                      {token.is_static_credential && (
                        <button
                          type="button"
                          onClick={() => setReplacing(token.mcp_server_id)}
                          style={chatButtonStyle("secondary", { small: true })}
                        >
                          Replace
                        </button>
                      )}
                      <button
                        type="button"
                        onClick={() => setConfirming(token.mcp_server_id)}
                        style={chatButtonStyle("secondary", { small: true })}
                      >
                        Disconnect
                      </button>
                    </div>
                  )
                )}
              </div>
            ))}
          </div>
        )}
      </div>
    </ConfirmModal>
  );
}
