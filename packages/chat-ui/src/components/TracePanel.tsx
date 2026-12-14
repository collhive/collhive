import {
  ACCESS_GRANTED_LABEL,
  describeConversationSummarised,
  describeConversationSummaryFailed,
  describeFallback,
  describeHistoryFit,
  describeModelCut,
  describeRefused,
  describeRegenerated,
  describeRetrying,
  describeServiceCall,
  describeSkipped,
  describeStepModels,
  describeToolCalled,
  describeToolConfirm,
  describeToolLimitPaused,
  describeToolResult,
  describeToolResultCompacted,
  describeUserChoice,
  formatTraceTimestamp,
  hasToolCallArgs,
  mergeGrantedChecks,
  type ServiceCallPayload,
  serviceCallDebugLogs,
  traceEventArgumentsBlock,
} from "@collhive/chat-core";
import type {
  ClarificationRequestedPayload,
  ConversationSummarisedPayload,
  ConversationSummaryFailedPayload,
  DirectAnswerPayload,
  ErrorPayload,
  HistoryFitPayload,
  LlmFallbackPayload,
  LlmFallbackSkippedPayload,
  LlmRefusedPayload,
  LlmRetryingPayload,
  LlmStepModelsPayload,
  LlmStreamRegeneratedPayload,
  OutputValidationRetryPayload,
  PersonaConsultedPayload,
  RbacCheckPayload,
  RbacDeniedPayload,
  RoutedPayload,
  SkillSelectedPayload,
  StepLimitReachedPayload,
  ToolCallDeduplicatedPayload,
  ToolCalledPayload,
  ToolConfirmPayload,
  ToolLimitPausedPayload,
  ToolSelectedPayload,
  TraceEventFrame,
  UserChoicePayload,
} from "@collhive/types";
import {
  Archive,
  ArrowLeft,
  ArrowLeftRight,
  ArrowRight,
  Check,
  ChevronDown,
  ChevronRight,
  ChevronUp,
  CircleAlert,
  CircleDot,
  CircleHelp,
  Cog,
  CornerUpRight,
  Diamond,
  Dot,
  History,
  type LucideIcon,
  Pause,
  RefreshCw,
  Repeat,
  RotateCw,
  ShieldCheck,
  Target,
  TriangleAlert,
  Wrench,
  X,
} from "lucide-react";
import { Fragment, useEffect, useState } from "react";
import CopyButton from "./CopyButton";

interface Props {
  events: TraceEventFrame[];
  done: boolean;
}

const HIDDEN_EVENTS = new Set([
  "identity_proxied",
  "response_synthesized",
  "llm_request_payload",
  "llm_response_payload",
  // The turn's recorded error code — the error line already
  // says what went wrong; the row exists for the server's Retry decision.
  "turn_error",
]);

const VISUALLY_HIDDEN = {
  position: "absolute",
  width: 1,
  height: 1,
  padding: 0,
  margin: -1,
  overflow: "hidden",
  clip: "rect(0, 0, 0, 0)",
  whiteSpace: "nowrap",
  border: 0,
} as const;

type EventMeta = { icon: LucideIcon; color: string };

