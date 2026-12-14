"use client";

import type { McpServerCreate, McpServerResponse } from "@collhive/types";
import { Check, Loader2 } from "lucide-react";
import { useState } from "react";
import { Btn } from "@/app/admin/_components/Btn";
import { Input } from "@/app/admin/_components/Input";
import { useClient } from "@/lib/client";

/**
 * The native MCP server create form: Name and Base URL only. Authentication
 * is not chosen here — after registering, the page opens the
 * server's Edit panel, whose Authentication section (`AuthConfigSection`)
 * is the one place `auth_type` is set, so the create request carries no
 * `auth_type` and the server starts with none.
 */
export function NativeServerForm({
  onCreated,
  onCancel,
}: {
  onCreated: (s: McpServerResponse) => void;
  onCancel: () => void;
}) {
  const client = useClient();
  const [form, setForm] = useState<Pick<McpServerCreate, "display_name" | "base_url">>({
    display_name: "",
    base_url: "",
  });
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function submit() {
    if (!form.display_name || !form.base_url) {
      setError("Name and base URL are required.");
      return;
    }
    setSaving(true);
    setError(null);
    try {
      const server = await client.admin.createMcpServer({
        display_name: form.display_name,
        base_url: form.base_url,
      });
      onCreated(server);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Failed to register server");
    } finally {
      setSaving(false);
    }
  }

  return (
    <div>
      <div className="space-y-4">
        <Input
          label="Name"
          id="form-mcp-server-display-name"
          value={form.display_name}
          onChange={(e) => setForm((f) => ({ ...f, display_name: e.target.value }))}
          placeholder="Jira"
        />
        <Input
          label="Base URL"
          id="form-mcp-server-base-url"
          value={form.base_url}
          onChange={(e) => setForm((f) => ({ ...f, base_url: e.target.value }))}
          placeholder="https://mcp.example.com"
        />
      </div>
      {error && (
        <p className="mt-3 text-xs" style={{ color: "var(--color-error)" }}>
          {error}
        </p>
      )}
      <div className="mt-6 flex justify-end gap-3">
        <Btn variant="ghost" onClick={onCancel}>
          Cancel
        </Btn>
        <Btn onClick={submit} disabled={saving}>
          {saving ? <Loader2 size={14} className="animate-spin" /> : <Check size={14} />} Register
        </Btn>
      </div>
    </div>
  );
}
