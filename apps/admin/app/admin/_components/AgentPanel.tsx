"use client";

import {
  ImprovePromptButton,
  ImprovePromptPanel,
  ImprovePromptUndo,
  setMarkdownWorkerFactory,
  useImprovePrompt,
} from "@collhive/chat-ui";
import { createMarkdownWorker } from "@collhive/chat-ui/src/markdownWorkerWeb";
import { usePathname } from "next/navigation";
import type React from "react";
import { useEffect, useRef, useState } from "react";
import { uploadErrorText } from "@/lib/adminAgentFiles";
import { useClient } from "@/lib/client";
import { useCurrentAdmin } from "@/lib/useCurrentAdmin";
import type { AdminFileChip } from "../_lib/adminTurn";
import { useAdminAgent } from "../_lib/useAdminAgent";
import { useAdminAgentFiles } from "../_lib/useAdminAgentFiles";
import { AdminMessageBubble } from "./AdminMessageBubble";
import { AgentPanelToggle } from "./AgentPanelToggle";
import { AttachButton } from "./AttachButton";
import { FileChip } from "./FileChip";

// The assistant's answers are Markdown; a long one is parsed in a Web
// Worker, registered once here at the client entry of the panel, as apps/web does.
setMarkdownWorkerFactory(createMarkdownWorker);

// Token aliases — this used to be a private hard-coded
// palette (`#C8AB6B`, `#FFFFFF`, `#5C5C5C`, `#0D0F12`, and 8%/4% literal
// white washes) that never repainted for the light theme. `surfaceSm` mirrors the
// design's composer-input wash (`color-mix(in srgb, var(--color-text-primary) 4%, transparent)`,
// not yet a token) generalised via `color-mix` against `--color-text-primary`
// so it inverts correctly in light instead of staying a literal white tint.
const T = {
  gold: "var(--color-warm-authority)",
  goldBorder: "var(--color-border-accent)",
  surfaceSm: "color-mix(in srgb, var(--color-text-primary) 4%, transparent)",
  borderDark: "var(--color-border-dark)",
  textPrimary: "var(--color-text-primary)",
  textMuted: "var(--color-text-muted)",
  ink: "var(--color-on-accent)",
} as const;

