import type { DashboardItem, DashboardItemKind } from "@collhive/chat-core";
import type { EmployeePersona } from "@collhive/types";
import { type ChatPillVariant, chatButtonStyle, chatPillStyle } from "../chatControlStyles";
import { formatRunDateTime, formatStatusLabel, formatTokenUsage } from "../runFormatting";
import ConversationActivityDot from "./ConversationActivityDot";
import PersonaAvatar from "./PersonaAvatar";
import ToolConfirmPrompt from "./ToolConfirmPrompt";

/** The status word of an item and how it is drawn. */
const KIND_LABEL: Record<DashboardItemKind, { label: string; variant: ChatPillVariant } | null> = {
  confirm: { label: "Approve this action?", variant: "warn" },
  tool_limit: { label: "Tool limit reached", variant: "warn" },
  question: { label: "Asks you a question", variant: "warn" },
  paused: { label: "Needs your input", variant: "warn" },
  failed: { label: "Failed", variant: "error" },
  automation_approval: { label: "Needs tool approval", variant: "warn" },
  automation_error: { label: "Error", variant: "error" },
  automation_reconsent: { label: "Waiting for reconsent", variant: "warn" },
  chat_running: { label: "Working", variant: "accent" },
  run_running: { label: "Running", variant: "accent" },
  chat_ready: { label: "Results ready", variant: "success" },
  scheduled: null,
  conversation: null,
  run: null,
};

interface Props {
  item: DashboardItem;
  personas: EmployeePersona[];
  /** Opens the item's conversation or automation page. */
  onOpen: (item: DashboardItem) => void;
  /** Stop on a running chat turn. */
  onStop: (conversationId: string) => void;
  /** Approve / Decline of a paused tool card (the conversation card's own path). */
  onAnswerConfirm: (
    conversationId: string,
    requestId: string,
    approved: boolean,
    dontAskAgain: boolean
  ) => void;
  /** The chat connection is open, so an answer or a Stop can be sent. */
  canAct: boolean;
}

/** One line of the dashboard: dot or status, title, persona, time, and its quick action. */
export default function DashboardRow({
  item,
  personas,
  onOpen,
  onStop,
  onAnswerConfirm,
  canAct,
}: Props) {
  const itemPersonas = item.personaIds
    .map((id) => personas.find((p) => p.id === id))
    .filter((p): p is EmployeePersona => p !== undefined);
  const status = KIND_LABEL[item.kind];
  const tokens = formatTokenUsage(item.tokenUsage);
  const when = item.at ? formatRunDateTime(item.at, " · ") : "";
  const runLabel = item.runStatus ? formatStatusLabel(item.runStatus) : null;
  const canStop = item.kind === "chat_running" && item.conversationId !== undefined && canAct;

  return (
    <li
      data-testid="dashboard-item"
      data-kind={item.kind}
      style={{
        listStyle: "none",
        borderBottom: "1px solid var(--color-border-dark)",
        padding: "8px 0",
        minWidth: 0,
      }}
    >
      <div style={{ display: "flex", alignItems: "center", gap: 8, flexWrap: "wrap", minWidth: 0 }}>
        <button
          type="button"
          onClick={() => onOpen(item)}
          style={{
            flex: "1 1 200px",
            minWidth: 0,
            background: "none",
            border: "none",
            padding: 0,
            textAlign: "left",
            cursor: "pointer",
            fontFamily: "inherit",
            color: "var(--color-text-primary)",
          }}
        >
          <div
            style={{
              fontSize: 13,
              whiteSpace: "nowrap",
              overflow: "hidden",
              textOverflow: "ellipsis",
            }}
          >
            {item.activity != null && (
              <span style={{ marginRight: 6, verticalAlign: "1px" }}>
                <ConversationActivityDot activity={item.activity} />
              </span>
            )}
            {item.title}
          </div>
          <div
            style={{
              display: "flex",
              alignItems: "center",
              gap: 6,
              marginTop: 3,
              fontSize: 11,
              color: "var(--color-text-secondary)",
              minWidth: 0,
            }}
          >
            {itemPersonas.length > 0 && (
              <span style={{ display: "flex", alignItems: "center", flexShrink: 0 }}>
                {itemPersonas.map((p, i) => (
                  <span key={p.id} style={{ marginLeft: i === 0 ? 0 : -4 }}>
                    <PersonaAvatar name={p.name} iconUrl={p.icon_url} size={14} />
                  </span>
                ))}
              </span>
            )}
            <span style={{ overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>
              {[itemPersonas.map((p) => p.name).join(", "), when, runLabel, tokens]
                .filter((s) => s)
                .join(" · ")}
            </span>
          </div>
        </button>
        {status && <span style={chatPillStyle(status.variant)}>{status.label}</span>}
        {canStop && (
          <button
            type="button"
            data-testid="dashboard-stop"
            aria-label={`Stop ${item.title}`}
            onClick={() => item.conversationId && onStop(item.conversationId)}
            style={chatButtonStyle("ghost", { small: true })}
          >
            Stop
          </button>
        )}
      </div>
      {/* Answerable only while the socket is open; a closed one unmounts the card, so
          it comes back enabled when the connection does. */}
      {item.kind === "confirm" && item.confirm && item.conversationId && canAct && (
        <ToolConfirmPrompt
          announce={false}
          prompt={item.confirm}
          onRespond={(approved, dontAskAgain) =>
            onAnswerConfirm(
              item.conversationId as string,
              (item.confirm as NonNullable<typeof item.confirm>).requestId,
              approved,
              dontAskAgain === true
            )
          }
        />
      )}
    </li>
  );
}
