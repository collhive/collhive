"use client";

import { newId } from "@collhive/chat-ui";
import type {
  WrapperCreate,
  WrapperOperation,
  WrapperPatch,
  WrapperResponse,
} from "@collhive/types";
import { CheckCircle2, ExternalLink, Loader2, Plus, Search, X } from "lucide-react";
import Link from "next/link";
import { useEffect, useRef, useState } from "react";
import { Btn } from "@/app/admin/_components/Btn";
import { apiErrorText } from "@/lib/apiErrorText";
import { useClient } from "@/lib/client";
import { AiAssistantBlock } from "./AiAssistantBlock";
import { KeyValueEditor } from "./KeyValueEditor";
import { OperationEditor } from "./OperationEditor";
import { WrapperKeyAuthFields, type WrapperKeyScope } from "./WrapperKeyAuthFields";

type WrapperAuth = "oauth" | "none" | "static_api_key";

function toWrapperAuth(value: string | null | undefined): WrapperAuth {
  return value === "oauth" || value === "static_api_key" ? value : "none";
}

const inputCls =
  "w-full rounded-none border bg-transparent px-3 py-2 text-sm text-[var(--color-text-primary)] placeholder:text-[var(--color-text-muted)] outline-none";
const inputStyle = { borderColor: "var(--color-border-dark)" };
const selectStyle = {
  borderColor: "var(--color-border-dark)",
  background: "var(--color-surface-elevated)",
};
const labelCls = "block text-xs font-medium mb-1";

function blankOperation(transport: "http" | "cli_subprocess"): WrapperOperation {
  if (transport === "cli_subprocess") {
    return {
      name: "",
      description: "",
      subcommand: "",
      args_template: "",
      parameters: [],
      response_shape: null,
      enabled: true,
    };
  }
  return {
    name: "",
    description: "",
    method: "GET",
    path: "",
    parameters: [],
    response_shape: null,
    enabled: true,
  };
}

function validateOps(ops: WrapperOperation[], transport: "http" | "cli_subprocess"): string | null {
  const names = ops.map((o) => o.name.trim());
  for (const n of names) {
    if (!n) return "All operations must have a name.";
    if (!/^[a-z0-9_-]+$/i.test(n))
      return `Operation name "${n}" must contain only letters, numbers, hyphens, and underscores.`;
  }
  const seen = new Set<string>();
  for (const n of names) {
    if (seen.has(n)) return `Operation name "${n}" is duplicated.`;
    seen.add(n);
  }
  for (const op of ops) {
    if (transport === "http" && !op.path?.trim())
      return `Operation "${op.name}" is missing a path.`;
    if (transport === "cli_subprocess" && !op.subcommand?.trim())
      return `Operation "${op.name}" is missing a subcommand.`;
  }
  return null;
}

