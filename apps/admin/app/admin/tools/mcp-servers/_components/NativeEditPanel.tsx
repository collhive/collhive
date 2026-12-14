"use client";

import type { McpServerPatch, McpServerResponse } from "@collhive/types";
import { Check, Loader2 } from "lucide-react";
import { useEffect, useState } from "react";
import { Btn } from "@/app/admin/_components/Btn";
import { Input } from "@/app/admin/_components/Input";
import { useClient } from "@/lib/client";

/**
 * `EditServerModal`'s replacement — the inline editor on a
 * native-kind row: Name and Base URL only. Content of the "Edit MCP Server"
 * `InlinePanel`; the caller renders the separate "Authentication" sub-card
 * (`AuthConfigSection`) alongside it, and that sub-card is the one place a
 * server's auth (type, static key, OAuth client, scopes) is edited — this
 * panel carries no auth field and its Save patches `display_name`/`base_url`
 * only.
 */
export function NativeEditPanel({
  server,
  onCancel,
  onSaved,
  onDirtyChange,
}: {
  server: McpServerResponse;
  onCancel: () => void;
  onSaved: (s: McpServerResponse) => void;
  /** Reports "does this form have
   * unsaved changes" up to the caller's own `InlinePanel dirty={...}`, so
   * an accidental Escape mid-edit is a no-op instead of silently
   * discarding typed input (Cancel/Save stay the explicit way out). */
  onDirtyChange?: (dirty: boolean) => void;
}) {
  const client = useClient();

  const [displayName, setDisplayName] = useState(server.display_name);
  const [baseUrl, setBaseUrl] = useState(server.base_url ?? "");

  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const dirty = displayName !== server.display_name || baseUrl !== (server.base_url ?? "");

  // biome-ignore lint/correctness/useExhaustiveDependencies: onDirtyChange's identity is the caller's concern, not a reason to re-fire this report — only the computed `dirty` VALUE should trigger it
  useEffect(() => {
    onDirtyChange?.(dirty);
  }, [dirty]);

  async function submit() {
    if (!displayName.trim() || !baseUrl.trim()) {
      setError("Name and base URL are required.");
      return;
    }
    setSaving(true);
    setError(null);
    try {
      const patch: McpServerPatch = {
        display_name: displayName.trim(),
        base_url: baseUrl.trim(),
      };
      const updated = await client.admin.patchMcpServer(server.id, patch);
      onSaved(updated);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Failed to save server");
    } finally {
      setSaving(false);
    }
  }

  return (
    <div className="space-y-4">
      <Input
        label="Name"
        id="form-edit-server-display-name"
        value={displayName}
        onChange={(e) => setDisplayName(e.target.value)}
        placeholder="Gmail MCP"
      />

      <Input
        label="Base URL"
        id="form-edit-server-base-url"
        value={baseUrl}
        onChange={(e) => setBaseUrl(e.target.value)}
        placeholder="https://mcp.example.com"
      />

      {error && (
        <p className="text-xs" style={{ color: "var(--color-error)" }}>
          {error}
        </p>
      )}

      <div className="flex justify-end gap-2">
        <Btn variant="ghost" size="sm" onClick={onCancel} disabled={saving}>
          Cancel
        </Btn>
        <Btn variant="primary" size="sm" onClick={submit} disabled={saving}>
          {saving ? <Loader2 size={13} className="animate-spin" /> : <Check size={13} />} Save
        </Btn>
      </div>
    </div>
  );
}