export function AgentPanel({ className }: { className?: string }) {
  const { turns, isStreaming, ready, connection, send, reset, respondConfirm, downloadFile } =
    useAdminAgent();
  const attachments = useAdminAgentFiles();
  // The Debug toggle follows the caller's per-user grant
  // (`/api/me`'s `can_debug`), the same flag the server gates the payloads on.
  const { canDebug, canImprovePrompt } = useCurrentAdmin();
  const client = useClient();
  const pathname = usePathname();
  const [input, setInput] = useState("");
  const inputRef = useRef<HTMLTextAreaElement>(null);
  // "Improve my prompt": one call on the draft; the suggestion waits in a panel and the draft
  // changes only through Use (Undo until the next send). Offered only when an admin has set the
  // Prompt improvement model list (`/api/me`'s `can_improve_prompt`) and the box has text.
  const improve = useImprovePrompt((draft) =>
    client.admin.improveAdminPrompt({
      draft,
      page: pathname ?? undefined,
      files: attachments.files.map((f) => ({
        name: f.name,
        media_type: f.mediaType || undefined,
        size: f.size,
      })),
    })
  );
  const showImprove = canImprovePrompt && input.trim().length > 0 && !isStreaming;
  const [detailed, setDetailed] = useState(false);
  const [debug, setDebug] = useState(false);
  const [resetting, setResetting] = useState(false);
  const [downloadError, setDownloadError] = useState<string | null>(null);
  const bottomRef = useRef<HTMLDivElement>(null);

  // biome-ignore lint/correctness/useExhaustiveDependencies: scroll on turn/stream changes
  useEffect(() => {
    bottomRef.current?.scrollIntoView({ behavior: "smooth" });
  }, [turns, isStreaming]);

  function handleSend() {
    const text = input.trim();
    // Not ready (socket closed or history still loading): keep what was typed
    // and send nothing; Send is disabled and the text goes with a later press.
    if (!text || !ready || isStreaming || attachments.busy) return;
    // The files leave the composer only once the prompt was accepted.
    const files = attachments.peek();
    const sent = send(text, {
      detailed,
      debug: canDebug && debug,
      ...(files.length > 0 ? { files } : {}),
    });
    if (sent) {
      attachments.take();
      setInput("");
      improve.close();
      improve.clearUndo();
    }
  }

  function keepMine() {
    improve.close();
    inputRef.current?.focus();
  }

  function applyRewrite(rewrite: string) {
    improve.rememberUndo(input);
    setInput(rewrite);
    improve.close();
    inputRef.current?.focus();
  }

  function undoRewrite() {
    if (improve.undoText === null) return;
    setInput(improve.undoText);
    improve.clearUndo();
    inputRef.current?.focus();
  }

  function handleKeyDown(e: React.KeyboardEvent<HTMLTextAreaElement>) {
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      handleSend();
    }
  }

  async function handleDownload(file: AdminFileChip) {
    setDownloadError(null);
    try {
      await downloadFile(file);
    } catch (e) {
      setDownloadError(uploadErrorText(e, `${file.name} could not be downloaded.`));
    }
  }

  async function handleReset() {
    if (resetting) return;
    setResetting(true);
    try {
      await reset();
    } finally {
      setResetting(false);
    }
  }

  return (
    <div
      className={`flex h-full flex-col ${className ?? ""}`}
      style={{ background: "var(--color-chrome)" }}
    >
      {/* Toolbar */}
      <div
        className="flex shrink-0 items-center gap-1.5 px-3 py-1.5"
        style={{ borderBottom: `1px solid ${T.borderDark}` }}
      >
        <AgentPanelToggle
          label="Detailed"
          active={detailed}
          onClick={() => setDetailed((v) => !v)}
        />
        {canDebug && (
          <AgentPanelToggle label="Debug" active={debug} onClick={() => setDebug((v) => !v)} />
        )}
        <div className="flex-1" />
        <button
          type="button"
          onClick={handleReset}
          disabled={resetting || isStreaming || !ready}
          className="rounded-none px-2 py-0.5 text-[10px] font-medium uppercase tracking-wider transition-colors disabled:opacity-40"
          style={{ border: `1px solid ${T.borderDark}`, color: T.textMuted }}
        >
          {resetting ? "…" : "Reset"}
        </button>
      </div>

      {/* Message list */}
      <div
        className="flex-1 space-y-4 overflow-y-auto px-4 py-4"
        style={{ background: "var(--color-ink)" }}
      >
        {turns.length === 0 && (
          <p className="pt-8 text-center text-xs" style={{ color: T.textMuted }}>
            Ask me to help configure skills, RBAC, MCP servers, or providers.
          </p>
        )}
        {turns.map((turn) => (
          <AdminMessageBubble
            key={turn.id}
            turn={turn}
            detailedView={detailed}
            debugView={canDebug && debug}
            onRespondConfirm={respondConfirm}
            onDownloadFile={handleDownload}
          />
        ))}
        <div ref={bottomRef} />
      </div>

      {/* Input */}
      <div className="shrink-0 p-3" style={{ borderTop: `1px solid ${T.borderDark}` }}>
        {attachments.files.length > 0 && (
          <ul aria-label="Files to send" className="mb-2 flex flex-wrap gap-1 list-none">
            {attachments.files.map((f) => (
              <li key={f.key} className="min-w-0">
                <FileChip
                  name={f.name}
                  size={f.size}
                  state={f.status === "ready" ? undefined : f.status}
                  detail={f.error}
                  onRemove={() => attachments.remove(f.key)}
                />
              </li>
            ))}
          </ul>
        )}
        {connection === "lost" && (
          <p className="mb-2 text-xs" role="alert" style={{ color: "var(--color-error)" }}>
            Not connected. Reload the page.
          </p>
        )}
        {downloadError && (
          <p className="mb-2 text-xs" role="alert" style={{ color: "var(--color-error)" }}>
            {downloadError}
          </p>
        )}
        {attachments.notice && (
          <p className="mb-2 text-xs" role="status" style={{ color: T.textMuted }}>
            {attachments.notice}
          </p>
        )}
        <ImprovePromptPanel
          phase={improve.phase}
          onUse={applyRewrite}
          onKeep={keepMine}
          onRetry={() => void improve.run(input)}
        />
        {improve.undoText !== null && <ImprovePromptUndo onUndo={undoRewrite} />}
        <div
          className="flex items-end gap-2 rounded-none p-2"
          style={{
            background: T.surfaceSm,
            border: `1px solid ${T.borderDark}`,
            transition: "border-color 150ms",
          }}
          onFocusCapture={(e) => {
            (e.currentTarget as HTMLDivElement).style.borderColor = T.goldBorder;
          }}
          onBlurCapture={(e) => {
            (e.currentTarget as HTMLDivElement).style.borderColor = T.borderDark;
          }}
        >
          <AttachButton onFiles={attachments.add} disabled={isStreaming} />
          <textarea
            ref={inputRef}
            rows={2}
            value={input}
            onChange={(e) => setInput(e.target.value)}
            onKeyDown={handleKeyDown}
            placeholder="Ask the assistant…"
            disabled={isStreaming}
            data-ready={ready ? "true" : "false"}
            className="flex-1 resize-none bg-transparent text-sm outline-none disabled:opacity-50"
            style={{ color: T.textPrimary }}
          />
          {showImprove && (
            <ImprovePromptButton
              running={improve.phase.kind === "running"}
              onClick={() => void improve.run(input)}
            />
          )}
          <button
            type="button"
            onClick={handleSend}
            disabled={!input.trim() || !ready || isStreaming || attachments.busy}
            className="flex h-7 w-7 shrink-0 items-center justify-center rounded-none transition-opacity disabled:opacity-40"
            style={{ background: T.gold }}
            aria-label="Send"
          >
            <svg viewBox="0 0 16 16" fill={T.ink} className="h-3.5 w-3.5">
              <title>Send</title>
              <path d="M1.724 1.053a.5.5 0 0 0-.714.545l1.403 4.85a.5.5 0 0 0 .397.354l5.69.953L2.81 8.708a.5.5 0 0 0-.397.354l-1.403 4.85a.5.5 0 0 0 .714.545l13-6.5a.5.5 0 0 0 0-.894l-13-6.5z" />
            </svg>
          </button>
        </div>
      </div>
    </div>
  );
}
