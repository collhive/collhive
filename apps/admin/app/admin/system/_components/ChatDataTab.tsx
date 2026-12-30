"use client";

import type { SystemConfigPatch, TenantConfigPatch } from "@collhive/types";
import { Field } from "@/app/admin/_components/Field";
import { Input } from "@/app/admin/_components/Input";
import {
  CHAT_PERSONAS_LIMIT_MAX,
  CHAT_PERSONAS_LIMIT_MIN,
  chatPersonasLimitError,
  chatPersonasLimitFromInput,
} from "@/lib/chatPersonasLimit";
import {
  CHAT_TURN_LIMIT_MAX,
  CHAT_TURN_LIMIT_MIN,
  chatTurnLimitError,
  chatTurnLimitFromInput,
} from "@/lib/chatTurnLimit";
import { historyLimitError, historyLimitFromInput } from "@/lib/historyLimit";
import { summaryLimitError, summaryLimitFromInput } from "@/lib/summaryLimit";
import { Toggle } from "./Toggle";

const inputClass =
  "rounded-none px-3.5 py-2.5 text-sm text-[var(--color-text-primary)] outline-none";
const inputStyle = {
  background: "color-mix(in srgb, var(--color-text-primary) 4%, transparent)",
  border: "1px solid var(--color-border-dark)",
};