const EVENT_META: Record<string, EventMeta> = {
  group_routed: { icon: ArrowRight, color: "var(--color-accent-text)" },
  clarification_requested: { icon: CircleHelp, color: "var(--color-info)" },
  rbac_check: { icon: Check, color: "var(--color-success)" },
  rbac_denied: { icon: X, color: "var(--color-error)" },
  skill_selected: { icon: Diamond, color: "var(--color-accent-text)" },
  // A persona called one of its attached tools (no skill).
  tool_selected: { icon: Wrench, color: "var(--color-accent-text)" },
  tool_called: { icon: Cog, color: "var(--color-text-secondary)" },
  // An identical call caught by the repeat-call guard.
  tool_call_deduplicated: { icon: Repeat, color: "var(--color-attention)" },
  tool_result: { icon: ArrowLeft, color: "var(--color-text-secondary)" },
  // One call of a service's tool (same icon as a tool call).
  service_call: { icon: Cog, color: "var(--color-text-secondary)" },
  llm_retrying: { icon: RefreshCw, color: "var(--color-accent-text)" },
  llm_fallback: { icon: ArrowLeftRight, color: "var(--color-attention)" },
  // A backup the fallback walk did not call.
  llm_fallback_skipped: { icon: CornerUpRight, color: "var(--color-text-secondary)" },
  // A final answer regenerated after it dropped mid-stream.
  llm_stream_regenerated: { icon: RefreshCw, color: "var(--color-attention)" },
  // The model(s) one step called.
  llm_step_models: { icon: Target, color: "var(--color-text-secondary)" },
  // An old tool result replaced by a stub (a name and sizes, never text).
  tool_result_compacted: { icon: Archive, color: "var(--color-text-secondary)" },
  // The history one model call was sent (counts, never text).
  history_fit: { icon: History, color: "var(--color-text-secondary)" },
  // Older messages folded into the rolling summary (sizes, never text) and a
  // summary update that failed (the turn went on without it).
  conversation_summarised: { icon: History, color: "var(--color-text-secondary)" },
  conversation_summary_failed: { icon: History, color: "var(--color-attention)" },
  // A question the assistant asked the employee (`ask_user`) and the answer.
  user_choice: { icon: CircleHelp, color: "var(--color-info)" },
  // A tool that asks before running - approved, declined or expired.
  tool_confirm: { icon: ShieldCheck, color: "var(--color-info)" },
  // The model's provider refused the request for good.
  llm_refused: { icon: X, color: "var(--color-error)" },
  output_validation_retry: { icon: RotateCw, color: "var(--color-attention)" },
  error: { icon: CircleAlert, color: "var(--color-error)" },
  direct_answer: { icon: CircleDot, color: "var(--color-success)" },
  policy_blocked: { icon: X, color: "var(--color-error)" },
  step_limit_reached: { icon: TriangleAlert, color: "var(--color-attention)" },
  // The soft tool-call limit's pause and how it ended.
  tool_limit_paused: { icon: Pause, color: "var(--color-attention)" },
  // consult_persona handoff: icon color — now --color-info, which has a light value (the old --color-trace-clarify did not) — a single event
  // TYPE covers several outcomes (success/denied/error/limit/in-progress),
  // so the LABEL text is colored per-outcome instead (see the
  // PERSONA_CONSULTED_DENIED_STATUSES check below), same pattern as
  // `error`/`rbac_denied`/`policy_blocked` already use.
  persona_consulted: { icon: ArrowLeftRight, color: "var(--color-info)" },
};

/** `PersonaConsultedPayload.status` values that read as a denial/failure for
 * the label's text color — everything except `"started"`/`"success"`. */
const PERSONA_CONSULTED_DENIED_STATUSES = new Set(["rbac_denied", "error", "limit"]);

