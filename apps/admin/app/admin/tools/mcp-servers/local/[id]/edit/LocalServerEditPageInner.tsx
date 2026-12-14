"use client";

import type { LocalMcpServerPatch, LocalMcpServerResponse } from "@collhive/types";
import { Loader2 } from "lucide-react";
import { useRouter } from "next/navigation";
import { useEffect, useState } from "react";
import { Input } from "@/app/admin/_components/Input";
import { PageHeader } from "@/app/admin/_components/PageHeader";
import { StickySaveBar } from "@/app/admin/_components/StickySaveBar";
import { DiscoveredToolsSection } from "@/app/admin/tools/local-mcp-servers/_components/DiscoveredToolsSection";
import { useClient } from "@/lib/client";

const labelClass = "mb-1.5 block text-xs font-semibold uppercase tracking-wider";
const labelStyle = { color: "var(--color-text-muted)" };
const textareaClass =
  "w-full rounded-none px-3.5 py-2.5 font-mono text-sm text-[var(--color-text-primary)] outline-none";
const textareaStyle = {
  background: "color-mix(in srgb, var(--color-text-primary) 4%, transparent)",
  border: "1px solid var(--color-border-dark)",
  resize: "vertical" as const,
  minHeight: "80px",
};

/**
 * `EditLocalServerModal`'s replacement
 * — a dedicated route (`/admin/tools/mcp-servers/local/[id]/edit`), not an
 * inline panel: the real field set (Display Name, Command, Args,
 * Environment Variables JSON, Declared Manifest JSON, discovered tools,
 * Enabled) is too large for a table-row panel without overflowing.
 * Fields/labels match the modal, except that the read-only "Name:" line is
 * gone (the display name is the server's only name).
 *
 * **`PageHeader`, not a hand-rolled `<h1>` + its own mini breadcrumb**
 *the "MCP Servers › {display_name}"
 * text this page used to render above its own `<h1>` is deleted —
 * `AdminShell`'s own top-bar breadcrumb now shows the same second level
 * for free once this page publishes a title via `PageHeader`. The
 * published title is the static "Edit Local MCP Server" (matching every
 * other admin breadcrumb's action-describing wording — "New user"), not the removed crumb's per-server `display_name` — a
 * deliberate choice, not an oversight: the "Name:" line right below the
 * header (now `PageHeader`'s own `description` slot) still names the
 * specific server.
 */
