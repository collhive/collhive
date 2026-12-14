"use client";

import { ConfirmModal, newId } from "@collhive/chat-ui";
import type {
  OperationParameter,
  WrapperLatestTestResult,
  WrapperOperation,
  WrapperTestRunResponse,
} from "@collhive/types";
import { ChevronDown, ChevronUp, FlaskConical, Loader2, Sparkles, Trash2 } from "lucide-react";
import type React from "react";
import { useState } from "react";
import { InlinePanel } from "@/app/admin/_components/InlinePanel";
import { useClient } from "@/lib/client";
import { OperationTestPanel } from "./OperationTestPanel";
import { ParameterRow } from "./ParameterRow";

const inputCls =
  "w-full rounded-none border bg-transparent px-3 py-2 text-sm text-[var(--color-text-primary)] placeholder:text-[var(--color-text-muted)] outline-none";
const inputStyle = { borderColor: "var(--color-border-dark)" };
const selectStyle = {
  borderColor: "var(--color-border-dark)",
  background: "var(--color-surface-elevated)",
};
const labelCls = "block text-xs font-medium mb-1";

const HTTP_METHODS = ["GET", "POST", "PUT", "PATCH", "DELETE"] as const;

function blankParameter(): OperationParameter {
  return { name: "", param_in: "query", type: "string", description: "", required: false };
}

function formatRelativeTime(iso: string): string {
  const diff = Date.now() - new Date(iso).getTime();
  const mins = Math.floor(diff / 60_000);
  if (mins < 2) return "just now";
  if (mins < 60) return `${mins}m ago`;
  const hrs = Math.floor(mins / 60);
  if (hrs < 24) return `${hrs}h ago`;
  return `${Math.floor(hrs / 24)}d ago`;
}