function describeEvent(event: TraceEventFrame): string {
  const p = event.payload;
  switch (event.event_type) {
    case "group_routed": {
      // The event type keeps its earlier name, but the payload
      // names the answering persona (`RoutedPayload`), never a group. Epic
      // `reason` says how it was chosen — an earlier row has none.
      const rp = p as unknown as RoutedPayload;
      if (rp.reason === "single_persona") return `Answering as ${rp.persona_name}`;
      if (rp.reason === "skill_invoked") return `Skill invoked — answering as ${rp.persona_name}`;
      return `Routed to ${rp.persona_name}`;
    }

    case "clarification_requested":
      return `Clarification: "${(p as unknown as ClarificationRequestedPayload).question}"`;

    case "rbac_check": {
      const rp = p as unknown as RbacCheckPayload;
      if (rp.granted) {
        return `Access granted: ${rp.skill_name ?? rp.mcp_tool ?? rp.persona_name ?? "unknown"}`;
      }
      // Denied path — redact skill_name, show only persona context
      return `Access denied: ${rp.persona_name ?? "unknown persona"}`;
    }

    case "rbac_denied": {
      // Skill name is ALWAYS redacted here — prevents skill enumeration
      const dp = p as unknown as RbacDeniedPayload;
      if (dp.reason === "security_profile") {
        // The user's own security profile refused — still no
        // skill or tool name.
        return "Blocked by your security profile";
      }
      return `Not authorised to use ${dp.persona_name ?? "this persona"} for this action`;
    }

    case "skill_selected":
      return `Using skill: ${(p as unknown as SkillSelectedPayload).skill_name}`;

    case "tool_selected": {
      // Emitted only after the access check allowed the call, so the
      // tool name is one the employee may see.
      const tp = p as unknown as ToolSelectedPayload;
      return `Using tool: ${tp.mcp_tool} (${tp.mcp_server})`;
    }

    case "tool_called": {
      // The arguments, the write flag and the no-card note (chat-core's one copy).
      return describeToolCalled(p as unknown as ToolCalledPayload);
    }

    case "service_call":
      // The tool, the service's display name and the outcome in words.
      return describeServiceCall(p as unknown as ServiceCallPayload);

    case "tool_result":
      // A result cut before the model saw it says so (sizes only).
      return describeToolResult(p as { model_cut?: PersonaConsultedPayload["model_cut"] });

    case "tool_call_deduplicated": {
      // An identical call this turn — nothing was dispatched.
      const dp = p as unknown as ToolCallDeduplicatedPayload;
      if (dp.action === "refused") return `Repeated write not run again: ${dp.mcp_tool}`;
      if (dp.action === "ended_loop") {
        return `Repeated call — answering from the results so far: ${dp.mcp_tool}`;
      }
      return `Repeated call — reused the earlier result: ${dp.mcp_tool}`;
    }

    // The model lines name models by display name (shared with
    // mobile through chat-core's `modelLabels`).
    case "llm_retrying":
      return describeRetrying(p as unknown as LlmRetryingPayload | undefined);

    case "llm_fallback":
      return describeFallback(p as unknown as LlmFallbackPayload | undefined);

    case "llm_fallback_skipped":
      return describeSkipped(p as unknown as LlmFallbackSkippedPayload | undefined);

    case "llm_stream_regenerated":
      return describeRegenerated(p as unknown as LlmStreamRegeneratedPayload | undefined);

    case "llm_step_models":
      return describeStepModels(p as unknown as LlmStepModelsPayload | undefined);

    case "tool_result_compacted":
      // The tool and its size (chat-core's one copy); never the result.
      return describeToolResultCompacted(
        p as unknown as Parameters<typeof describeToolResultCompacted>[0]
      );

    case "history_fit":
      // Shared with mobile through chat-core's `modelLabels`.
      return describeHistoryFit(p as unknown as HistoryFitPayload | undefined);

    case "conversation_summarised":
      // Ranges and sizes (chat-core's one copy); never the text.
      return describeConversationSummarised(
        p as unknown as ConversationSummarisedPayload | undefined
      );

    case "conversation_summary_failed":
      return describeConversationSummaryFailed(
        p as unknown as ConversationSummaryFailedPayload | undefined
      );

    case "llm_refused":
      // A permanent provider refusal (chat-core's one copy).
      return describeRefused(p as unknown as LlmRefusedPayload | undefined);

    case "output_validation_retry": {
      const op = p as unknown as OutputValidationRetryPayload | undefined;
      const attempt = op?.attempt ?? 1;
      const purpose = op?.agent_purpose ?? "selection";
      return `Model self-corrected an invalid ${purpose} (attempt ${attempt})`;
    }

    case "error": {
      const ep = p as unknown as ErrorPayload;
      return `Error: ${ep.error}${ep.tool ? ` (${ep.tool})` : ""}`;
    }

    case "direct_answer": {
      const dp = p as unknown as DirectAnswerPayload | undefined;
      return `Answered directly — no tools used${dp?.reason ? ` (${dp.reason})` : ""}`;
    }

    case "policy_blocked":
      return "Blocked by usage policy";

    case "step_limit_reached": {
      const sp = p as unknown as StepLimitReachedPayload | undefined;
      return sp?.cap ? `Stopped after the ${sp.cap}-step limit` : "Stopped at the step limit";
    }

    case "user_choice":
      // Shared with mobile through chat-core's `userChoice`.
      return describeUserChoice(p as unknown as UserChoicePayload | undefined);

    case "tool_confirm":
      // Shared with mobile through chat-core's `toolConfirm`.
      return describeToolConfirm(p as unknown as ToolConfirmPayload | undefined);

    case "tool_limit_paused":
      // Shared with mobile through chat-core's `toolLimit`.
      return describeToolLimitPaused(p as unknown as ToolLimitPausedPayload | undefined);

    case "persona_consulted": {
      // consult_persona handoff. Trace
      // line: "consult_persona → Finance · rbac
      // ok · 2 tool calls · your grants apply". The payload never carries a
      // skill name (the redaction rule) — only the target persona's name
      // plus opaque ids — so a denied consult renders as just that name plus the
      // outcome, never anything more specific.
      const cp = p as unknown as PersonaConsultedPayload;
      if (cp.status === "started") {
        return `consult_persona → ${cp.target_persona_name} · in progress`;
      }
      if (cp.status === "rbac_denied") {
        return `consult_persona → ${cp.target_persona_name} · rbac denied`;
      }
      if (cp.status === "limit") {
        // The payload can't distinguish
        // "already consulted once this turn" (the handoff budget) from
        // "the nested run hit the shared tool-call budget" (the step
        // limit) — both arrive as status="limit" with no `reason` field.
        // Neutral wording covers both without implying the wrong one.
        return `consult_persona → ${cp.target_persona_name} · budget reached`;
      }
      if (cp.status === "error") {
        return `consult_persona → ${cp.target_persona_name} · error`;
      }
      const calls = cp.tool_calls ?? 0;
      const cutNote = describeModelCut(cp.model_cut);
      return (
        `consult_persona → ${cp.target_persona_name} · rbac ok · ` +
        `${calls} tool call${calls === 1 ? "" : "s"} · your grants apply` +
        (cutNote ? ` · answer ${cutNote}` : "")
      );
    }

    default:
      return event.event_type;
  }
}

