"use client";

import { ApiError } from "@collhive/api-client";
import type { WrapperOperation, WrapperTestRunResponse } from "@collhive/types";
import { CheckCircle2, Loader2, XCircle } from "lucide-react";
import { useState } from "react";
import { Btn } from "@/app/admin/_components/Btn";
import { useClient } from "@/lib/client";
import { ParameterInput } from "./ParameterInput";

/**
 * `OperationTestModal`'s replacement — the SAME
 * parameters/result body, now plain content for an `InlinePanel` (the
 * caller supplies the panel's own header/title/Close) instead of a
 * `ConfirmModal`. Two callers: the per-operation "Test" button inside
 * `OperationEditor.tsx` (while actively editing a wrapper's operations)
 * and the MCP Servers table's row-level "Test operation" action
 * (`WrapperOperationTestPanel.tsx`, which adds the operation picker this
 * component doesn't need when there's only one operation to test).
 */
export function OperationTestPanel({
  wrapperId,
  operation,
  onTestComplete,
}: {
  wrapperId: string;
  operation: WrapperOperation;
  onTestComplete?: (result: WrapperTestRunResponse) => void;
}) {
  const client = useClient();
  const [args, setArgs] = useState<Record<string, unknown>>({});
  const [result, setResult] = useState<WrapperTestRunResponse | null>(null);
  const [loading, setLoading] = useState(false);
  const [notConnected, setNotConnected] = useState<string | null>(null);
  const [err, setErr] = useState<string | null>(null);

  function setArg(name: string, value: unknown) {
    setArgs((prev) => ({ ...prev, [name]: value }));
  }

  async function runTest() {
    setLoading(true);
    setResult(null);
    setNotConnected(null);
    setErr(null);
    try {
      const r = await client.admin.testWrapperOperation(wrapperId, operation.name, args);
      setResult(r);
      onTestComplete?.(r);
    } catch (e: unknown) {
      // The backend's 412 body is {detail: {error, wrapper_name}} (see
      // backend/services/api_wrappers.py::test_wrapper_operation); ApiError.detail
      // is typed `string` for the common {detail: string} shape but at runtime
      // carries whatever JSON `detail` was, so it needs an explicit cast here.
      if (e instanceof ApiError && e.status === 412) {
        const detail = e.detail as unknown as {
          error?: string;
          wrapper_name?: string;
          message?: string;
        };
        if (detail?.error === "not_connected") {
          setNotConnected(detail.wrapper_name ?? "this wrapper");
        } else {
          // `needs_key` / `key_no_place` carry a sentence saying what to do.
          setErr(typeof detail?.message === "string" ? detail.message : e.message);
        }
      } else {
        setErr(e instanceof Error ? e.message : "Test failed");
      }
    } finally {
      setLoading(false);
    }
  }

  return (
    <div className="flex flex-col gap-4">
      {notConnected && (
        <div
          className="rounded-none p-3"
          style={{
            background: "color-mix(in srgb, var(--color-attention) 8%, transparent)",
            border: "1px solid color-mix(in srgb, var(--color-attention) 25%, transparent)",
          }}
        >
          <p className="text-xs font-medium" style={{ color: "var(--color-accent-text)" }}>
            Not connected to {notConnected}
          </p>
          <p className="mt-1 text-xs" style={{ color: "var(--color-text-muted)" }}>
            You need to connect your account before testing this operation.
          </p>
        </div>
      )}

      {operation.parameters.length > 0 && (
        <div className="flex flex-col gap-2.5">
          <p
            className="text-xs font-semibold uppercase tracking-wider"
            style={{ color: "var(--color-text-muted)" }}
          >
            Parameters
          </p>
          {operation.parameters.map((p) => (
            <ParameterInput
              key={p.name}
              name={p.name}
              type={p.type}
              description={p.description}
              required={p.required}
              value={args[p.name]}
              onChange={(v) => setArg(p.name, v)}
            />
          ))}
        </div>
      )}

      {operation.parameters.length === 0 && (
        <p className="text-xs" style={{ color: "var(--color-text-muted)" }}>
          This operation takes no parameters.
        </p>
      )}

      {err && (
        <p className="text-xs" style={{ color: "var(--color-error)" }}>
          {err}
        </p>
      )}

      {result && (
        <div
          className="rounded-none border p-3"
          style={{
            borderColor:
              result.status === "success"
                ? "color-mix(in srgb, var(--color-success) 30%, transparent)"
                : "color-mix(in srgb, var(--color-error) 30%, transparent)",
            background:
              result.status === "success"
                ? "color-mix(in srgb, var(--color-success) 6%, transparent)"
                : "color-mix(in srgb, var(--color-error) 6%, transparent)",
          }}
        >
          <div className="mb-2 flex items-center gap-2">
            {result.status === "success" ? (
              <CheckCircle2 size={13} style={{ color: "var(--color-ok)" }} />
            ) : (
              <XCircle size={13} style={{ color: "var(--color-error)" }} />
            )}
            <span className="text-xs font-medium text-[var(--color-text-primary)]">
              {result.status === "success" ? "SUCCESS" : "FAILED"} ({result.latency_ms}ms)
            </span>
          </div>

          {result.response_preview && (
            <pre
              className="max-h-48 overflow-auto rounded-none p-2 text-xs"
              style={{
                background: "var(--color-surface-elevated)",
                color: "var(--color-text-secondary)",
                whiteSpace: "pre-wrap",
                wordBreak: "break-all",
              }}
            >
              {result.response_preview}
              {result.truncated && (
                <span style={{ color: "var(--color-text-muted)" }}>
                  {"\n"}… (truncated to 4 KB)
                </span>
              )}
            </pre>
          )}

          {result.error_message && (
            <pre
              className="mt-1 text-xs"
              style={{ color: "var(--color-error)", whiteSpace: "pre-wrap" }}
            >
              {result.error_message}
            </pre>
          )}
        </div>
      )}

      <div>
        <Btn onClick={runTest} disabled={loading} data-agent-id={`btn-run-test-${operation.name}`}>
          {loading ? <Loader2 size={13} className="animate-spin" /> : null}
          {loading ? "Testing…" : result ? "Test again" : "Run test"}
        </Btn>
      </div>
    </div>
  );
}
