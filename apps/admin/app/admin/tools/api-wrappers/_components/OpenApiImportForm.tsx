"use client";

import type { OpenApiImportResult, WrapperOperation } from "@collhive/types";
import { Loader2, Upload } from "lucide-react";
import { useRef, useState } from "react";
import { Btn } from "@/app/admin/_components/Btn";
import { apiErrorText } from "@/lib/apiErrorText";
import { useClient } from "@/lib/client";
import { OperationsList } from "./OperationsList";
import { WrapperKeyAuthFields, type WrapperKeyScope } from "./WrapperKeyAuthFields";

type Mode = "url" | "file";

export function OpenApiImportForm({ onCreated }: { onCreated: () => void }) {
  const client = useClient();
  const fileRef = useRef<HTMLInputElement>(null);

  const [mode, setMode] = useState<Mode>("url");
  const [url, setUrl] = useState("");
  const [importing, setImporting] = useState(false);
  const [importErr, setImportErr] = useState<string | null>(null);
  const [discovered, setDiscovered] = useState<OpenApiImportResult | null>(null);
  const [ops, setOps] = useState<WrapperOperation[]>([]);

  // Create-form fields (shown after discovery)
  const [displayName, setDisplayName] = useState("");
  const [authType, setAuthType] = useState<"oauth" | "none" | "static_api_key">("none");
  // API key auth: whose key, the (write-only) shared key, and the header it is sent in.
  const [credentialScope, setCredentialScope] = useState<WrapperKeyScope>("shared");
  const [keyValue, setKeyValue] = useState("");
  const [keyHeader, setKeyHeader] = useState("Authorization");
  const [keyTemplate, setKeyTemplate] = useState("Bearer {token}");
  const [saving, setSaving] = useState(false);
  const [saveErr, setSaveErr] = useState<string | null>(null);

  async function handleImport() {
    setImporting(true);
    setImportErr(null);
    setDiscovered(null);
    try {
      let result: OpenApiImportResult;
      if (mode === "url") {
        result = await client.admin.importOpenApiUrl(url);
      } else {
        const file = fileRef.current?.files?.[0];
        if (!file) {
          setImportErr("Select a file first.");
          return;
        }
        result = await client.admin.importOpenApiFile(file);
      }
      setDiscovered(result);
      setOps(result.operations);
    } catch (e) {
      setImportErr(e instanceof Error ? e.message : "Import failed");
    } finally {
      setImporting(false);
    }
  }

  function toggleOp(opName: string, enabled: boolean) {
    setOps((prev) => prev.map((op) => (op.name === opName ? { ...op, enabled } : op)));
  }

  async function handleSave() {
    if (!discovered || !displayName.trim()) return;
    setSaving(true);
    setSaveErr(null);
    try {
      const baseConfig: Record<string, unknown> = { base_url: discovered.base_url };
      if (mode === "url") baseConfig.spec_url = url;
      await client.admin.createWrapper({
        display_name: displayName.trim(),
        transport: "http",
        base_config: baseConfig,
        token_injection:
          authType === "static_api_key"
            ? { type: "header", name: keyHeader.trim(), value_template: keyTemplate }
            : {},
        auth_type: authType,
        ...(authType === "static_api_key"
          ? {
              credential_scope: credentialScope,
              ...(credentialScope === "shared" && keyValue ? { static_api_key: keyValue } : {}),
            }
          : {}),
        operations: ops,
        enabled: true,
      });
      onCreated();
    } catch (e) {
      setSaveErr(apiErrorText(e, "Save failed"));
    } finally {
      setSaving(false);
    }
  }

  const enabledCount = ops.filter((op) => op.enabled).length;

  return (
    <div className="flex flex-col gap-4">
      <h3 className="text-sm font-semibold text-[var(--color-text-primary)]">
        Import OpenAPI spec
      </h3>

      {/* Mode picker */}
      <div className="flex gap-2">
        {(["url", "file"] as Mode[]).map((m) => (
          <button
            key={m}
            type="button"
            onClick={() => setMode(m)}
            className="rounded-none px-3 py-1.5 text-xs font-medium transition-colors"
            style={{
              background:
                mode === m
                  ? "color-mix(in srgb, var(--color-warm-authority) 15%, transparent)"
                  : "transparent",
              color: mode === m ? "var(--color-accent-text)" : "var(--color-text-muted)",
              border: `1px solid ${mode === m ? "var(--color-warm-authority)" : "var(--color-border-dark)"}`,
            }}
          >
            {m === "url" ? "URL" : "File upload"}
          </button>
        ))}
      </div>

      {/* Source input */}
      {mode === "url" ? (
        <input
          value={url}
          onChange={(e) => setUrl(e.target.value)}
          placeholder="https://api.example.com/openapi.json"
          className="w-full rounded-none border bg-transparent px-3 py-2 text-sm text-[var(--color-text-primary)] placeholder:text-[var(--color-text-muted)] outline-none"
          style={{ borderColor: "var(--color-border-dark)" }}
        />
      ) : (
        <label
          className="flex cursor-pointer items-center gap-3 rounded-none border border-dashed px-4 py-3"
          style={{ borderColor: "var(--color-border-dark)" }}
        >
          <Upload size={16} style={{ color: "var(--color-text-muted)" }} />
          <span className="text-xs" style={{ color: "var(--color-text-muted)" }}>
            {fileRef.current?.files?.[0]?.name ?? "Click to select .json or .yaml"}
          </span>
          <input ref={fileRef} type="file" accept=".json,.yaml,.yml" className="hidden" />
        </label>
      )}

      <Btn onClick={handleImport} disabled={importing}>
        {importing ? <Loader2 size={13} className="animate-spin" /> : null}
        {importing ? "Importing…" : "Discover operations"}
      </Btn>

      {importErr && (
        <p className="text-xs" style={{ color: "var(--color-error)" }}>
          {importErr}
        </p>
      )}

      {/* Discovered operations */}
      {discovered && (
        <div className="flex flex-col gap-3">
          <p className="text-xs" style={{ color: "var(--color-text-muted)" }}>
            Found {ops.length} operation{ops.length !== 1 ? "s" : ""} at{" "}
            <code style={{ color: "var(--color-text-secondary)" }}>{discovered.base_url}</code>.
            Toggle checkboxes to enable/disable before saving.
          </p>

          <div className="max-h-72 overflow-y-auto">
            <OperationsList operations={ops} onToggle={toggleOp} />
          </div>

          <div
            className="flex flex-col gap-2 border-t pt-3"
            style={{ borderColor: "var(--color-border-dark)" }}
          >
            <h4 className="text-xs font-semibold" style={{ color: "var(--color-text-muted)" }}>
              Wrapper details
            </h4>
            <input
              value={displayName}
              onChange={(e) => setDisplayName(e.target.value)}
              placeholder="Display name (e.g. Stripe API)"
              className="w-full rounded-none border bg-transparent px-3 py-2 text-sm text-[var(--color-text-primary)] placeholder:text-[var(--color-text-muted)] outline-none"
              style={{ borderColor: "var(--color-border-dark)" }}
            />
            <select
              value={authType}
              aria-label="Auth type"
              onChange={(e) => setAuthType(e.target.value as "oauth" | "none" | "static_api_key")}
              className="w-full rounded-none border bg-transparent px-3 py-2 text-sm text-[var(--color-text-primary)] outline-none"
              style={{
                borderColor: "var(--color-border-dark)",
                background: "var(--color-surface-elevated)",
              }}
            >
              <option value="none">No auth</option>
              <option value="oauth">OAuth</option>
              <option value="static_api_key">API key</option>
            </select>
            {authType === "static_api_key" && (
              <div className="flex flex-col gap-3">
                <WrapperKeyAuthFields
                  scope={credentialScope}
                  onScopeChange={setCredentialScope}
                  hasKey={false}
                  editingKey
                  onEditKey={() => {}}
                  keyValue={keyValue}
                  onKeyChange={setKeyValue}
                />
                <div className="flex gap-2">
                  <input
                    value={keyHeader}
                    onChange={(e) => setKeyHeader(e.target.value)}
                    aria-label="Key header name"
                    placeholder="Authorization"
                    className="w-full rounded-none border bg-transparent px-3 py-2 text-sm text-[var(--color-text-primary)] placeholder:text-[var(--color-text-muted)] outline-none"
                    style={{ borderColor: "var(--color-border-dark)" }}
                  />
                  <input
                    value={keyTemplate}
                    onChange={(e) => setKeyTemplate(e.target.value)}
                    aria-label="Key header value template"
                    placeholder="Bearer {token}"
                    className="w-full rounded-none border bg-transparent px-3 py-2 text-sm text-[var(--color-text-primary)] placeholder:text-[var(--color-text-muted)] outline-none"
                    style={{ borderColor: "var(--color-border-dark)" }}
                  />
                </div>
                <p className="text-xs" style={{ color: "var(--color-text-muted)" }}>
                  The key is sent in this header: {"{token}"} is replaced by the key.
                </p>
              </div>
            )}
          </div>

          {saveErr && (
            <p className="text-xs" style={{ color: "var(--color-error)" }}>
              {saveErr}
            </p>
          )}

          <Btn onClick={handleSave} disabled={saving || !displayName.trim()}>
            {saving ? <Loader2 size={13} className="animate-spin" /> : null}
            {saving
              ? "Saving…"
              : `Create wrapper with ${enabledCount} operation${enabledCount !== 1 ? "s" : ""}`}
          </Btn>
        </div>
      )}
    </div>
  );
}