export function LocalServerEditPageInner({ localServerId }: { localServerId: string }) {
  const client = useClient();
  const router = useRouter();

  const [server, setServer] = useState<LocalMcpServerResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState<string | null>(null);

  const [displayName, setDisplayName] = useState("");
  const [command, setCommand] = useState("");
  const [argsText, setArgsText] = useState("");
  const [envText, setEnvText] = useState("");
  const [manifestText, setManifestText] = useState("{}");
  const [enabled, setEnabled] = useState(true);
  const [dirty, setDirty] = useState(false);
  const [envError, setEnvError] = useState<string | null>(null);
  const [manifestError, setManifestError] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let cancelled = false;
    client.admin
      .getLocalMcpServer(localServerId)
      .then((s) => {
        if (cancelled) return;
        setServer(s);
        setDisplayName(s.display_name);
        setCommand(s.command);
        setArgsText(s.args.join("\n"));
        setEnvText(s.env ? JSON.stringify(s.env, null, 2) : "");
        setManifestText(JSON.stringify(s.declared_manifest, null, 2));
        setEnabled(s.enabled);
      })
      .catch((e) => {
        if (!cancelled) setLoadError(e instanceof Error ? e.message : "Failed to load server");
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [client, localServerId]);

  function markDirty() {
    setDirty(true);
  }

  function parseEnv(): { [key: string]: string } | null | false {
    const trimmed = envText.trim();
    if (!trimmed) return null;
    try {
      const parsed = JSON.parse(trimmed);
      if (typeof parsed !== "object" || parsed === null || Array.isArray(parsed)) {
        setEnvError('Must be a JSON object e.g. {"KEY": "value"}');
        return false;
      }
      for (const v of Object.values(parsed)) {
        if (typeof v !== "string") {
          setEnvError("All values must be strings");
          return false;
        }
      }
      setEnvError(null);
      return parsed as { [key: string]: string };
    } catch {
      setEnvError("Invalid JSON");
      return false;
    }
  }

  function parseManifest(): { [key: string]: unknown } | false {
    const trimmed = manifestText.trim();
    if (!trimmed || trimmed === "{}") {
      setManifestError(null);
      return {};
    }
    try {
      const parsed = JSON.parse(trimmed);
      if (typeof parsed !== "object" || parsed === null || Array.isArray(parsed)) {
        setManifestError("Must be a JSON object");
        return false;
      }
      setManifestError(null);
      return parsed as { [key: string]: unknown };
    } catch {
      setManifestError("Invalid JSON");
      return false;
    }
  }

  async function submit() {
    if (!displayName.trim() || !command.trim()) {
      setError("Display name and command are required.");
      return;
    }
    const parsedEnv = parseEnv();
    if (parsedEnv === false) return;
    const parsedManifest = parseManifest();
    if (parsedManifest === false) return;

    const args = argsText
      .split("\n")
      .map((s) => s.trim())
      .filter(Boolean);

    const patch: LocalMcpServerPatch = {
      display_name: displayName.trim(),
      command: command.trim(),
      args,
      env: parsedEnv,
      declared_manifest: parsedManifest,
      enabled,
    };

    setSaving(true);
    setError(null);
    try {
      await client.admin.patchLocalMcpServer(localServerId, patch);
      router.push(`/admin/tools/mcp-servers?server=${localServerId}`);
    } catch (e) {
      const msg = e instanceof Error ? e.message : "Failed to save server";
      if (
        msg.includes("422") ||
        msg.toLowerCase().includes("blank") ||
        msg.toLowerCase().includes("command")
      ) {
        setError("Command must not be blank.");
      } else {
        setError(msg);
      }
    } finally {
      setSaving(false);
    }
  }

  if (loading) {
    return (
      <div className="flex flex-1 items-center justify-center">
        <Loader2 size={24} className="animate-spin" style={{ color: "var(--color-text-muted)" }} />
      </div>
    );
  }

  if (!server) {
    return (
      <div className="flex-1 p-8 text-sm" style={{ color: "var(--color-error)" }}>
        {loadError ?? "Server not found."}
      </div>
    );
  }

  return (
    <div className="flex flex-1 flex-col overflow-y-auto">
      <div className="flex-1 p-8">
        <div className="mx-auto w-full" style={{ maxWidth: 1180 }}>
          <PageHeader title="Edit Local MCP Server" />

          <div className="grid gap-6" style={{ gridTemplateColumns: "1fr 1fr" }}>
            <div className="flex flex-col gap-4">
              <Input
                label="Name"
                id="form-edit-local-server-display-name"
                value={displayName}
                onChange={(e) => {
                  setDisplayName(e.target.value);
                  markDirty();
                }}
                placeholder="My Local MCP"
              />

              <Input
                label="Command"
                id="form-edit-local-server-command"
                value={command}
                onChange={(e) => {
                  setCommand(e.target.value);
                  markDirty();
                }}
                placeholder="npx"
              />

              <div>
                <label
                  className={labelClass}
                  style={labelStyle}
                  htmlFor="form-edit-local-server-args"
                >
                  Args (one per line)
                </label>
                <textarea
                  id="form-edit-local-server-args"
                  data-agent-id="form-edit-local-server-args"
                  className={textareaClass}
                  style={textareaStyle}
                  value={argsText}
                  onChange={(e) => {
                    setArgsText(e.target.value);
                    markDirty();
                  }}
                  placeholder={"-y\n@modelcontextprotocol/server-filesystem\n/path/to/dir"}
                />
              </div>

              <div>
                <label
                  className={labelClass}
                  style={labelStyle}
                  htmlFor="form-edit-local-server-env"
                >
                  Environment Variables (JSON object)
                </label>
                <textarea
                  id="form-edit-local-server-env"
                  data-agent-id="form-edit-local-server-env"
                  className={textareaClass}
                  style={{
                    ...textareaStyle,
                    border: envError
                      ? "1px solid var(--color-error)"
                      : "1px solid var(--color-border-dark)",
                  }}
                  value={envText}
                  onChange={(e) => {
                    setEnvText(e.target.value);
                    setEnvError(null);
                    markDirty();
                  }}
                  placeholder={'{"API_KEY": "secret", "DEBUG": "true"}'}
                />
                {envError && (
                  <p className="mt-1 text-xs" style={{ color: "var(--color-error)" }}>
                    {envError}
                  </p>
                )}
              </div>
            </div>

            <div className="flex flex-col gap-4">
              <div>
                <label
                  className={labelClass}
                  style={labelStyle}
                  htmlFor="form-edit-local-server-manifest"
                >
                  Declared Manifest (JSON object)
                </label>
                <textarea
                  id="form-edit-local-server-manifest"
                  data-agent-id="form-edit-local-server-manifest"
                  className={textareaClass}
                  style={{
                    ...textareaStyle,
                    border: manifestError
                      ? "1px solid var(--color-error)"
                      : "1px solid var(--color-border-dark)",
                    minHeight: "100px",
                  }}
                  value={manifestText}
                  onChange={(e) => {
                    setManifestText(e.target.value);
                    setManifestError(null);
                    markDirty();
                  }}
                  placeholder={"{tools: [...]}"}
                />
                {manifestError && (
                  <p className="mt-1 text-xs" style={{ color: "var(--color-error)" }}>
                    {manifestError}
                  </p>
                )}
                <p className="mt-1.5 text-xs" style={{ color: "var(--color-text-muted)" }}>
                  Optional static manifest (tools list) for servers that cannot be auto-discovered.
                </p>
              </div>

              <DiscoveredToolsSection
                server={server}
                onPromoted={(updated) => {
                  setServer(updated);
                  setManifestText(JSON.stringify(updated.declared_manifest, null, 2));
                }}
              />

              <div
                className="flex items-center gap-3 rounded-none border p-4"
                style={{
                  background: "color-mix(in srgb, var(--color-text-primary) 2%, transparent)",
                  borderColor: "var(--color-border-dark)",
                }}
              >
                <button
                  type="button"
                  role="switch"
                  aria-checked={enabled}
                  onClick={() => {
                    setEnabled((v) => !v);
                    markDirty();
                  }}
                  className="relative inline-flex h-5 w-9 shrink-0 cursor-pointer rounded-full transition-colors"
                  style={{
                    background: enabled
                      ? "var(--color-success)"
                      : "color-mix(in srgb, var(--color-text-primary) 12%, transparent)",
                  }}
                >
                  <span
                    className="inline-block h-4 w-4 translate-y-0.5 rounded-full bg-white shadow transition-transform"
                    style={{ transform: `translateX(${enabled ? "18px" : "2px"})` }}
                  />
                </button>
                <span className="text-sm" style={{ color: "var(--color-text-secondary)" }}>
                  Enabled
                </span>
              </div>
            </div>
          </div>

          {error && (
            <p className="mt-4 text-xs" style={{ color: "var(--color-error)" }}>
              {error}
            </p>
          )}
        </div>
      </div>

      <StickySaveBar
        dirty={dirty}
        saving={saving}
        onCancel={() => router.push(`/admin/tools/mcp-servers?server=${localServerId}`)}
        onSave={submit}
        cancelAlwaysEnabled
      />
    </div>
  );
}
