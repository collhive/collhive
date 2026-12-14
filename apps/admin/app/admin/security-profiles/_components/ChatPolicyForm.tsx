"use client";

import { Check, Loader2 } from "lucide-react";

export interface ChatPolicyDraft {
  enabled: boolean;
  whitelist: string;
  blacklist: string;
  refusal_message: string;
}

interface ChatPolicyFormProps {
  draft: ChatPolicyDraft;
  onDraftChange: (patch: Partial<ChatPolicyDraft>) => void;
  saving: boolean;
  saved: boolean;
  onSave: () => void;
}

export function ChatPolicyForm({
  draft,
  onDraftChange,
  saving,
  saved,
  onSave,
}: ChatPolicyFormProps) {
  return (
    <div className="space-y-4">
      {/* Enabled toggle */}
      <div className="flex items-start gap-3">
        <input
          id="chat-policy-enabled"
          data-agent-id="chat-policy-enabled"
          type="checkbox"
          checked={draft.enabled}
          onChange={(e) => onDraftChange({ enabled: e.target.checked })}
          className="mt-0.5 h-4 w-4 cursor-pointer rounded-none"
          style={{ accentColor: "var(--color-warm-authority)" }}
        />
        <div>
          <label
            htmlFor="chat-policy-enabled"
            className="cursor-pointer text-sm text-[var(--color-text-primary)]"
          >
            Enable Chat Policy
          </label>
          <p className="text-xs" style={{ color: "var(--color-text-muted)" }}>
            When enabled, messages are evaluated against the whitelist and blacklist.
          </p>
        </div>
      </div>

      {/* Whitelist */}
      <div className="flex flex-col gap-1.5">
        <label
          className="text-xs font-semibold uppercase tracking-wider"
          style={{ color: "var(--color-text-secondary)" }}
          htmlFor="chat-policy-whitelist"
        >
          Whitelist
        </label>
        <textarea
          id="chat-policy-whitelist"
          data-agent-id="chat-policy-whitelist"
          rows={3}
          className="rounded-none px-3.5 py-2.5 text-sm text-[var(--color-text-primary)] outline-none"
          style={{
            background: "color-mix(in srgb, var(--color-text-primary) 4%, transparent)",
            border: "1px solid var(--color-border-dark)",
            resize: "vertical",
          }}
          value={draft.whitelist}
          onChange={(e) => onDraftChange({ whitelist: e.target.value })}
          placeholder="Topics or keywords users ARE allowed to discuss…"
        />
        <p className="text-xs" style={{ color: "var(--color-text-muted)" }}>
          Constrains chat to these topics. Leave blank to allow anything not on the blacklist.
        </p>
      </div>

      {/* Blacklist */}
      <div className="flex flex-col gap-1.5">
        <label
          className="text-xs font-semibold uppercase tracking-wider"
          style={{ color: "var(--color-text-secondary)" }}
          htmlFor="chat-policy-blacklist"
        >
          Blacklist
        </label>
        <textarea
          id="chat-policy-blacklist"
          data-agent-id="chat-policy-blacklist"
          rows={3}
          className="rounded-none px-3.5 py-2.5 text-sm text-[var(--color-text-primary)] outline-none"
          style={{
            background: "color-mix(in srgb, var(--color-text-primary) 4%, transparent)",
            border: "1px solid var(--color-border-dark)",
            resize: "vertical",
          }}
          value={draft.blacklist}
          onChange={(e) => onDraftChange({ blacklist: e.target.value })}
          placeholder="Topics or keywords that are always blocked…"
        />
        <p className="text-xs" style={{ color: "var(--color-text-muted)" }}>
          Blacklist always wins over whitelist. Matched messages are refused.
        </p>
      </div>

      {/* Refusal message */}
      <div className="flex flex-col gap-1.5">
        <label
          className="text-xs font-semibold uppercase tracking-wider"
          style={{ color: "var(--color-text-secondary)" }}
          htmlFor="chat-policy-refusal-message"
        >
          Refusal Message
        </label>
        <textarea
          id="chat-policy-refusal-message"
          data-agent-id="chat-policy-refusal-message"
          rows={2}
          className="rounded-none px-3.5 py-2.5 text-sm text-[var(--color-text-primary)] outline-none"
          style={{
            background: "color-mix(in srgb, var(--color-text-primary) 4%, transparent)",
            border: "1px solid var(--color-border-dark)",
            resize: "vertical",
          }}
          value={draft.refusal_message}
          onChange={(e) => onDraftChange({ refusal_message: e.target.value })}
          placeholder="Message shown to users when their request is blocked…"
        />
        <p className="text-xs" style={{ color: "var(--color-text-muted)" }}>
          Override the default refusal message for this policy.
        </p>
      </div>

      <div className="flex justify-end pt-2">
        <button
          type="button"
          onClick={onSave}
          disabled={saving}
          className="flex items-center gap-2 rounded-none px-4 py-2 text-sm font-semibold transition-opacity disabled:opacity-40"
          style={{ background: "var(--color-warm-authority)", color: "var(--color-on-accent)" }}
        >
          {saving ? (
            <Loader2 size={14} className="animate-spin" />
          ) : saved ? (
            <Check size={14} />
          ) : null}
          {saved ? "Saved!" : "Save"}
        </button>
      </div>
    </div>
  );
}