export function ChatDataTab({
  draft,
  systemDraft,
  saveError,
  onDraftChange,
  onSystemDraftChange,
}: {
  draft: TenantConfigPatch;
  systemDraft: SystemConfigPatch;
  saveError: string | null;
  onDraftChange: (patch: Partial<TenantConfigPatch>) => void;
  onSystemDraftChange: (patch: Partial<SystemConfigPatch>) => void;
}) {
  return (
    <div>
      {saveError && (
        <p className="mb-4 text-xs" style={{ color: "var(--color-error)" }}>
          {saveError}
        </p>
      )}

      <div className="max-w-lg space-y-6">
        <Field label="Detailed View Mode" id="system-detailed-view-mode">
          <select
            id="system-detailed-view-mode"
            className={inputClass}
            style={inputStyle}
            value={draft.detailed_view_mode ?? "default_off"}
            onChange={(e) =>
              onDraftChange({
                detailed_view_mode: e.target.value as TenantConfigPatch["detailed_view_mode"],
              })
            }
          >
            <option value="locked_on">Locked On</option>
            <option value="default_on">Default On (user can toggle off)</option>
            <option value="default_off">Default Off (user can toggle on)</option>
            <option value="locked_off">Locked Off</option>
          </select>
        </Field>

        <div className="border-t pt-6" style={{ borderColor: "var(--color-border-dark)" }}>
          <p
            className="mb-4 text-xs font-semibold uppercase tracking-wider"
            style={{ color: "var(--color-text-muted)" }}
          >
            Tool Approval
          </p>
          <Field label="Ask before a tool runs" id="system-ask-before-tool">
            <select
              id="system-ask-before-tool"
              className={inputClass}
              style={inputStyle}
              value={systemDraft.ask_before_tool ?? "write_tools"}
              onChange={(e) =>
                onSystemDraftChange({
                  ask_before_tool: e.target.value as SystemConfigPatch["ask_before_tool"],
                })
              }
            >
              <option value="write_tools">Write tools</option>
              <option value="destructive_only">Destructive tools only</option>
              <option value="never">Never</option>
            </select>
            <p className="mt-1.5 text-xs" style={{ color: "var(--color-text-muted)" }}>
              Applies to every tool left on Default. Write tools asks before anything not marked
              read-only, tools with no classification included. The employee approves or declines in
              chat; a tool can also be set to Ask or Don&apos;t ask on its server page.
            </p>
          </Field>
          <div className="mt-6 space-y-4">
            <Toggle
              id="system-automations-allow-writes"
              checked={systemDraft.automations_allow_writes ?? true}
              onChange={(v) => onSystemDraftChange({ automations_allow_writes: v })}
              label="Allow automations to write"
            />
            <p className="text-xs" style={{ color: "var(--color-text-muted)" }}>
              On: an employee can approve a write tool for a step of their own automation, and the
              step may then use it while it runs on its own. Off: every automation is read-only
              again; approvals already given are kept but do nothing until you turn this back on.
              Security profiles, access and the employee&apos;s tool view still apply to every call.
            </p>
          </div>
          <div className="mt-6 space-y-4">
            <Toggle
              id="system-push-notifications"
              checked={systemDraft.push_notifications_enabled ?? true}
              onChange={(v) => onSystemDraftChange({ push_notifications_enabled: v })}
              label="Phone and desktop notifications"
            />
            <p className="text-xs" style={{ color: "var(--color-text-muted)" }}>
              On: an employee can turn on notifications for a device from the chat&apos;s settings
              menu. A notification names the persona or automation and the conversation title, never
              the message, and is sent only when no device of theirs has that conversation open. It
              goes through the browser&apos;s own push service (Google, Apple, Mozilla or
              Microsoft), so this server needs outbound HTTPS to it. Off: the Notifications item is
              hidden and nothing is sent; devices already registered are kept and work again when
              you turn this back on.
            </p>
          </div>
        </div>

        <div className="border-t pt-6" style={{ borderColor: "var(--color-border-dark)" }}>
          <p
            className="mb-4 text-xs font-semibold uppercase tracking-wider"
            style={{ color: "var(--color-text-muted)" }}
          >
            Tool Error Handling
          </p>
          <Field label="When a tool call fails" id="system-tool-error-policy">
            <select
              id="system-tool-error-policy"
              className={inputClass}
              style={inputStyle}
              value={systemDraft.tool_error_policy ?? "retry_read_only"}
              onChange={(e) =>
                onSystemDraftChange({
                  tool_error_policy: e.target.value as SystemConfigPatch["tool_error_policy"],
                })
              }
            >
              <option value="terminate">Stop the turn</option>
              <option value="retry_read_only">Let the assistant retry read-only tools</option>
              <option value="retry_all">Let the assistant retry any tool</option>
            </select>
            <p className="mt-1.5 text-xs" style={{ color: "var(--color-text-muted)" }}>
              {systemDraft.tool_error_policy === "terminate" && (
                <>A failed tool call ends the turn immediately — no self-correction.</>
              )}
              {(systemDraft.tool_error_policy ?? "retry_read_only") === "retry_read_only" && (
                <>
                  The assistant can recover from a bad argument, but only on tools classified{" "}
                  <span style={{ color: "var(--color-text-secondary)" }}>read-only</span> below.
                </>
              )}
              {systemDraft.tool_error_policy === "retry_all" && (
                <span style={{ color: "var(--color-attention)" }}>
                  Includes tools that change data. A retry may re-apply a side effect that already
                  partially landed.
                </span>
              )}
            </p>
            <p className="mt-2 text-xs" style={{ color: "var(--color-text-muted)" }}>
              Unclassified skills (no read-only/writes classification set) are treated as mutating
              and are never retried, regardless of this setting — see the badges on the{" "}
              <span style={{ color: "var(--color-text-secondary)" }}>Skills</span> page.
            </p>
          </Field>
        </div>

        <div className="border-t pt-6" style={{ borderColor: "var(--color-border-dark)" }}>
          <p
            className="mb-4 text-xs font-semibold uppercase tracking-wider"
            style={{ color: "var(--color-text-muted)" }}
          >
            Concurrent Turns
          </p>
          <Input
            label="Running turns per user"
            id="system-chat-user-running-turns-limit"
            type="number"
            inputMode="numeric"
            min={CHAT_TURN_LIMIT_MIN}
            max={CHAT_TURN_LIMIT_MAX}
            step={1}
            value={systemDraft.chat_user_running_turns_limit ?? ""}
            onChange={(e) =>
              onSystemDraftChange({
                chat_user_running_turns_limit: chatTurnLimitFromInput(e.target.value),
              })
            }
            error={chatTurnLimitError(systemDraft.chat_user_running_turns_limit)}
            helper={`How many chat turns one person may have running at once, across their conversations (${CHAT_TURN_LIMIT_MIN}–${CHAT_TURN_LIMIT_MAX}). A turn over the limit waits, shown as "Waiting for your other conversations to finish", and starts when one of theirs ends. A turn that is paused does not count.`}
          />
        </div>

        <div className="border-t pt-6" style={{ borderColor: "var(--color-border-dark)" }}>
          <p
            className="mb-4 text-xs font-semibold uppercase tracking-wider"
            style={{ color: "var(--color-text-muted)" }}
          >
            Personas per Turn
          </p>
          <Input
            label="Personas per turn"
            id="system-chat-max-personas-per-turn"
            type="number"
            inputMode="numeric"
            min={CHAT_PERSONAS_LIMIT_MIN}
            max={CHAT_PERSONAS_LIMIT_MAX}
            step={1}
            value={systemDraft.chat_max_personas_per_turn ?? ""}
            onChange={(e) =>
              onSystemDraftChange({
                chat_max_personas_per_turn: chatPersonasLimitFromInput(e.target.value),
              })
            }
            error={chatPersonasLimitError(systemDraft.chat_max_personas_per_turn)}
            helper={`The most personas that may answer one message, each in its own bubble (${CHAT_PERSONAS_LIMIT_MIN}–${CHAT_PERSONAS_LIMIT_MAX}). After a persona answers, the router decides whether another of the conversation's personas is needed. 1 turns this off: one persona answers each message. It applies only to conversations with more than one persona.`}
          />
        </div>

        <div className="border-t pt-6" style={{ borderColor: "var(--color-border-dark)" }}>
          <p
            className="mb-4 text-xs font-semibold uppercase tracking-wider"
            style={{ color: "var(--color-text-muted)" }}
          >
            Conversation History
          </p>
          <Input
            label="Conversation history limit"
            id="system-history-max-tokens"
            type="number"
            inputMode="numeric"
            min={1}
            step={1}
            value={systemDraft.history_max_tokens ?? ""}
            onChange={(e) =>
              onSystemDraftChange({ history_max_tokens: historyLimitFromInput(e.target.value) })
            }
            error={historyLimitError(systemDraft.history_max_tokens)}
            helper="The most conversation history, in estimated tokens, that any model call of a chat turn may carry (default 16000, roughly two hundred ordinary messages). Newest messages are kept first, and each call is also trimmed to its own model's context window."
          />
        </div>

        <div className="border-t pt-6" style={{ borderColor: "var(--color-border-dark)" }}>
          <p
            className="mb-4 text-xs font-semibold uppercase tracking-wider"
            style={{ color: "var(--color-text-muted)" }}
          >
            Conversation Summary
          </p>
          <div className="space-y-4">
            <Toggle
              id="system-summarise-older-messages"
              checked={systemDraft.summarise_older_messages ?? true}
              onChange={(v) => onSystemDraftChange({ summarise_older_messages: v })}
              label="Summarise older messages"
            />
            <p className="text-xs" style={{ color: "var(--color-text-muted)" }}>
              When a model call cannot carry the whole conversation, the older messages are
              summarised and the summary is sent in their place, so a long chat keeps its start. It
              costs nothing until messages would otherwise be dropped. The summary is written by the
              &ldquo;Conversation summary&rdquo; model (Models page), or by the answering persona's
              own model when that is empty, and shown to the employee under &ldquo;Show
              summary&rdquo;.
            </p>
            <Input
              label="Summary size"
              id="system-summary-max-tokens"
              type="number"
              inputMode="numeric"
              min={1}
              step={1}
              disabled={systemDraft.summarise_older_messages === false}
              value={systemDraft.summary_max_tokens ?? ""}
              onChange={(e) =>
                onSystemDraftChange({ summary_max_tokens: summaryLimitFromInput(e.target.value) })
              }
              error={summaryLimitError(systemDraft.summary_max_tokens)}
              helper="The most tokens the summary may take (default 2000). It counts as part of the conversation history, so a longer summary leaves room for fewer recent messages."
            />
          </div>
        </div>

        <div className="border-t pt-6" style={{ borderColor: "var(--color-border-dark)" }}>
          <p
            className="mb-4 text-xs font-semibold uppercase tracking-wider"
            style={{ color: "var(--color-text-muted)" }}
          >
            Conversation Retention
          </p>
          <Field label="Retain conversations for" id="system-retention">
            <select
              id="system-retention"
              className={inputClass}
              style={inputStyle}
              value={draft.conversation_retention_days?.toString() ?? "null"}
              onChange={(e) => {
                const v = e.target.value;
                onDraftChange({
                  conversation_retention_days: v === "null" ? null : Number(v),
                });
              }}
            >
              <option value="null">Forever (default)</option>
              <option value="30">30 days</option>
              <option value="90">90 days</option>
              <option value="180">180 days</option>
              <option value="365">365 days</option>
            </select>
            <p className="mt-1.5 text-xs" style={{ color: "var(--color-text-muted)" }}>
              Conversations older than this will be permanently deleted on the next daily sweep.
              Message content is unrecoverable after deletion.
            </p>
          </Field>
        </div>
      </div>
    </div>
  );
}
