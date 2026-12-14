import type { CollHiveClient } from "@collhive/api-client";
import {
  TOOL_ASK_GRANTS_EMPTY,
  TOOL_ASK_GRANTS_INACTIVE_NOTE,
  TOOL_ASK_GRANTS_INTRO,
  TOOL_ASK_GRANTS_LOAD_ERROR,
  TOOL_ASK_GRANTS_REVOKE_ALL_CONFIRM,
  TOOL_ASK_GRANTS_REVOKE_ALL_LABEL,
  TOOL_ASK_GRANTS_REVOKE_ERROR,
  TOOL_ASK_GRANTS_REVOKE_LABEL,
  TOOL_ASK_GRANTS_TITLE,
} from "@collhive/chat-core";
import type { ToolAskGrantOut } from "@collhive/types";
import { useCallback, useEffect, useState } from "react";
import { apiErrorMessage } from "../apiError";
import { chatButtonStyle } from "../chatControlStyles";
import ConfirmModal from "./ConfirmModal";

interface Props {
  client: CollHiveClient;
  onClose: () => void;
}

const mutedText = {
  fontSize: 12,
  color: "var(--color-text-secondary)",
  fontFamily: "var(--font-mono)",
  lineHeight: 1.6,
} as const;

/**
 * "Tools I'm not asked about": the employee's own "Approve and
 * don't ask again" grants, each with Revoke, plus Revoke all (inline confirm).
 * A grant the workspace currently ignores (`active` false: the security profile
 * forbids it) is shown muted with a note. Names are plain text. Reached from the
 * settings menu; same modal shell as the Connected Integrations panel.
 */
export default function ToolAskGrantsPanel({ client, onClose }: Props) {
  const [grants, setGrants] = useState<ToolAskGrantOut[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [confirmingAll, setConfirmingAll] = useState(false);

  const load = useCallback(async () => {
    try {
      setGrants(await client.listMyToolAskGrants());
      setError(null);
    } catch (e) {
      setError(apiErrorMessage(e, TOOL_ASK_GRANTS_LOAD_ERROR));
      setGrants((g) => g ?? []);
    }
  }, [client]);

  useEffect(() => {
    void load();
  }, [load]);

  async function run(action: () => Promise<void>) {
    setBusy(true);
    try {
      await action();
      await load();
    } catch (e) {
      // The list may be stale (e.g. already revoked elsewhere, so a retry would
      // 404 forever): re-read it, then keep showing the error.
      const message = apiErrorMessage(e, TOOL_ASK_GRANTS_REVOKE_ERROR);
      await load();
      setError(message);
    } finally {
      setBusy(false);
      setConfirmingAll(false);
    }
  }

  return (
    <ConfirmModal
      title={TOOL_ASK_GRANTS_TITLE}
      onCancel={onClose}
      showCloseButton
      maxWidth={480}
      footer={<div />}
    >
      <div data-testid="tool-ask-grants">
        <div style={{ ...mutedText, fontFamily: "inherit", marginBottom: 10 }}>
          {TOOL_ASK_GRANTS_INTRO}
        </div>
        {error && (
          <div role="alert" style={{ ...mutedText, color: "var(--color-error-on-elevated)" }}>
            {error}
          </div>
        )}
        {grants === null ? (
          <div style={mutedText}>Loading…</div>
        ) : grants.length === 0 ? (
          <div data-testid="tool-ask-grants-empty" style={mutedText}>
            {TOOL_ASK_GRANTS_EMPTY}
          </div>
        ) : (
          <>
            <ul
              style={{
                listStyle: "none",
                margin: 0,
                padding: 0,
                display: "flex",
                flexDirection: "column",
                gap: 8,
              }}
            >
              {grants.map((g) => {
                const active = g.active !== false;
                return (
                  <li
                    key={g.id}
                    data-testid="tool-ask-grant"
                    data-active={active ? "true" : "false"}
                    style={{
                      display: "flex",
                      alignItems: "center",
                      gap: 12,
                      padding: "10px 12px",
                      background: "var(--color-surface)",
                      border: "1px solid var(--color-border-dark)",
                      opacity: active ? 1 : 0.65,
                    }}
                  >
                    <div style={{ flex: 1, minWidth: 0, overflowWrap: "anywhere" }}>
                      <div
                        style={{
                          fontSize: 13,
                          fontWeight: 500,
                          color: active
                            ? "var(--color-text-primary)"
                            : "var(--color-text-secondary)",
                        }}
                      >
                        {g.mcp_tool}
                      </div>
                      <div style={mutedText}>on {g.server_name}</div>
                      {!active && <div style={mutedText}>{TOOL_ASK_GRANTS_INACTIVE_NOTE}</div>}
                    </div>
                    <button
                      type="button"
                      aria-label={`${TOOL_ASK_GRANTS_REVOKE_LABEL} ${g.mcp_tool} on ${g.server_name}`}
                      disabled={busy}
                      onClick={() => void run(() => client.revokeMyToolAskGrant(g.id))}
                      style={chatButtonStyle("secondary", { small: true, disabled: busy })}
                    >
                      {TOOL_ASK_GRANTS_REVOKE_LABEL}
                    </button>
                  </li>
                );
              })}
            </ul>
            <div style={{ display: "flex", justifyContent: "flex-end", gap: 8, marginTop: 12 }}>
              {confirmingAll ? (
                <>
                  <span style={{ ...mutedText, fontFamily: "inherit", flex: 1 }}>
                    {TOOL_ASK_GRANTS_REVOKE_ALL_CONFIRM}
                  </span>
                  <button
                    type="button"
                    onClick={() => setConfirmingAll(false)}
                    style={chatButtonStyle("ghost", { small: true })}
                  >
                    Cancel
                  </button>
                  <button
                    type="button"
                    disabled={busy}
                    onClick={() => void run(() => client.revokeAllMyToolAskGrants())}
                    style={chatButtonStyle("danger", { small: true, disabled: busy })}
                  >
                    {TOOL_ASK_GRANTS_REVOKE_ALL_LABEL}
                  </button>
                </>
              ) : (
                <button
                  type="button"
                  disabled={busy}
                  onClick={() => setConfirmingAll(true)}
                  style={chatButtonStyle("secondary", { small: true, disabled: busy })}
                >
                  {TOOL_ASK_GRANTS_REVOKE_ALL_LABEL}
                </button>
              )}
            </div>
          </>
        )}
      </div>
    </ConfirmModal>
  );
}