export default function TracePanel({ events, done }: Props) {
  const [expanded, setExpanded] = useState(true);
  // The rows (by sequence) whose full arguments are open.
  const [openArgs, setOpenArgs] = useState<ReadonlySet<number>>(new Set());

  // Auto-collapse when the turn completes
  useEffect(() => {
    if (done) setExpanded(false);
  }, [done]);

  // `visible` is every event worth keeping (what "Copy full trace" copies,
  // granted checks included); `rows` is what is drawn — a granted rbac_check
  // folded into the row it authorises.
  const visible = events.filter((e) => !HIDDEN_EVENTS.has(e.event_type));
  const rows = mergeGrantedChecks(visible);
  if (visible.length === 0 && done) return null;

  return (
    <div
      style={{
        marginTop: 8,
        border: "1px solid var(--color-border-dark)",
        background: "color-mix(in srgb, var(--color-text-primary) 2%, transparent)",
        overflow: "hidden",
        fontSize: 11,
        fontFamily: "var(--font-mono)",
      }}
    >
      {/* Header — flex row: toggle button (flex-1) + copy button sibling (avoids button-in-button) */}
      <div
        style={{
          display: "flex",
          alignItems: "center",
          padding: "4px 4px 4px 12px",
          minHeight: 28,
        }}
      >
        <button
          type="button"
          onClick={() => setExpanded((v) => !v)}
          style={{
            flex: 1,
            display: "flex",
            alignItems: "center",
            justifyContent: "space-between",
            background: "transparent",
            border: "none",
            color: "var(--color-text-secondary)",
            cursor: "pointer",
            fontSize: 10,
            fontFamily: "var(--font-mono)",
            letterSpacing: "0.08em",
            textTransform: "uppercase",
            padding: 0,
          }}
        >
          <span>
            Trace · {rows.length} event{rows.length !== 1 ? "s" : ""}
          </span>
          <span style={{ marginLeft: 8, display: "inline-flex", alignItems: "center", gap: 4 }}>
            {expanded ? (
              <ChevronUp size={12} strokeWidth={1.8} aria-hidden="true" />
            ) : (
              <ChevronDown size={12} strokeWidth={1.8} aria-hidden="true" />
            )}
            {expanded ? "collapse" : "view full trace"}
          </span>
        </button>
        <CopyButton getText={() => JSON.stringify(visible, null, 2)} title="Copy full trace" />
      </div>

      {/* Events */}
      {expanded && (
        <div style={{ padding: "4px 0", borderTop: "1px solid var(--color-border-dark)" }}>
          {rows.map(({ event, accessGranted, grant }) => {
            const meta = EVENT_META[event.event_type] ?? {
              icon: Dot,
              color: "var(--color-text-secondary)",
            };
            const label = describeEvent(event);
            const timeText = formatTraceTimestamp(event.ts);
            // A service's `context.log` lines, streamed only to a
            // DEBUG turn (never stored, so a reloaded conversation has none).
            const serviceLogs =
              event.event_type === "service_call"
                ? serviceCallDebugLogs(event.payload as unknown as ServiceCallPayload)
                : [];
            // A tool call's full arguments, behind a disclosure.
            const hasArgs = hasToolCallArgs(event.event_type, event.payload);
            const argsOpen = hasArgs && openArgs.has(event.sequence);
            // Built only while open: a closed row never serialises its arguments.
            const argsBlock = argsOpen
              ? traceEventArgumentsBlock(event.event_type, event.payload)
              : null;
            return (
              <Fragment key={event.sequence}>
                <div
                  style={{
                    display: "flex",
                    alignItems: "baseline",
                    gap: 8,
                    padding: "2px 4px 2px 12px",
                    lineHeight: 1.6,
                  }}
                >
                  <span
                    // The row's own date and time, hover and (hidden text) screen reader.
                    title={timeText || undefined}
                    style={{
                      width: 12,
                      textAlign: "center",
                      color: meta.color,
                      flexShrink: 0,
                      display: "inline-flex",
                      justifyContent: "center",
                      alignSelf: "center",
                    }}
                  >
                    <meta.icon size={12} strokeWidth={1.8} aria-hidden="true" />
                    {timeText && <span style={VISUALLY_HIDDEN}>{`${timeText}, `}</span>}
                  </span>
                  {accessGranted && (
                    <span
                      style={{
                        color: "var(--color-success)",
                        flexShrink: 0,
                        display: "inline-flex",
                        alignSelf: "center",
                        marginLeft: -4,
                      }}
                    >
                      <Check size={12} strokeWidth={1.8} aria-hidden="true" />
                      <span style={VISUALLY_HIDDEN}>{`${ACCESS_GRANTED_LABEL}, `}</span>
                    </span>
                  )}
                  <span
                    style={{
                      flex: 1,
                      color:
                        event.event_type === "error" ||
                        event.event_type === "rbac_denied" ||
                        event.event_type === "policy_blocked" ||
                        (event.event_type === "persona_consulted" &&
                          PERSONA_CONSULTED_DENIED_STATUSES.has(
                            (event.payload as unknown as PersonaConsultedPayload).status
                          ))
                          ? "var(--color-error)"
                          : "var(--color-text-secondary)",
                      wordBreak: "break-all",
                    }}
                  >
                    {label}
                  </span>
                  {hasArgs && (
                    <button
                      type="button"
                      aria-expanded={argsOpen}
                      aria-label={argsOpen ? "Hide arguments" : "Show arguments"}
                      title={argsOpen ? "Hide arguments" : "Show arguments"}
                      onClick={() =>
                        setOpenArgs((prev) => {
                          const next = new Set(prev);
                          if (!next.delete(event.sequence)) next.add(event.sequence);
                          return next;
                        })
                      }
                      style={{
                        background: "transparent",
                        border: "none",
                        color: "var(--color-text-secondary)",
                        cursor: "pointer",
                        padding: 0,
                        display: "inline-flex",
                        alignSelf: "center",
                      }}
                    >
                      {argsOpen ? (
                        <ChevronDown size={12} strokeWidth={1.8} aria-hidden="true" />
                      ) : (
                        <ChevronRight size={12} strokeWidth={1.8} aria-hidden="true" />
                      )}
                    </button>
                  )}
                  <CopyButton
                    getText={() => JSON.stringify(grant ? [event, grant] : event, null, 2)}
                    title="Copy event"
                  />
                </div>
                {argsOpen && (
                  <pre
                    data-testid="tool-call-arguments"
                    style={{
                      margin: "0 12px 4px 32px",
                      padding: "4px 8px",
                      whiteSpace: "pre-wrap",
                      wordBreak: "break-all",
                      color: "var(--color-text-secondary)",
                      border: "1px solid var(--color-border-dark)",
                      fontFamily: "var(--font-mono)",
                      fontSize: 11,
                    }}
                  >
                    {argsBlock}
                  </pre>
                )}
                {serviceLogs.length > 0 && (
                  <pre
                    data-testid="service-call-logs"
                    role="log"
                    aria-label="Service log lines (debug)"
                    style={{
                      margin: "0 12px 4px 32px",
                      padding: "4px 8px",
                      whiteSpace: "pre-wrap",
                      wordBreak: "break-all",
                      color: "var(--color-text-secondary)",
                      border: "1px solid var(--color-border-dark)",
                      fontFamily: "var(--font-mono)",
                      fontSize: 11,
                    }}
                  >
                    {serviceLogs.join("\n")}
                  </pre>
                )}
              </Fragment>
            );
          })}
          {!done && (
            <div
              style={{
                display: "flex",
                alignItems: "center",
                gap: 8,
                padding: "2px 12px",
                color: "var(--color-text-secondary)",
              }}
            >
              <span style={{ width: 12, textAlign: "center", animation: "pulse 1s infinite" }}>
                ·
              </span>
              <span>working…</span>
            </div>
          )}
        </div>
      )}
    </div>
  );
}