export function OperationEditor({
  operation,
  transport,
  apiName,
  baseUrl,
  onChange,
  onDelete,
  onMoveUp,
  onMoveDown,
  canMoveUp,
  canMoveDown,
  wrapperId,
  initialLatestTest,
  highlighted,
  containerRef,
}: {
  operation: WrapperOperation;
  transport: "http" | "cli_subprocess";
  apiName?: string;
  baseUrl?: string;
  onChange: (updated: WrapperOperation) => void;
  onDelete: () => void;
  onMoveUp: () => void;
  onMoveDown: () => void;
  canMoveUp: boolean;
  canMoveDown: boolean;
  wrapperId?: string;
  initialLatestTest?: WrapperLatestTestResult | null;
  highlighted?: boolean;
  containerRef?: React.Ref<HTMLDivElement>;
}) {
  const client = useClient();
  const [responseShapeText, setResponseShapeText] = useState(
    operation.response_shape ? JSON.stringify(operation.response_shape, null, 2) : ""
  );
  const [responseShapeErr, setResponseShapeErr] = useState<string | null>(null);
  // Stable keys for parameter rows so React identity isn't tied to index.
  const [paramKeys, setParamKeys] = useState<string[]>(() =>
    operation.parameters.map(() => newId())
  );
  const [showTestPanel, setShowTestPanel] = useState(false);
  const [latestTest, setLatestTest] = useState<WrapperLatestTestResult | null>(
    initialLatestTest ?? null
  );
  const [autofilling, setAutofilling] = useState(false);
  const [autofillErr, setAutofillErr] = useState<string | null>(null);
  const [autofillUrl, setAutofillUrl] = useState("");
  // Replaces a bare `window.confirm` — "confirmations stay
  // modal" (nothing typed, so a ConfirmModal is right, not an inline band).
  const [confirmingAutofill, setConfirmingAutofill] = useState(false);

  function handleTestComplete(r: WrapperTestRunResponse) {
    setLatestTest({
      status: r.status,
      tested_at: r.tested_at,
      latency_ms: r.latency_ms,
      is_stale: false,
      error_message: r.error_message,
    });
  }

  function hasExistingDetails(): boolean {
    return Boolean(
      (operation.method && operation.method !== "GET") ||
        (operation.path && operation.path.trim() !== "") ||
        operation.parameters.length > 0 ||
        (operation.subcommand && operation.subcommand.trim() !== "") ||
        (operation.args_template && operation.args_template.trim() !== "")
    );
  }

  function handleAutofillClick() {
    if (hasExistingDetails()) {
      setConfirmingAutofill(true);
      return;
    }
    handleAutofill();
  }

  async function handleAutofill() {
    setConfirmingAutofill(false);
    setAutofillErr(null);
    setAutofilling(true);
    try {
      const discovered = await client.admin.discoverOperation({
        operation_name: operation.name,
        base_url: baseUrl ?? "",
        transport: transport,
        api_name: apiName ?? null,
        hint: null,
        url: autofillUrl.trim() || null,
      });

      // Normalise parameters from the generated DiscoveredOperation type
      // (parameters is list[dict] on the backend, so fields may be loosely typed).
      const params: WrapperOperation["parameters"] = (discovered.parameters ?? []).map((p) => ({
        name: String((p as Record<string, unknown>).name ?? ""),
        param_in: ((p as Record<string, unknown>).param_in ??
          "query") as string as OperationParameter["param_in"],
        type: ((p as Record<string, unknown>).type ??
          "string") as string as OperationParameter["type"],
        description: String((p as Record<string, unknown>).description ?? ""),
        required: Boolean((p as Record<string, unknown>).required),
      }));

      // Merge explicitly — keep existing name; apply discovered fields; set AI banner flag.
      const merged: WrapperOperation = {
        ...operation,
        name: operation.name,
        description: discovered.description ?? operation.description,
        method: (discovered.method as WrapperOperation["method"]) ?? operation.method,
        path: discovered.path ?? operation.path,
        subcommand: discovered.subcommand ?? operation.subcommand,
        args_template: discovered.args_template ?? operation.args_template,
        parameters: params.length > 0 ? params : operation.parameters,
        response_shape:
          discovered.response_shape != null
            ? (discovered.response_shape as Record<string, unknown>)
            : operation.response_shape,
        _ai_generated: true,
      };

      // Sync the response_shape textarea state.
      setResponseShapeText(
        merged.response_shape ? JSON.stringify(merged.response_shape, null, 2) : ""
      );
      // Regenerate stable param row keys for the new parameters.
      setParamKeys(merged.parameters.map(() => newId()));

      onChange(merged);
    } catch (e) {
      setAutofillErr(e instanceof Error ? e.message : "Auto-fill failed");
    } finally {
      setAutofilling(false);
    }
  }

  function set<K extends keyof WrapperOperation>(key: K, value: WrapperOperation[K]) {
    onChange({ ...operation, [key]: value });
  }

  function handleResponseShapeChange(text: string) {
    setResponseShapeText(text);
    if (text.trim() === "") {
      setResponseShapeErr(null);
      onChange({ ...operation, response_shape: null });
      return;
    }
    try {
      const parsed = JSON.parse(text);
      setResponseShapeErr(null);
      onChange({ ...operation, response_shape: parsed });
    } catch {
      setResponseShapeErr("Invalid JSON");
    }
  }

  function addParameter() {
    setParamKeys((k) => [...k, newId()]);
    set("parameters", [...operation.parameters, blankParameter()]);
  }

  function updateParameter(idx: number, updated: OperationParameter) {
    const params = operation.parameters.map((p, i) => (i === idx ? updated : p));
    set("parameters", params);
  }

  function deleteParameter(idx: number) {
    setParamKeys((k) => k.filter((_, i) => i !== idx));
    set(
      "parameters",
      operation.parameters.filter((_, i) => i !== idx)
    );
  }

  return (
    <div
      ref={containerRef}
      className="rounded-none border p-4"
      style={{
        borderColor: highlighted ? "var(--color-warm-authority)" : "var(--color-border-dark)",
        background: "color-mix(in srgb, var(--color-text-primary) 2%, transparent)",
        boxShadow: highlighted
          ? "0 0 0 2px color-mix(in srgb, var(--color-warm-authority) 35%, transparent)"
          : undefined,
        transition: "border-color 0.4s ease, box-shadow 0.4s ease",
      }}
    >
      {/* AI-generated banner */}
      {operation._ai_generated && (
        <div
          className="mb-3 flex items-center justify-between rounded-none px-2.5 py-1.5"
          style={{
            background: "color-mix(in srgb, var(--color-attention) 8%, transparent)",
            border: "1px solid color-mix(in srgb, var(--color-attention) 25%, transparent)",
          }}
        >
          <span
            className="flex items-center gap-1.5 text-xs"
            style={{ color: "var(--color-accent-text)" }}
          >
            <Sparkles size={11} />
            AI-generated — review before saving
          </span>
          <button
            type="button"
            className="text-xs underline"
            style={{ color: "var(--color-text-muted)" }}
            onClick={() => set("_ai_generated", false)}
          >
            Mark reviewed
          </button>
        </div>
      )}

      {/* Health indicator + Test button */}
      <div className="mb-2 flex items-center gap-3">
        {latestTest ? (
          <span
            className="flex items-center gap-1 text-xs"
            style={{
              color: latestTest.is_stale
                ? "var(--color-text-muted)"
                : latestTest.status === "success"
                  ? "var(--color-ok)"
                  : "var(--color-error)",
            }}
            title={latestTest.error_message ?? undefined}
          >
            <span
              className="inline-block h-2 w-2 rounded-full"
              style={{
                background: latestTest.is_stale
                  ? "var(--color-text-muted)"
                  : latestTest.status === "success"
                    ? "var(--color-ok)"
                    : "var(--color-error)",
              }}
            />
            {latestTest.is_stale ? "stale" : latestTest.status}{" "}
            {formatRelativeTime(latestTest.tested_at)}
          </span>
        ) : (
          <span className="text-xs" style={{ color: "var(--color-text-muted)" }}>
            Never tested
          </span>
        )}
        {wrapperId && (
          <button
            type="button"
            onClick={() => setShowTestPanel((v) => !v)}
            className="flex items-center gap-1 rounded-none px-1.5 py-0.5 text-xs transition-colors"
            style={{
              color: "var(--color-accent-text)",
              border: "1px solid color-mix(in srgb, var(--color-warm-authority) 30%, transparent)",
            }}
            title="This will make a real call to the target service"
          >
            <FlaskConical size={11} />
            Test
          </button>
        )}
      </div>

      {/* Header row: reorder arrows + name input + delete */}
      <div className="mb-3 flex items-center gap-2">
        <div className="flex flex-col gap-0.5">
          <button
            type="button"
            onClick={onMoveUp}
            disabled={!canMoveUp}
            className="rounded-none p-0.5 transition-colors disabled:opacity-30"
            style={{ color: "var(--color-text-muted)" }}
            aria-label="Move up"
          >
            <ChevronUp size={12} />
          </button>
          <button
            type="button"
            onClick={onMoveDown}
            disabled={!canMoveDown}
            className="rounded-none p-0.5 transition-colors disabled:opacity-30"
            style={{ color: "var(--color-text-muted)" }}
            aria-label="Move down"
          >
            <ChevronDown size={12} />
          </button>
        </div>
        <input
          value={operation.name}
          onChange={(e) => set("name", e.target.value)}
          placeholder="tool-name (unique, no spaces)"
          className="flex-1 rounded-none border bg-transparent px-3 py-1.5 text-sm font-medium text-[var(--color-text-primary)] placeholder:text-[var(--color-text-muted)] outline-none"
          style={inputStyle}
          required
        />
        <button
          type="button"
          onClick={handleAutofillClick}
          disabled={!operation.name.trim() || autofilling}
          className="flex items-center gap-1 rounded-none px-1.5 py-0.5 text-xs transition-colors disabled:opacity-40"
          style={{
            color: "var(--color-accent-text)",
            border: "1px solid color-mix(in srgb, var(--color-warm-authority) 30%, transparent)",
          }}
          title={operation.name.trim() ? "Auto-fill with AI" : "Enter an operation name first"}
        >
          {autofilling ? <Loader2 size={11} className="animate-spin" /> : <Sparkles size={11} />}
          {autofilling ? "Filling…" : "Auto-fill"}
        </button>
        <button
          type="button"
          onClick={onDelete}
          className="rounded-none p-1.5 transition-colors"
          style={{ color: "var(--color-error)" }}
          aria-label="Delete operation"
        >
          <Trash2 size={14} />
        </button>
      </div>

      {/* Docs URL for Auto-fill */}
      <div className="mb-2">
        <input
          type="url"
          value={autofillUrl}
          onChange={(e) => setAutofillUrl(e.target.value)}
          placeholder="https://docs… (optional — Auto-fill reads this page)"
          className="w-full rounded-none border bg-transparent px-2 py-1 text-xs placeholder:text-[var(--color-text-muted)] outline-none"
          style={{ borderColor: "var(--color-border-dark)", color: "var(--color-text-muted)" }}
        />
      </div>

      {autofillErr && (
        <p className="mb-2 text-xs" style={{ color: "var(--color-error)" }}>
          {autofillErr}
        </p>
      )}

      <div className="flex flex-col gap-3">
        <div>
          <p className={labelCls} style={{ color: "var(--color-text-muted)" }}>
            Description
          </p>
          <input
            value={operation.description}
            onChange={(e) => set("description", e.target.value)}
            placeholder="What this tool does"
            className={inputCls}
            style={inputStyle}
          />
        </div>

        {transport === "http" && (
          <div className="flex gap-2">
            <div className="w-28 shrink-0">
              <p className={labelCls} style={{ color: "var(--color-text-muted)" }}>
                Method
              </p>
              <select
                value={operation.method ?? "GET"}
                onChange={(e) => set("method", e.target.value as WrapperOperation["method"])}
                className={`${inputCls} cursor-pointer`}
                style={selectStyle}
              >
                {HTTP_METHODS.map((m) => (
                  <option key={m} value={m}>
                    {m}
                  </option>
                ))}
              </select>
            </div>
            <div className="flex-1">
              <p className={labelCls} style={{ color: "var(--color-text-muted)" }}>
                Path
              </p>
              <input
                value={operation.path ?? ""}
                onChange={(e) => set("path", e.target.value)}
                placeholder="/resource/{id}"
                className={inputCls}
                style={inputStyle}
                required
              />
            </div>
          </div>
        )}

        {transport === "cli_subprocess" && (
          <div className="flex flex-col gap-2">
            <div>
              <p className={labelCls} style={{ color: "var(--color-text-muted)" }}>
                Subcommand
              </p>
              <input
                value={operation.subcommand ?? ""}
                onChange={(e) => set("subcommand", e.target.value)}
                placeholder="drive list"
                className={inputCls}
                style={inputStyle}
                required
              />
            </div>
            <div>
              <p className={labelCls} style={{ color: "var(--color-text-muted)" }}>
                Timeout (seconds)
              </p>
              <input
                type="number"
                value={operation.timeout_s ?? 30}
                onChange={(e) =>
                  set("timeout_s", Math.max(1, Math.min(300, Number(e.target.value))))
                }
                min={1}
                max={300}
                className={inputCls}
                style={inputStyle}
              />
              <p className="mt-1 text-xs" style={{ color: "var(--color-text-muted)" }}>
                1–300 s. Process is killed on expiry.
              </p>
            </div>
          </div>
        )}

        {/* Parameters */}
        <div>
          <div className="mb-1 flex items-center justify-between">
            <p className={labelCls} style={{ color: "var(--color-text-muted)" }}>
              Parameters
            </p>
            <button
              type="button"
              onClick={addParameter}
              className="text-xs underline"
              style={{ color: "var(--color-accent-text)" }}
            >
              + Add parameter
            </button>
          </div>

          {operation.parameters.length > 0 && (
            <div className="overflow-x-auto">
              <table className="w-full text-xs">
                <thead>
                  <tr style={{ color: "var(--color-text-muted)" }}>
                    <th className="pb-1 pr-2 text-left font-medium">Name</th>
                    <th className="pb-1 pr-2 text-left font-medium">In</th>
                    <th className="pb-1 pr-2 text-left font-medium">Type</th>
                    <th className="pb-1 pr-2 text-left font-medium">Description</th>
                    <th className="pb-1 pr-2 text-center font-medium">Req</th>
                    {transport === "cli_subprocess" && (
                      <th className="pb-1 pr-2 text-left font-medium">Flag / argv</th>
                    )}
                    <th className="pb-1" />
                  </tr>
                </thead>
                <tbody>
                  {operation.parameters.map((p, i) => (
                    <ParameterRow
                      key={paramKeys[i] ?? i}
                      parameter={p}
                      transport={transport}
                      onChange={(updated) => updateParameter(i, updated)}
                      onDelete={() => deleteParameter(i)}
                    />
                  ))}
                </tbody>
              </table>
            </div>
          )}

          {operation.parameters.length === 0 && (
            <p className="text-xs" style={{ color: "var(--color-text-muted)" }}>
              No parameters — this tool takes no input.
            </p>
          )}
        </div>

        {/* Response shape */}
        <div>
          <p className={labelCls} style={{ color: "var(--color-text-muted)" }}>
            Response shape{" "}
            <span className="font-normal opacity-60">
              (optional JSON — informational, does not validate API responses)
            </span>
          </p>
          <textarea
            value={responseShapeText}
            onChange={(e) => handleResponseShapeChange(e.target.value)}
            placeholder='{"id": "string", "name": "string"}'
            rows={3}
            className="w-full rounded-none border bg-transparent px-3 py-2 font-mono text-xs text-[var(--color-text-primary)] placeholder:text-[var(--color-text-muted)] outline-none"
            style={inputStyle}
          />
          {responseShapeErr && (
            <p className="mt-0.5 text-xs" style={{ color: "var(--color-error)" }}>
              {responseShapeErr}
            </p>
          )}
        </div>
      </div>

      {showTestPanel && wrapperId && (
        <div className="mt-3">
          <InlinePanel title={`Test: ${operation.name}`} onClose={() => setShowTestPanel(false)}>
            <OperationTestPanel
              wrapperId={wrapperId}
              operation={operation}
              onTestComplete={handleTestComplete}
            />
          </InlinePanel>
        </div>
      )}

      {confirmingAutofill && (
        <ConfirmModal
          title="Replace with AI draft?"
          description="Replace this operation's details with the AI draft?"
          onCancel={() => setConfirmingAutofill(false)}
          onConfirm={handleAutofill}
          confirmLabel="Replace"
          variant="danger"
        />
      )}
    </div>
  );
}
