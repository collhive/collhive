"use client";

import { ApiError } from "@collhive/api-client";
import { ConfirmModal } from "@collhive/chat-ui";
import type { ToolAskGrantOut } from "@collhive/types";
import { Loader2 } from "lucide-react";
import { useCallback, useEffect, useState } from "react";
import { Btn } from "@/app/admin/_components/Btn";
import { InlinePanel } from "@/app/admin/_components/InlinePanel";
import { Pill } from "@/app/admin/_components/Pill";
import { useClient } from "@/lib/client";

function errorText(e: unknown, fallback: string): string {
  if (e instanceof ApiError) return e.detail || fallback;
  return e instanceof Error ? e.message : fallback;
}

const WHY_INACTIVE: Record<string, string> = {
  profile: "The user's security profile forbids \"don't ask again\", so they are asked.",
  admin_ask: "An admin set this tool to Ask, so the user is asked.",
};

/**
 * The "Tools this user isn't asked about" panel under a user's row on `/admin/users`:
 * the tools the employee chose "Approve and don't ask again" for, each with Revoke (a yes/no
 * confirm). A grant that is not in force (the profile forbids it, or an admin set the tool to Ask)
 * is muted and says why. A failed revoke shows its error and re-reads the list, so the panel never
 * keeps a row that is already gone (or one that is still there after a half-done attempt).
 */
export function UserToolAskGrantsPanel({
  userId,
  userName,
  onClose,
}: {
  userId: string;
  userName: string;
  onClose: () => void;
}) {
  const client = useClient();
  const [grants, setGrants] = useState<ToolAskGrantOut[]>([]);
  const [loading, setLoading] = useState(true);
  // The first read failed: say so instead of showing an empty list as "no grants".
  const [loadFailed, setLoadFailed] = useState(false);
  const [target, setTarget] = useState<ToolAskGrantOut | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(async () => {
    setGrants(await client.admin.listUserToolAskGrants(userId));
  }, [client, userId]);

  useEffect(() => {
    load()
      .catch((e) => {
        setLoadFailed(true);
        setError(errorText(e, "Failed to load the tools this user isn't asked about"));
      })
      .finally(() => setLoading(false));
  }, [load]);

  async function revoke() {
    if (!target) return;
    setBusy(true);
    try {
      await client.admin.revokeUserToolAskGrant(userId, target.id);
      setTarget(null);
      setError(null);
    } catch (e) {
      setTarget(null);
      setError(errorText(e, "Failed to revoke"));
    } finally {
      setBusy(false);
    }
    // Success or failure, re-read: the list must show what is stored now.
    try {
      await load();
    } catch (e) {
      setError(errorText(e, "Failed to reload the list"));
    }
  }

  return (
    <InlinePanel
      title={`Tools ${userName} isn't asked about`}
      onClose={onClose}
      contentReady={!loading}
    >
      {loading ? (
        <Loader2 size={14} className="animate-spin" aria-label="Loading grants" />
      ) : (
        <div className="flex flex-col gap-3" data-agent-id={`user-ask-grants-panel-${userId}`}>
          {loadFailed ? null : grants.length === 0 ? (
            <p className="text-xs" style={{ color: "var(--color-text-muted)" }}>
              {userName} has not chosen &quot;Approve and don&apos;t ask again&quot; for any tool.
            </p>
          ) : (
            <ul aria-label={`Tools ${userName} isn't asked about`} className="flex flex-col">
              {grants.map((g) => (
                <li
                  key={g.id}
                  data-agent-id={`user-ask-grant-${g.id}`}
                  data-active={g.active}
                  className="flex items-center justify-between gap-3 border-t py-2 text-sm"
                  style={{ borderColor: "var(--color-border-dark)" }}
                >
                  <span className="flex flex-col gap-0.5">
                    <span
                      className="inline-flex items-center gap-2"
                      style={{
                        color: g.active ? "var(--color-text-primary)" : "var(--color-text-muted)",
                      }}
                    >
                      <span>
                        {g.mcp_tool} <span className="text-xs">on {g.server_name}</span>
                      </span>
                      {!g.active && <Pill variant="muted">Not in force</Pill>}
                    </span>
                    {!g.active && (
                      <span className="text-xs" style={{ color: "var(--color-text-muted)" }}>
                        {WHY_INACTIVE[g.inactive_reason ?? ""] ??
                          "The user is asked before this tool runs."}
                      </span>
                    )}
                  </span>
                  <Btn
                    variant="ghost"
                    size="sm"
                    data-agent-id={`user-ask-grant-revoke-${g.id}`}
                    aria-label={`Revoke ${g.mcp_tool} on ${g.server_name}`}
                    onClick={() => {
                      setTarget(g);
                    }}
                    disabled={busy}
                  >
                    Revoke
                  </Btn>
                </li>
              ))}
            </ul>
          )}
          {error && (
            <p role="alert" className="text-xs" style={{ color: "var(--color-error)" }}>
              {error}
            </p>
          )}
        </div>
      )}
      {target && (
        <ConfirmModal
          title="Revoke this choice"
          description={`${userName} will be asked again before ${target.mcp_tool} on ${target.server_name} runs. This is recorded in the audit log.`}
          onCancel={() => setTarget(null)}
          onConfirm={revoke}
          confirmLabel="Revoke"
          busyLabel="Revoking…"
          busy={busy}
          variant="danger"
          maxWidth={400}
          showCloseButton
        />
      )}
    </InlinePanel>
  );
}
