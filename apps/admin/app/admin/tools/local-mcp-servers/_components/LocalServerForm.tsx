"use client";

import type { LocalMcpServerCreate, LocalMcpServerResponse } from "@collhive/types";
import { Check, Loader2 } from "lucide-react";
import { useState } from "react";
import { Btn } from "@/app/admin/_components/Btn";
import { Input } from "@/app/admin/_components/Input";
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

export function LocalServerForm({
  onCreated,
  onCancel,
}: {
  onCreated: (s: LocalMcpServerResponse) => void;
  onCancel: () => void;
}) {
  const client = useClient();
  const [displayName, setDisplayName] = useState("");
  const [command, setCommand] = useState("");
  const [argsText, setArgsText] = useState("");
  const [envText, setEnvText] = useState("");
  const [manifestText, setManifestText] = useState("{}");
  const [enabled, setEnabled] = useState(true);
  const [envError, setEnvError] = useState<string | null>(null);
  const [manifestError, setManifestError] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);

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
      setError("Name and command are required.");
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

    const body: LocalMcpServerCreate = {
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
      const server = await client.admin.createLocalMcpServer(body);
      onCreated(server);
    } catch (e) {
      const msg = e instanceof Error ? e.message : "Failed to register server";
      if (
        msg.includes("409") ||
        msg.toLowerCase().includes("duplicate") ||
        msg.toLowerCase().includes("already")
      ) {
        setError("A tool source with that name already exists.");
      } else if (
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

  return (
    <div>
      <div className="space-y-4">
        <Input
          label="Name"
          id="form-local-server-display-name"
          value={displayName}
          onChange={(e) => setDisplayName(e.target.value)}
          placeholder="My Local MCP"
        />
        <Input
          label="Command"
          id="form-local-server-command"
          value={command}
          onChange={(e) => setCommand(e.target.value)}
          placeholder="npx"
        />

        <div>
          <label className={labelClass} style={labelStyle} htmlFor="form-local-server-args">
            Args (one per line)
          </label>
          <textarea
            id="form-local-server-args"
            data-agent-id="form-local-server-args"
            className={textareaClass}
            style={textareaStyle}
            value={argsText}
            onChange={(e) => setArgsText(e.target.value)}
            placeholder={"-y\n@modelcontextprotocol/server-filesystem\n/path/to/dir"}
          />
        </div>

        <div>
          <label className={labelClass} style={labelStyle} htmlFor="form-local-server-env">
            Environment Variables (JSON object)
          </label>
          <textarea
            id="form-local-server-env"
            data-agent-id="form-local-server-env"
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
            }}
            placeholder={'{"API_KEY": "secret", "DEBUG": "true"}'}
          />
          {envError && (
            <p className="mt-1 text-xs" style={{ color: "var(--color-error)" }}>
              {envError}
            </p>
          )}
        </div>

        <div>
          <label className={labelClass} style={labelStyle} htmlFor="form-local-server-manifest">
            Declared Manifest (JSON object)
          </label>
          <textarea
            id="form-local-server-manifest"
            data-agent-id="form-local-server-manifest"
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
            }}
            placeholder={"{}"}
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

        <div className="flex items-center gap-3">
          <button
            type="button"
            role="switch"
            aria-checked={enabled}
            onClick={() => setEnabled((v) => !v)}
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