export function ManualWrapperForm({
  initial,
  highlightOp,
  onSaved,
  onCancel,
  onDirtyChange,
}: {
  initial?: WrapperResponse;
  highlightOp?: string;
  onSaved: (w: WrapperResponse) => void;
  onCancel: () => void;
  /** (Comparison-based dirty
   * tracking, mirroring
   * NativeEditPanel/PersonaEditForm rather than the original
   * `onChangeCapture` heuristic) — reports "has anything in this form
   * changed since it opened" up to the caller's own `InlinePanel
   * dirty={...}` (the Edit-wrapper panel), so an accidental Escape
   * mid-edit is a no-op instead of silently discarding a partly-built
   * operations list. The ORIGINAL `onChangeCapture` version never fired
   * for "Add operation" (a button click, not a form-field `change`
   * event) — a fresh blank operation could be added and Escape would
   * still discard the whole thing. Comparing every field (incl.
   * `operations`/`cli_extra_env` by JSON, since they're arrays/objects)
   * against its OWN `initial`-derived value catches that and every
   * other mutation uniformly. Unused (and harmless) when this form
   * renders in the CREATE flow (`WrapperCreateView`'s "manual" step),
   * which has no wrapping `InlinePanel` to gate. */
  onDirtyChange?: (dirty: boolean) => void;
}) {
  const client = useClient();

  const [name, setName] = useState(initial?.display_name ?? "");
  const [transport, setTransport] = useState<"http" | "cli_subprocess">(
    initial?.transport ?? "http"
  );
  const [baseUrl, setBaseUrl] = useState(String(initial?.base_config?.base_url ?? ""));
  const [binaryPath, setBinaryPath] = useState(String(initial?.base_config?.binary_path ?? ""));
  const [authType, setAuthType] = useState<WrapperAuth>(toWrapperAuth(initial?.auth_type));
  // API key auth: whose key, and the write-only shared key (never read back — `has_static_api_key`
  // only says one is stored).
  const [credentialScope, setCredentialScope] = useState<WrapperKeyScope>(
    initial?.credential_scope === "per_user" ? "per_user" : "shared"
  );
  const [keyValue, setKeyValue] = useState("");
  const [editingKey, setEditingKey] = useState(!initial?.has_static_api_key);
  const [injectionName, setInjectionName] = useState(
    String(initial?.token_injection?.name ?? "Authorization")
  );
  const [injectionTemplate, setInjectionTemplate] = useState(
    String(initial?.token_injection?.value_template ?? "Bearer {token}")
  );
  const [cliExtraEnv, setCliExtraEnv] = useState<Record<string, string>>(
    (initial?.cli_extra_env as Record<string, string>) ?? {}
  );

  const [operations, setOperations] = useState<WrapperOperation[]>(initial?.operations ?? []);
  const [opKeys, setOpKeys] = useState<string[]>(() =>
    (initial?.operations ?? []).map(() => newId())
  );
  const [opFilter, setOpFilter] = useState("");
  const [saving, setSaving] = useState(false);
  const [err, setErr] = useState<string | null>(null);

  // After a new OAuth wrapper is created: switch to the confirmation phase.
  const [createdWrapper, setCreatedWrapper] = useState<WrapperResponse | null>(null);

  const isEdit = !!initial;

  // Changing the auth type or whose key it is removes the credentials employees stored for
  // the wrapper (their own keys, or their OAuth connections): warned before saving.
  const storedCredentialsChange: "keys" | "connections" | null = (() => {
    if (!initial) return null;
    const wasPerEmployeeKey =
      initial.auth_type === "static_api_key" && initial.credential_scope === "per_user";
    const wasOauth = initial.auth_type === "oauth";
    if (!wasPerEmployeeKey && !wasOauth) return null;
    const changed =
      authType !== toWrapperAuth(initial.auth_type) ||
      (authType === "static_api_key" && credentialScope !== (initial.credential_scope ?? "shared"));
    if (!changed) return null;
    return wasPerEmployeeKey ? "keys" : "connections";
  })();

  // See onDirtyChange's own
  // doc above for why this replaced an `onChangeCapture` heuristic.
  const dirty =
    name !== (initial?.display_name ?? "") ||
    transport !== (initial?.transport ?? "http") ||
    baseUrl !== String(initial?.base_config?.base_url ?? "") ||
    binaryPath !== String(initial?.base_config?.binary_path ?? "") ||
    authType !== toWrapperAuth(initial?.auth_type) ||
    credentialScope !== (initial?.credential_scope === "per_user" ? "per_user" : "shared") ||
    keyValue !== "" ||
    injectionName !== String(initial?.token_injection?.name ?? "Authorization") ||
    injectionTemplate !== String(initial?.token_injection?.value_template ?? "Bearer {token}") ||
    JSON.stringify(cliExtraEnv) !==
      JSON.stringify((initial?.cli_extra_env as Record<string, string>) ?? {}) ||
    JSON.stringify(operations) !== JSON.stringify(initial?.operations ?? []);

  // biome-ignore lint/correctness/useExhaustiveDependencies: onDirtyChange's identity is the caller's concern — only the computed `dirty` VALUE should trigger a re-report
  useEffect(() => {
    onDirtyChange?.(dirty);
  }, [dirty]);

  // Refs for each rendered OperationEditor container — used to scroll to a
  // highlighted operation when the page is opened via the skill editor link.
  const opRowRefs = useRef<(HTMLDivElement | null)[]>([]);
  const [highlightedOp, setHighlightedOp] = useState<string | null>(null);

  useEffect(() => {
    if (!highlightOp) return;
    const idx = operations.findIndex((op) => op.name === highlightOp);
    if (idx === -1) return;

    const el = opRowRefs.current[idx];
    if (el) {
      el.scrollIntoView({ block: "center", behavior: "smooth" });
    }
    setHighlightedOp(highlightOp);
    const timer = setTimeout(() => setHighlightedOp(null), 2000);
    return () => clearTimeout(timer);
  }, [highlightOp, operations]);

  function addOperation() {
    setOpKeys((k) => [...k, newId()]);
    setOperations((prev) => [...prev, blankOperation(transport)]);
  }

  function updateOperation(idx: number, updated: WrapperOperation) {
    setOperations((prev) => prev.map((op, i) => (i === idx ? updated : op)));
  }

  function deleteOperation(idx: number) {
    setOpKeys((k) => k.filter((_, i) => i !== idx));
    setOperations((prev) => prev.filter((_, i) => i !== idx));
  }

  function moveOperation(idx: number, dir: -1 | 1) {
    const next = idx + dir;
    if (next < 0 || next >= operations.length) return;
    setOperations((prev) => {
      const arr = [...prev];
      [arr[idx], arr[next]] = [arr[next], arr[idx]];
      return arr;
    });
  }

  function handleAiDiscovered(discovered: WrapperOperation[]) {
    setOpKeys(discovered.map(() => newId()));
    setOperations(discovered);
  }

  async function handleSave() {
    const displayName = name.trim();
    if (!displayName) {
      setErr("Wrapper name is required.");
      return;
    }
    if (transport === "http" && !baseUrl.trim()) {
      setErr("Base URL is required for HTTP wrappers.");
      return;
    }
    if (transport === "cli_subprocess" && !binaryPath.trim()) {
      setErr("Binary path is required for CLI wrappers.");
      return;
    }
    if (transport === "http" && baseUrl.trim() && !baseUrl.startsWith("http")) {
      setErr("Base URL must start with http:// or https://.");
      return;
    }
    if (transport === "cli_subprocess" && !binaryPath.startsWith("/")) {
      setErr("Binary path must be an absolute path (starts with /).");
      return;
    }
    const opsErr = validateOps(operations, transport);
    if (opsErr) {
      setErr(opsErr);
      return;
    }

    setErr(null);
    setSaving(true);

    const baseConfig: Record<string, unknown> =
      transport === "http" ? { base_url: baseUrl.trim() } : { binary_path: binaryPath.trim() };

    const tokenInjection: Record<string, unknown> =
      transport === "http"
        ? { type: "header", name: injectionName, value_template: injectionTemplate }
        : { type: "env_var", name: injectionName };

    // Strip the frontend-only _ai_generated flag before sending to backend.
    const cleanOps = operations.map(({ _ai_generated: _, ...op }) => op);

    // Key auth: the scope is only meaningful for it, and a shared key is sent only when typed
    // (empty keeps the stored one; a per-employee wrapper holds no shared key).
    const keyFields =
      authType === "static_api_key"
        ? {
            credential_scope: credentialScope,
            ...(credentialScope === "shared" && keyValue ? { static_api_key: keyValue } : {}),
          }
        : {};

    try {
      if (isEdit) {
        const patch: WrapperPatch = {
          display_name: displayName,
          transport,
          base_config: baseConfig,
          token_injection: tokenInjection,
          auth_type: authType,
          ...keyFields,
          ...(transport === "cli_subprocess" ? { cli_extra_env: cliExtraEnv } : {}),
          operations: cleanOps,
        };
        const result = await client.admin.patchWrapper(initial.id, patch);
        onSaved(result);
      } else {
        const create: WrapperCreate = {
          display_name: displayName,
          transport,
          base_config: baseConfig,
          token_injection: tokenInjection,
          auth_type: authType,
          ...keyFields,
          ...(transport === "cli_subprocess" ? { cli_extra_env: cliExtraEnv } : {}),
          operations: cleanOps,
          enabled: true,
        };
        const result = await client.admin.createWrapper(create);
        if (authType === "oauth") {
          // Switch to confirmation phase — OAuth config is on the MCP server detail.
          setCreatedWrapper(result);
          // Don't call onSaved — stay in confirmation phase.
        } else {
          onSaved(result);
        }
      }
    } catch (e) {
      setErr(apiErrorText(e, "Save failed"));
    } finally {
      setSaving(false);
    }
  }

  // ── Confirmation phase (post-create, OAuth wrappers) ─────────────────────────
  // Shown after a new OAuth wrapper is created; OAuth config lives on the server
  // — link to the MCP Servers detail for authentication setup.
  if (createdWrapper) {
    return (
      <div className="flex flex-col gap-6">
        <div
          className="flex items-start gap-3 rounded-none border p-4"
          style={{
            borderColor: "var(--color-ok)",
            background: "color-mix(in srgb, var(--color-success) 6%, transparent)",
          }}
        >
          <CheckCircle2
            size={16}
            className="mt-0.5 shrink-0"
            style={{ color: "var(--color-ok)" }}
          />
          <div>
            <p className="text-sm font-medium text-[var(--color-text-primary)]">
              Wrapper &ldquo;{createdWrapper.display_name}&rdquo; created.
            </p>
            <p className="mt-0.5 text-xs" style={{ color: "var(--color-text-muted)" }}>
              To finish setting up OAuth, open this wrapper&apos;s server in Tools &rarr; MCP
              servers and fill in the Authentication section.
            </p>
          </div>
        </div>

        <div
          className="flex items-center justify-between rounded-none border p-4"
          style={{ borderColor: "var(--color-border-dark)" }}
        >
          <div>
            <p className="text-sm font-medium text-[var(--color-text-primary)]">
              OAuth configuration
            </p>
            <p className="mt-0.5 text-xs" style={{ color: "var(--color-text-muted)" }}>
              Client ID, secret, scopes and token URLs live on the MCP server record.
            </p>
          </div>
          <Link
            href={`/admin/tools/mcp-servers?server=${createdWrapper.mcp_server_id}`}
            className="flex items-center gap-1.5 rounded-none px-3 py-2 text-xs font-semibold transition-opacity hover:opacity-80"
            style={{ background: "var(--color-warm-authority)", color: "var(--color-on-accent)" }}
          >
            Configure OAuth in Tools &rarr; MCP servers
            <ExternalLink size={11} />
          </Link>
        </div>

        <div className="flex gap-2">
          <Btn onClick={() => onSaved(createdWrapper)}>Done</Btn>
        </div>
      </div>
    );
  }

  // ── Normal form (create or edit) ─────────────────────────────────────────────
  return (
    <div className="flex flex-col gap-5">
      <h3 className="text-sm font-semibold text-[var(--color-text-primary)]">
        {isEdit ? `Edit — ${initial.display_name}` : "New manual wrapper"}
      </h3>

      {/* ── Wrapper metadata ── */}
      <section className="flex flex-col gap-3">
        <div>
          <p className={labelCls} style={{ color: "var(--color-text-muted)" }}>
            Display name *
          </p>
          <input
            value={name}
            onChange={(e) => setName(e.target.value)}
            placeholder="Google Workspace CLI"
            className={inputCls}
            style={inputStyle}
            required
          />
        </div>

        <div>
          <p className={labelCls} style={{ color: "var(--color-text-muted)" }}>
            Transport
          </p>
          <select
            value={transport}
            onChange={(e) => setTransport(e.target.value as "http" | "cli_subprocess")}
            className={`${inputCls} cursor-pointer`}
            style={selectStyle}
          >
            <option value="http">HTTP</option>
            <option value="cli_subprocess">CLI subprocess</option>
          </select>
        </div>

        <div>
          <p className={labelCls} style={{ color: "var(--color-text-muted)" }}>
            Auth type
          </p>
          <select
            value={authType}
            aria-label="Auth type"
            onChange={(e) => setAuthType(toWrapperAuth(e.target.value))}
            className={`${inputCls} cursor-pointer`}
            style={selectStyle}
          >
            <option value="none">No auth</option>
            <option value="oauth">OAuth 2.0</option>
            <option value="static_api_key">API key</option>
          </select>
          {authType === "static_api_key" && (
            <div className="mt-3">
              <WrapperKeyAuthFields
                scope={credentialScope}
                onScopeChange={setCredentialScope}
                hasKey={initial?.has_static_api_key ?? false}
                editingKey={editingKey}
                onEditKey={() => setEditingKey(true)}
                keyValue={keyValue}
                onKeyChange={setKeyValue}
              />
              <p className="mt-2 text-xs" style={{ color: "var(--color-text-muted)" }}>
                {transport === "http"
                  ? "The key is sent in the header below: {token} in the value template is replaced by the key."
                  : "The key is passed to the command in the environment variable named below."}
              </p>
            </div>
          )}
          {isEdit &&
            authType === "static_api_key" &&
            credentialScope === "shared" &&
            !initial.has_static_api_key &&
            !keyValue && (
              <p
                data-testid="wrapper-needs-key"
                className="mt-2 rounded-none border px-3 py-2 text-xs"
                style={{
                  borderColor: "var(--color-warning)",
                  color: "var(--color-text-primary)",
                }}
              >
                Needs a key: this wrapper uses API key authentication but has no key, so its calls
                are refused until you set one.
              </p>
            )}
          {isEdit && initial.key_no_place && (
            <p
              data-testid="wrapper-key-no-place"
              className="mt-2 rounded-none border px-3 py-2 text-xs"
              style={{ borderColor: "var(--color-warning)", color: "var(--color-text-primary)" }}
            >
              Needs attention: this wrapper uses an API key, but its token injection below has no
              place for it, so its calls are refused. Set the header name and a value template with{" "}
              {"{token}"} (or the environment variable name for a command).
            </p>
          )}
          {storedCredentialsChange && (
            <p
              data-testid="wrapper-credentials-removed"
              className="mt-2 rounded-none border px-3 py-2 text-xs"
              style={{ borderColor: "var(--color-warning)", color: "var(--color-text-primary)" }}
            >
              {storedCredentialsChange === "keys"
                ? "Saving this change removes the keys employees have saved for this wrapper; each will be asked for theirs again."
                : "Saving this change removes the connections employees have made to this wrapper; each will be asked again."}
            </p>
          )}
          {authType === "oauth" && !isEdit && (
            <p className="mt-1 text-xs" style={{ color: "var(--color-text-muted)" }}>
              After creating the wrapper, you&apos;ll get a link to configure the OAuth client in
              Tools &rarr; MCP servers.
            </p>
          )}
        </div>
      </section>

      {/* ── Transport-specific base config ── */}
      <section
        className="flex flex-col gap-3 rounded-none border p-4"
        style={{ borderColor: "var(--color-border-dark)" }}
      >
        <h4
          className="text-xs font-semibold uppercase tracking-wider"
          style={{ color: "var(--color-text-muted)" }}
        >
          {transport === "http" ? "HTTP config" : "CLI config"}
        </h4>

        {transport === "http" && (
          <>
            <div>
              <p className={labelCls} style={{ color: "var(--color-text-muted)" }}>
                Base URL *
              </p>
              <input
                value={baseUrl}
                onChange={(e) => setBaseUrl(e.target.value)}
                placeholder="https://api.example.com/v1"
                className={inputCls}
                style={inputStyle}
                required
              />
            </div>
            <div>
              <p className={labelCls} style={{ color: "var(--color-text-muted)" }}>
                Token injection header
              </p>
              <div className="flex gap-2">
                <input
                  value={injectionName}
                  onChange={(e) => setInjectionName(e.target.value)}
                  placeholder="Authorization"
                  className={inputCls}
                  style={inputStyle}
                />
                <input
                  value={injectionTemplate}
                  onChange={(e) => setInjectionTemplate(e.target.value)}
                  placeholder="Bearer {token}"
                  className={inputCls}
                  style={inputStyle}
                />
              </div>
            </div>
          </>
        )}

        {transport === "cli_subprocess" && (
          <>
            <div>
              <p className={labelCls} style={{ color: "var(--color-text-muted)" }}>
                Binary path (absolute) *
              </p>
              <input
                value={binaryPath}
                onChange={(e) => setBinaryPath(e.target.value)}
                placeholder="/usr/local/bin/gws"
                className={inputCls}
                style={inputStyle}
                required
              />
              <p className="mt-1 text-xs" style={{ color: "var(--color-text-muted)" }}>
                Must be an absolute path. v1 does not resolve via $PATH.
              </p>
            </div>
            <div>
              <p className={labelCls} style={{ color: "var(--color-text-muted)" }}>
                Token env var name
              </p>
              <input
                value={injectionName}
                onChange={(e) => setInjectionName(e.target.value)}
                placeholder="MY_SERVICE_TOKEN"
                className={inputCls}
                style={inputStyle}
              />
            </div>
            <div>
              <p className={labelCls} style={{ color: "var(--color-text-muted)" }}>
                Extra env vars{" "}
                <span className="font-normal opacity-60">
                  (injected alongside the token; values are strings only)
                </span>
              </p>
              <KeyValueEditor
                value={cliExtraEnv}
                onChange={setCliExtraEnv}
                keyPlaceholder="ENV_VAR"
                valuePlaceholder="value"
              />
            </div>
          </>
        )}
      </section>

      {/* ── AI assistant ── */}
      <AiAssistantBlock
        transport={transport}
        hasExistingOps={operations.length > 0}
        onDiscovered={handleAiDiscovered}
      />

      {/* ── Operations ── */}
      <section className="flex flex-col gap-3">
        <div className="flex items-center justify-between">
          <h4
            className="text-xs font-semibold uppercase tracking-wider"
            style={{ color: "var(--color-text-muted)" }}
          >
            Operations ({operations.length})
          </h4>
          <Btn variant="ghost" onClick={addOperation}>
            <Plus size={13} /> Add operation
          </Btn>
        </div>

        {operations.length === 0 && (
          <p className="text-xs" style={{ color: "var(--color-text-muted)" }}>
            No operations yet — the wrapper will have an empty capability manifest until you add
            some.
          </p>
        )}

        {operations.length > 0 && (
          <div className="relative">
            <Search
              size={12}
              className="pointer-events-none absolute left-2 top-1/2 -translate-y-1/2"
              style={{ color: "var(--color-text-muted)" }}
            />
            <input
              type="text"
              value={opFilter}
              onChange={(e) => setOpFilter(e.target.value)}
              onKeyDown={(e) => e.key === "Escape" && setOpFilter("")}
              placeholder="Filter operations…"
              className="w-full rounded-none py-1 pl-5 pr-6 text-xs text-[var(--color-text-primary)] placeholder:text-[var(--color-text-muted)] outline-none"
              style={{
                background: "color-mix(in srgb, var(--color-text-primary) 4%, transparent)",
                border: "1px solid var(--color-border-dark)",
              }}
            />
            {opFilter !== "" && (
              <button
                type="button"
                onClick={() => setOpFilter("")}
                className="absolute right-2 top-1/2 -translate-y-1/2 rounded-none p-0.5 transition-opacity hover:opacity-80"
                style={{ color: "var(--color-text-muted)" }}
                aria-label="Clear filter"
              >
                <X size={11} />
              </button>
            )}
          </div>
        )}

        {(() => {
          const oq = opFilter.trim().toLowerCase();
          const anyMatch =
            !oq ||
            operations.some(
              (op) =>
                op.name.toLowerCase().includes(oq) ||
                (op.description ?? "").toLowerCase().includes(oq) ||
                (op.method ?? "").toLowerCase().includes(oq) ||
                (op.path ?? "").toLowerCase().includes(oq)
            );
          return (
            <>
              <div className="flex flex-col gap-3">
                {operations.map((op, idx) => {
                  if (
                    oq &&
                    !op.name.toLowerCase().includes(oq) &&
                    !(op.description ?? "").toLowerCase().includes(oq) &&
                    !(op.method ?? "").toLowerCase().includes(oq) &&
                    !(op.path ?? "").toLowerCase().includes(oq)
                  ) {
                    return null;
                  }
                  return (
                    <OperationEditor
                      key={opKeys[idx] ?? idx}
                      operation={op}
                      transport={transport}
                      apiName={name.trim() || undefined}
                      baseUrl={transport === "http" ? baseUrl : binaryPath}
                      onChange={(updated) => updateOperation(idx, updated)}
                      onDelete={() => deleteOperation(idx)}
                      onMoveUp={() => moveOperation(idx, -1)}
                      onMoveDown={() => moveOperation(idx, 1)}
                      canMoveUp={idx > 0}
                      canMoveDown={idx < operations.length - 1}
                      wrapperId={initial?.id}
                      initialLatestTest={initial?.latest_test_results?.[op.name] ?? null}
                      highlighted={highlightedOp === op.name}
                      containerRef={(el) => {
                        opRowRefs.current[idx] = el;
                      }}
                    />
                  );
                })}
              </div>
              {oq && !anyMatch && (
                <p className="text-xs" style={{ color: "var(--color-text-muted)" }}>
                  No matching operations.
                </p>
              )}
            </>
          );
        })()}
      </section>

      {/* ── OAuth pointer (edit mode only) ── */}
      {isEdit && authType === "oauth" && (
        <section
          className="flex items-center justify-between rounded-none border p-4"
          style={{ borderColor: "var(--color-border-dark)" }}
        >
          <div>
            <p className="text-sm font-medium text-[var(--color-text-primary)]">
              OAuth configuration
            </p>
            <p className="mt-0.5 text-xs" style={{ color: "var(--color-text-muted)" }}>
              Client ID, secret, scopes and token URLs are configured on this wrapper&apos;s MCP
              server.
            </p>
          </div>
          <Link
            href={`/admin/tools/mcp-servers?server=${initial.mcp_server_id}`}
            className="flex items-center gap-1.5 rounded-none px-3 py-2 text-xs font-semibold transition-opacity hover:opacity-80"
            style={{ background: "var(--color-warm-authority)", color: "var(--color-on-accent)" }}
          >
            Open Authentication in Tools &rarr; MCP servers
            <ExternalLink size={11} />
          </Link>
        </section>
      )}

      {err && (
        <p className="text-xs" style={{ color: "var(--color-error)" }}>
          {err}
        </p>
      )}

      <div className="flex gap-2">
        <Btn onClick={handleSave} disabled={saving}>
          {saving ? <Loader2 size={13} className="animate-spin" /> : null}
          {saving ? "Saving…" : isEdit ? "Save changes" : "Create wrapper"}
        </Btn>
        <Btn variant="ghost" onClick={onCancel}>
          Cancel
        </Btn>
      </div>
    </div>
  );
}
