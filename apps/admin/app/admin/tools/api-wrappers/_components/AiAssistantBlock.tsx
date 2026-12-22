"use client";

import { ConfirmModal } from "@collhive/chat-ui";
import type { WrapperDiscoverResult, WrapperOperation } from "@collhive/types";
import { ChevronDown, ChevronUp, Loader2, Sparkles, TriangleAlert } from "lucide-react";
import { useState } from "react";
import { Btn } from "@/app/admin/_components/Btn";
import { useClient } from "@/lib/client";

const inputCls =
  "w-full rounded-none border bg-transparent px-3 py-2 text-sm text-[var(--color-text-primary)] placeholder:text-[var(--color-text-muted)] outline-none";
const inputStyle = { borderColor: "var(--color-border-dark)" };

export function AiAssistantBlock({
  transport,
  hasExistingOps,
  onDiscovered,
}: {
  transport: "http" | "cli_subprocess";
  hasExistingOps: boolean;
  onDiscovered: (ops: WrapperOperation[]) => void;
}) {
  const client = useClient();

  const [expanded, setExpanded] = useState(false);
  const [sourceType, setSourceType] = useState<"url" | "cli_help">(
    transport === "http" ? "url" : "cli_help"
  );
  const [url, setUrl] = useState("");
  const [cliHelp, setCliHelp] = useState("");
  const [followLinks, setFollowLinks] = useState(true);
  const [discovering, setDiscovering] = useState(false);
  const [result, setResult] = useState<WrapperDiscoverResult | null>(null);
  const [err, setErr] = useState<string | null>(null);
  // Replaces a bare `window.confirm` — "confirmations stay
  // modal" (nothing typed, so a ConfirmModal is right, not an inline band).
  const [confirmingApply, setConfirmingApply] = useState(false);

  async function handleDiscover() {
    setErr(null);
    setResult(null);
    setDiscovering(true);
    try {
      const r = await client.admin.discoverWrapperOperations({
        transport,
        source_type: sourceType,
        url: sourceType === "url" ? url.trim() : undefined,
        cli_help_output: sourceType === "cli_help" ? cliHelp : undefined,
        follow_links: followLinks,
      });
      setResult(r);
    } catch (e) {
      setErr(e instanceof Error ? e.message : "Discovery failed");
    } finally {
      setDiscovering(false);
    }
  }

  function handleApply() {
    if (!result) return;
    if (hasExistingOps) {
      setConfirmingApply(true);
      return;
    }
    applyDiscoveredOps();
  }

  function applyDiscoveredOps() {
    if (!result) return;
    const ops: WrapperOperation[] = result.operations.map((op) => ({
      name: op.name,
      description: op.description ?? "",
      method: op.method as WrapperOperation["method"],
      path: op.path,
      subcommand: op.subcommand,
      args_template: op.args_template,
      parameters: (op.parameters ?? []).map((p) => ({
        name: String(p.name ?? ""),
        param_in: (p.param_in ?? "query") as WrapperOperation["parameters"][number]["param_in"],
        type: (p.type ?? "string") as WrapperOperation["parameters"][number]["type"],
        description: String(p.description ?? ""),
        required: Boolean(p.required),
      })),
      response_shape: op.response_shape ?? null,
      enabled: true,
      _ai_generated: true,
    }));
    onDiscovered(ops);
    setResult(null);
  }

  function confirmApply() {
    setConfirmingApply(false);
    applyDiscoveredOps();
  }

  return (
    <div
      className="rounded-none border"
      style={{
        borderColor: "var(--color-border-dark)",
        background: "color-mix(in srgb, var(--color-text-primary) 1.5%, transparent)",
      }}
    >
      {/* Collapsible header */}
      <button
        type="button"
        className="flex w-full items-center gap-2 px-4 py-3 text-left"
        onClick={() => setExpanded((v) => !v)}
      >
        <Sparkles size={14} style={{ color: "var(--color-accent-text)" }} />
        <span
          className="flex-1 text-xs font-semibold"
          style={{ color: "var(--color-accent-text)" }}
        >
          AI assistant — auto-discover operations
        </span>
        {expanded ? (
          <ChevronUp size={14} style={{ color: "var(--color-text-muted)" }} />
        ) : (
          <ChevronDown size={14} style={{ color: "var(--color-text-muted)" }} />
        )}
      </button>

      {expanded && (
        <div
          className="flex flex-col gap-4 border-t px-4 pb-4 pt-3"
          style={{ borderColor: "var(--color-border-dark)" }}
        >
          <p className="text-xs" style={{ color: "var(--color-text-muted)" }}>
            Point the assistant at your API docs or paste CLI help output — it will discover
            operations and pre-fill the form. You review and save as usual.
          </p>

          {/* Source type picker (only show both options for HTTP; CLI defaults to cli_help) */}
          {transport === "http" && (
            <div className="flex gap-3">
              {(["url", "cli_help"] as const).map((t) => (
                <button
                  key={t}
                  type="button"
                  onClick={() => setSourceType(t)}
                  className="rounded-none border px-3 py-1.5 text-xs"
                  style={{
                    borderColor:
                      sourceType === t ? "var(--color-warm-authority)" : "var(--color-border-dark)",
                    color:
                      sourceType === t ? "var(--color-accent-text)" : "var(--color-text-muted)",
                    background:
                      sourceType === t
                        ? "color-mix(in srgb, var(--color-attention) 8%, transparent)"
                        : "transparent",
                  }}
                >
                  {t === "url" ? "Docs URL" : "CLI help output"}
                </button>
              ))}
            </div>
          )}

          {sourceType === "url" && (
            <div className="flex flex-col gap-2">
              <input
                value={url}
                onChange={(e) => setUrl(e.target.value)}
                placeholder="https://developers.notion.com/reference/intro"
                className={inputCls}
                style={inputStyle}
              />
              <label
                className="flex cursor-pointer items-center gap-2 text-xs"
                style={{ color: "var(--color-text-muted)" }}
              >
                <input
                  type="checkbox"
                  checked={followLinks}
                  onChange={(e) => setFollowLinks(e.target.checked)}
                  className="shrink-0"
                />
                Follow same-origin links one level deep (max {20} pages)
              </label>
            </div>
          )}

          {sourceType === "cli_help" && (
            <div className="flex flex-col gap-1">
              <p className="text-xs" style={{ color: "var(--color-text-muted)" }}>
                Run a help command and paste its output below (JSON preferred):
              </p>
              <code
                className="rounded-none px-2 py-1 text-xs"
                style={{
                  background: "color-mix(in srgb, var(--color-text-primary) 5%, transparent)",
                  color: "var(--color-text-secondary)",
                }}
              >
                $ my-cli --help --output=json
              </code>
              <textarea
                value={cliHelp}
                onChange={(e) => setCliHelp(e.target.value)}
                rows={7}
                placeholder="(paste JSON or plain-text help output)"
                className="w-full rounded-none border bg-transparent px-3 py-2 font-mono text-xs text-[var(--color-text-primary)] placeholder:text-[var(--color-text-muted)] outline-none"
                style={inputStyle}
              />
            </div>
          )}

          {err && (
            <p className="text-xs" style={{ color: "var(--color-error)" }}>
              {err}
            </p>
          )}

          <div className="flex items-center gap-2">
            <Btn onClick={handleDiscover} disabled={discovering}>
              {discovering ? (
                <Loader2 size={13} className="animate-spin" />
              ) : (
                <Sparkles size={13} />
              )}
              {discovering ? "Discovering…" : "Auto-discover"}
            </Btn>
            <p className="text-xs" style={{ color: "var(--color-text-muted)" }}>
              Uses your Studio Assistant model budget.
            </p>
          </div>

          {result && (
            <div
              className="flex flex-col gap-2 rounded-none border p-3"
              style={{ borderColor: "var(--color-border-dark)" }}
            >
              <p className="text-sm font-medium text-[var(--color-text-primary)]">
                Discovered {result.operations.length} operation
                {result.operations.length !== 1 ? "s" : ""}.
              </p>

              {result.notes.length > 0 && (
                <ul className="flex flex-col gap-0.5">
                  {result.notes.map((n) => (
                    <li
                      key={n}
                      className="flex items-start gap-1.5 text-xs"
                      style={{ color: "var(--color-text-muted)" }}
                    >
                      <TriangleAlert size={11} className="mt-0.5 shrink-0" />
                      {n}
                    </li>
                  ))}
                </ul>
              )}

              {result.operations.length > 0 && (
                <div className="flex gap-2">
                  <Btn onClick={handleApply}>Apply to form — review before save</Btn>
                  <Btn variant="ghost" onClick={() => setResult(null)}>
                    Discard
                  </Btn>
                </div>
              )}
            </div>
          )}
        </div>
      )}

      {confirmingApply && (
        <ConfirmModal
          title="Replace current operations?"
          description="Replace the current operations with the AI-discovered ones? This cannot be undone."
          onCancel={() => setConfirmingApply(false)}
          onConfirm={confirmApply}
          confirmLabel="Replace"
          variant="danger"
        />
      )}
    </div>
  );
}
