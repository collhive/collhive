import type { ConsentStatus, FileActions, Turn } from "@collhive/chat-core";
import {
  describeProgress,
  finalAnswerCallSequence,
  hasMoreSpecificLine,
  NEEDS_DESKTOP_TEXT,
  regenerationNote,
  turnActivity,
  useLastSeenAge,
  waitingLabel,
} from "@collhive/chat-core";
import type { AnswerCheckOut } from "@collhive/types";
import AnswerCheck from "./AnswerCheck";
import AutomationRunRedoControls from "./AutomationRunRedoControls";
import ConsentPopupStatus from "./ConsentPopupStatus";
import ConsultDivider from "./ConsultDivider";
import ContinueControl from "./ContinueControl";
import ConversationActivityDot from "./ConversationActivityDot";
import CopyButton from "./CopyButton";
import CredentialForm from "./CredentialForm";
import CutOffNote from "./CutOffNote";
import EnvironmentStartLines from "./EnvironmentStartLines";
import InlineConsentMessage from "./InlineConsentMessage";
import LastSeenAliveLine from "./LastSeenAliveLine";
import MarkdownBody from "./MarkdownBody";
import MessageMenu from "./MessageMenu";
import PersonaIndicator from "./PersonaIndicator";
import RecoveryLine from "./RecoveryLine";
import RequestContextBlock from "./RequestContextBlock";
import RetryControl from "./RetryControl";
import SaveAsChip from "./SaveAsChip";
import SecretQuestionPrompt from "./SecretQuestionPrompt";
import SecretRevealBox from "./SecretRevealBox";
import SummaryNote from "./SummaryNote";
import ToolConfirmPrompt from "./ToolConfirmPrompt";
import ToolLimitPrompt from "./ToolLimitPrompt";
import ToolLiveView, { type OpenLiveView } from "./ToolLiveView";
import ToolResultsCompactedNote from "./ToolResultsCompactedNote";
import TracePanel from "./TracePanel";
import TurnFileList from "./TurnFileList";
import UnreadableNote from "./UnreadableNote";
import UsageLine from "./UsageLine";
import UserAttachmentItem from "./UserAttachmentItem";
import UserChoicePrompt from "./UserChoicePrompt";
import UserChoiceSummary from "./UserChoiceSummary";
import WorkspaceDaemonsRestartedNote from "./WorkspaceDaemonsRestartedNote";

interface Props {
  turn: Turn;
  detailedView: boolean;
  debugView?: boolean;
  appDisplayName: string;
  popupCount: number;
  onInlineConnect: (consent: ConsentStatus) => void;
  /** Submits a per-user static credential; see CredentialForm.
   * Optional so existing callers/tests need no changes; ChatScreen always
   * supplies a real implementation. */
  onSubmitCredential?: (
    turnId: string,
    mcpServerId: string,
    credential: string
  ) => Promise<string | undefined>;
  onDismissCredential?: (turnId: string) => void;
  /**
   * ↻ Retry. Passed only for the latest turn when it may be
   * retried (`canOfferRetry`); absent, no control renders.
   */
  onRetry?: () => void;
  /**
   * Continue on an answer cut off by the model's output limit.
   * Passed only for the latest turn (`canContinue`); absent, the note shows
   * without the button.
   */
  onContinue?: () => void;
  /**
   * Continue on a FAILED turn whose tool calls the server kept:
   * carry on from them instead of running them again. Passed only for the
   * latest turn (`canResumeTurn`); absent, ↻ Retry shows alone.
   */
  onResume?: () => void;
  /** True while any turn is pending: the control shows, disabled. */
  retryDisabled?: boolean;
  /**
   * Continue / ↻ Retry of the FAILED automation run this
   * delivery-thread message belongs to (`turn.runRetry`, the server's
   * decision). Absent, the message shows neither.
   */
  onRunRetry?: () => void;
  onRunContinue?: () => void;
  /** A Retry / Continue of this automation is going (or a turn is pending). */
  runRedoDisabled?: boolean;
  /** Why the last Retry / Continue of this run was refused. */
  runRedoError?: string | null;
  /**
   * Answers the soft tool-call limit's "Continue?" prompt
   * (`useChatEngine`'s `answerToolLimitPrompt`). Absent, no prompt renders.
   */
  onToolLimitAnswer?: (turnId: string, shouldContinue: boolean) => void;
  /**
   * Answers (or skips) the `ask_user` question card
   * (`useChatEngine`'s `answerUserChoice`). Absent, the card does not render.
   */
  onUserChoiceAnswer?: (
    turnId: string,
    reply: {
      answer?: string[];
      otherText?: string | null;
      declined?: boolean;
      secretValue?: string;
    }
  ) => void;
  /**
   * The reveal box's value fetch and dismiss (`useChatEngine`'s `revealSecret`
   * and `dismissSecret`, by turn id). Absent, the box does not render.
   */
  onRevealSecret?: (turnId: string, secretId: string) => Promise<string>;
  onDismissSecret?: (turnId: string, secretId: string) => Promise<void>;
  /**
   * The save-as chip's click and x (`useChatEngine`'s `acceptSaveAs` and
   * `dismissSaveAs`, by turn id). Passed for the conversation's LATEST turn only; absent,
   * the chip does not render (it shows on the latest answer only).
   */
  onSaveAs?: (turnId: string) => void;
  onDismissSaveAs?: (turnId: string) => Promise<void>;
  /**
   * Approve (`true`) or Decline (`false`) the tool card
   * (`useChatEngine`'s `respondToolConfirm`). Absent, the card does not render.
   */
  onToolConfirm?: (turnId: string, approved: boolean, dontAskAgain?: boolean) => void;
  /**
   * Download and preview for this conversation's files.
   * Absent, file chips render but their Download is disabled.
   */
  fileActions?: FileActions;
  /** Opens a running call's live view (its `tool_live` handle); without it none is shown. */
  openLiveView?: OpenLiveView;
  /** A live view's stream ended: its call id, so the turn's state drops the entry. */
  onLiveViewEnded?: (callId: string) => void;
  /**
   * This is the conversation's LATEST turn: it carries the turn's
   * activity dot (Working while it runs, then its outcome). Older turns show
   * none. Absent means false.
   */
  showActivity?: boolean;
  /**
   * Reads the conversation's rolling summary text. With
   * `turn.summaryNote` it draws "Earlier messages were summarised…" (and its
   * Show summary toggle) between the prompt and the answer. Absent, no line.
   */
  onLoadSummary?: () => Promise<string>;
  /** Moves when the summary is rewritten (`summaryVersion`); an open summary is re-read. */
  summaryVersion?: number;
  /**
   * Branch under this answer (`ChatScreen`'s fork of the conversation at a stored
   * answer): resolves to a message when it failed, nothing when the new
   * conversation opened. Absent, the answer's menu has no Branch.
   */
  onBranch?: (messageId: string) => Promise<string | undefined>;
  /** The Answer check under an answer: run it, and read an answer's state. Absent, none is drawn. */
  onCheckAnswer?: (messageId: string) => Promise<AnswerCheckOut>;
  onReadAnswerCheck?: (messageId: string) => Promise<AnswerCheckOut | null>;
}

export default function MessageBubble({
  turn,
  detailedView,
  debugView,
  appDisplayName,
  popupCount,
  onInlineConnect,
  onSubmitCredential,
  onDismissCredential,
  onRetry,
  onContinue,
  onResume,
  retryDisabled = false,
  onRunRetry,
  onRunContinue,
  runRedoDisabled = false,
  runRedoError = null,
  onToolLimitAnswer,
  onUserChoiceAnswer,
  onRevealSecret,
  onDismissSecret,
  onSaveAs,
  onDismissSaveAs,
  onToolConfirm,
  fileActions,
  openLiveView,
  onLiveViewEnded,
  showActivity = false,
  onLoadSummary,
  summaryVersion = 0,
  onBranch,
  onCheckAnswer,
  onReadAnswerCheck,
}: Props) {
  const payloadEvents = turn.traceEvents.filter(
    (e) => e.event_type === "llm_request_payload" || e.event_type === "llm_response_payload"
  );
  // Only a turn that ended with an answer has a call that wrote it (not an error, a stop or a pause).
  const finalAnswerSequence =
    turn.status === "done" && !turn.stopped ? finalAnswerCallSequence(turn.traceEvents) : null;
  // consult_persona handoff: split `responseText` at the
  // consult's recorded snapshot point so `ConsultDivider` can render between
  // the pre-consult and post-consult assistant text — `consultSplitAt` is
  // clamped because `splitAt` was recorded against an earlier (shorter)
  // `responseText` and the string has only grown since (chunks never
  // truncate). See `ConsultMarker.splitAt`'s own docstring for why this is
  // almost always 0 in practice.
  const consultSplitAt = turn.consult
    ? Math.min(turn.consult.splitAt, turn.responseText.length)
    : 0;
  const consultPreText = turn.consult ? turn.responseText.slice(0, consultSplitAt) : "";
  const consultPostText = turn.consult
    ? turn.responseText.slice(consultSplitAt)
    : turn.responseText;
  const consultInterrupted =
    turn.consult !== undefined && turn.consult.status === "started" && turn.status !== "pending";
  // The divider is a THREAD-level element —
  // a sibling between two assistant bubbles when the outer persona streamed
  // text before handing off (`splitAt > 0`), or preceding a single bubble
  // otherwise (the common case today) — never nested inside a bubble's own
  // border. The post-consult bubble
  // never gets a second persona pill (I6) — `PersonaIndicator` renders once,
  // above both.
  const dualBubbles = turn.consult !== undefined && consultSplitAt > 0;
  // A delivery thread's own delivered message has no preceding user prompt
  // in THIS conversation (see
  // `hydrateTurns`'s own docstring comment) — `userText` is `""` and there
  // are no attachments either, so there is nothing for a user bubble to
  // show. Omitting the bubble entirely (rather than rendering an empty
  // gold pill) is deliberate: a delivery thread's first message
  // is the assistant bubble alone.
  // A ↻ Retry's attempt sits under the same prompt: the
  // failed turn above already shows the user bubble.
  // A later persona's step of a chained turn is under the same prompt too.
  const hasUserContent =
    !turn.isRetry &&
    turn.chainStep === undefined &&
    (turn.userText.length > 0 ||
      turn.userUnreadable === true ||
      (turn.userAttachments && turn.userAttachments.length > 0) ||
      (turn.userFiles && turn.userFiles.length > 0));
  // The ⋯ menus. Copy puts the raw Markdown (a consult's whole visible answer,
  // before and after the handoff) or the user's own text on the clipboard, and
  // is left out where nothing readable is shown. Branch only under a stored,
  // finished answer: not a failed, stopped, running, paused or clarifying one,
  // and not an automation's delivery (those branch by run).
  const userCopy = !turn.userUnreadable && turn.userText.length > 0 ? turn.userText : null;
  const settled = turn.status === "done" && !turn.stillRunning && !turn.lastSeenAlive;
  const answerCopy =
    settled && !turn.responseUnreadable && turn.responseText ? turn.responseText : null;
  const branchMessageId =
    settled && onBranch && turn.messageId && !turn.isClarification && !turn.automationRunId
      ? turn.messageId
      : null;
  const showAnswerMenu = answerCopy !== null || branchMessageId !== null;
  // The Answer check: only under a stored, finished answer, like Branch.
  const checkMessageId =
    settled &&
    onCheckAnswer &&
    onReadAnswerCheck &&
    turn.messageId &&
    !turn.isClarification &&
    !turn.automationRunId &&
    turn.answerCheck !== null
      ? turn.messageId
      : null;
  // The answer dropped mid-stream and is (or was) regenerated.
  const regeneration = regenerationNote(turn);
  // The dot flips with the "This answer stopped" line, on its clock.
  const lastSeenAgeMs = useLastSeenAge(turn.lastSeenAlive);
  return (
    <div style={{ display: "flex", flexDirection: "column", gap: 12 }}>
      {/* User bubble — right aligned */}
      {hasUserContent && (
        <div style={{ display: "flex", justifyContent: "flex-end" }}>
          <div
            data-message-group
            style={{
              maxWidth: "80%",
              display: "flex",
              flexDirection: "column",
              alignItems: "flex-end",
              gap: 6,
            }}
          >
            <div
              className="chat-ububble"
              style={{
                maxWidth: "100%",
                padding: "8px 16px",
                fontSize: 13,
                color: "var(--color-text-primary)",
                lineHeight: 1.5,
                wordBreak: "break-word",
                whiteSpace: "pre-wrap",
              }}
            >
              {turn.userUnreadable ? <UnreadableNote /> : turn.userText}
              {/* User-attached files (images rendered inline; documents as chips) */}
              {turn.userAttachments && turn.userAttachments.length > 0 && (
                <div
                  style={{
                    display: "flex",
                    flexDirection: "column",
                    gap: 8,
                    marginTop: turn.userText ? 8 : 0,
                  }}
                >
                  {turn.userAttachments.map((att) => (
                    <UserAttachmentItem
                      key={att.id ?? `${att.filename ?? ""}-${att.media_type}`}
                      attachment={att}
                    />
                  ))}
                </div>
              )}
              {/* Uploads only the environment reads: downloadable chips. */}
              <TurnFileList
                files={turn.userFiles}
                actions={fileActions}
                label="Files you sent for the environment"
              />
            </div>
            {userCopy !== null && (
              <MessageMenu copy={userCopy} align="end" testId="user-message-menu" />
            )}
          </div>
        </div>
      )}

      {/* Older messages were first summarised at this prompt. */}
      {turn.summaryNote && onLoadSummary && (
        <SummaryNote load={onLoadSummary} version={summaryVersion} />
      )}

      {/* Agent response — left aligned */}
      <div
        data-message-group
        style={{ display: "flex", flexDirection: "column", alignItems: "flex-start", gap: 12 }}
      >
        {showActivity ? (
          // The turn's own dot, beside the persona pill (or where
          // the pill would be) — both views; it is not part of the progress line.
          <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
            <PersonaIndicator persona={turn.persona} />
            <ConversationActivityDot activity={turnActivity(turn, lastSeenAgeMs)} />
          </div>
        ) : (
          <PersonaIndicator persona={turn.persona} />
        )}

        {/* Pre-consult bubble — only when text streamed before the handoff
            started (`splitAt > 0`). Plain text, no trace/loading/consent
            chrome — that all belongs to the final (post-consult) bubble. */}
        {dualBubbles && (
          <div
            data-testid="assistant-bubble-pre"
            className="chat-abubble chat-tail"
            style={{
              maxWidth: "90%",
              padding: "8px 16px",
              fontSize: 13,
              color: "var(--color-text-primary)",
              lineHeight: 1.6,
              wordBreak: "break-word",
              width: "100%",
            }}
          >
            {/* The assistant's text is Markdown; this part is
                complete once the handoff starts, so it never streams. */}
            <MarkdownBody text={consultPreText} />
          </div>
        )}

        {/* The handoff divider — a sibling of the bubble(s), never nested
            inside one. */}
        {turn.consult && (
          <ConsultDivider
            personaName={turn.consult.personaName}
            status={turn.consult.status}
            interrupted={consultInterrupted}
          />
        )}

        <div
          data-testid="assistant-bubble"
          className={dualBubbles ? "chat-abubble" : "chat-abubble chat-tail"}
          style={{
            maxWidth: "90%",
            padding: "8px 16px",
            fontSize: 13,
            color: "var(--color-text-primary)",
            lineHeight: 1.6,
            wordBreak: "break-word",
            width: "100%",
          }}
        >
          {/* Standard view loading state — hidden once the first chunk arrives */}
          {!detailedView &&
            turn.status === "pending" &&
            !turn.waiting &&
            !turn.pausedFor &&
            !turn.responseText &&
            !regeneration &&
            !hasMoreSpecificLine(turn) && (
              <span style={{ color: "var(--color-text-secondary)", fontStyle: "italic" }}>
                {describeProgress(turn.progress, appDisplayName)}
              </span>
            )}

          {/* A turn the server holds in its queue — whatever the
              Detailed view setting; the bubble says why it waits. */}
          {turn.status === "pending" && turn.waiting && (
            <span
              data-testid="waiting-to-start"
              aria-live="polite"
              style={{ color: "var(--color-text-secondary)", fontStyle: "italic" }}
            >
              {waitingLabel(turn.waiting)}
            </span>
          )}

          {/* The model's automatic recovery — whatever
              the Detailed view setting; a quiet note once the turn has ended.
              The backup's name and the retry's numbers only while the turn's
              details are shown (Detailed view, or the debug view) — the same
              condition under which the server sends the name live.
              */}
          <RecoveryLine turn={turn} detailsShown={detailedView || debugView === true} />

          {/* A sandbox start the turn waits on — whatever
              the Detailed view setting. */}
          <EnvironmentStartLines turn={turn} />

          {/* The live view of a running tool call: nothing until its first picture or
              line arrives, gone when the call ends. */}
          {turn.status === "pending" &&
            openLiveView &&
            (turn.liveViews ?? []).map((live) => (
              <ToolLiveView
                key={live.callId}
                live={live}
                open={openLiveView}
                onEnded={onLiveViewEnded}
              />
            ))}

          {/* A dropped answer being written again — in place of
              the discarded partial text until the regenerated text streams,
              then a quiet note above the answer. Same family as the
              recovery line above. */}
          {regeneration && (
            <div
              data-testid="regeneration-line"
              aria-live="polite"
              style={{
                fontSize: regeneration.live ? 12 : 11,
                color: "var(--color-text-secondary)",
                fontStyle: "italic",
                marginTop: regeneration.live ? 4 : 0,
                marginBottom: regeneration.live ? 0 : 6,
              }}
            >
              {regeneration.text}
            </div>
          )}

          {/* A turn paused for a local tool while no desktop app is connected: it holds no task and goes on by itself when
              the CollHive desktop app connects; Stop is in the composer. */}
          {turn.status === "pending" && turn.pausedFor === "desktop" && (
            <span
              data-testid="needs-desktop"
              role="status"
              style={{ color: "var(--color-text-secondary)", fontStyle: "italic" }}
            >
              {NEEDS_DESKTOP_TEXT}
            </span>
          )}

          {/* Debug payload events — independent of detailedView */}
          {debugView && payloadEvents.length > 0 && (
            <div style={{ marginBottom: 8 }}>
              {payloadEvents.map((e) => {
                if (e.event_type === "llm_request_payload") {
                  return (
                    <RequestContextBlock
                      key={e.sequence}
                      payload={e.payload}
                      isFinalAnswer={e.sequence === finalAnswerSequence}
                    />
                  );
                }
                const p = e.payload as Record<string, unknown>;
                const label = [p.agent_purpose, p.actor].filter(Boolean).join(" · ");
                return (
                  <details
                    key={e.sequence}
                    style={{
                      marginBottom: 4,
                      border: "1px solid var(--color-border-accent)",
                      // The info colour as a rule, not as the summary's text:
                      // --color-info on this wash over the bubble is 4.35:1 in light.
                      borderLeft: "2px solid var(--color-info)",
                      background: "color-mix(in srgb, var(--color-info) 4%, transparent)",
                      fontSize: 10,
                      fontFamily: "var(--font-mono)",
                    }}
                  >
                    <summary
                      style={{
                        padding: "3px 8px",
                        cursor: "pointer",
                        color: "var(--color-text-primary)",
                        letterSpacing: "0.06em",
                        userSelect: "none",
                        display: "flex",
                        alignItems: "center",
                        justifyContent: "space-between",
                      }}
                    >
                      <span>LLM response received · {label || "unknown"}</span>
                      <CopyButton getText={() => JSON.stringify(p, null, 2)} title="Copy payload" />
                    </summary>
                    <pre
                      style={{
                        margin: 0,
                        padding: "6px 8px",
                        overflowX: "auto",
                        maxHeight: 400,
                        overflowY: "auto",
                        color: "var(--color-text-secondary)",
                        fontSize: 10,
                        whiteSpace: "pre-wrap",
                        wordBreak: "break-all",
                      }}
                    >
                      {JSON.stringify(p, null, 2)}
                    </pre>
                  </details>
                );
              })}
            </div>
          )}

          {/* Detailed view — live trace */}
          {detailedView && (
            <TracePanel events={turn.traceEvents} done={turn.status !== "pending"} />
          )}

          {/* Tool-returned images (display-only) */}
          {turn.toolImages && turn.toolImages.length > 0 && (
            <div style={{ display: "flex", flexDirection: "column", gap: 8, marginBottom: 8 }}>
              {turn.toolImages.map((img) => (
                <img
                  key={img.data.slice(0, 16)}
                  src={`data:${img.media_type};base64,${img.data}`}
                  alt="Tool result"
                  style={{
                    maxWidth: 360,
                    maxHeight: 360,
                    border: "1px solid var(--color-border-dark)",
                    objectFit: "contain",
                  }}
                />
              ))}
            </div>
          )}

          {/* The stored answer could not be decrypted */}
          {turn.responseUnreadable && <UnreadableNote />}

          {/* Response text — shown progressively as chunks stream in */}
          {(turn.responseText || turn.consult) && (
            <div
              data-answer-text={turn.messageId ?? undefined}
              style={{
                marginTop: detailedView && turn.traceEvents.length > 0 ? 10 : 0,
                // A clarifying question (the Supervisor's own words) stays plain text.
                whiteSpace: turn.isClarification ? "pre-wrap" : undefined,
              }}
            >
              {turn.isClarification && turn.status !== "error" && (
                <svg
                  aria-label="Clarifying question"
                  width="14"
                  height="14"
                  viewBox="0 0 14 14"
                  fill="none"
                  xmlns="http://www.w3.org/2000/svg"
                  style={{
                    display: "inline-block",
                    verticalAlign: "middle",
                    marginRight: 5,
                    marginBottom: 2,
                    color: "var(--color-info)",
                    flexShrink: 0,
                  }}
                >
                  <circle cx="7" cy="7" r="6.25" stroke="currentColor" strokeWidth="1.5" />
                  <text
                    x="7"
                    y="11"
                    textAnchor="middle"
                    fontSize="8"
                    fontWeight="600"
                    fill="currentColor"
                    fontFamily="system-ui, sans-serif"
                  >
                    ?
                  </text>
                </svg>
              )}
              {/* The answer is drawn as Markdown (the stored and copied
                  text stays the raw Markdown); a clarifying question stays plain. */}
              {turn.isClarification ? (
                consultPostText
              ) : (
                <MarkdownBody text={consultPostText} streaming={turn.status === "pending"} />
              )}
            </div>
          )}

          {/* Files the execution environment delivered with the reply */}
          <TurnFileList files={turn.files} actions={fileActions} label="Files from the assistant" />

          {/* Everything question-shaped sits under the answer and its files
              (decision 2026-12-06). Questions the assistant asked this turn (`ask_user`),
              collapsed once answered or skipped. Plain text. */}
          {turn.userChoices?.map((card, i) => (
            // biome-ignore lint/suspicious/noArrayIndexKey: an append-only list of finished questions
            <UserChoiceSummary key={`${i}-${card.question}`} card={card} />
          ))}

          {/* The open question: radios/checkboxes, Other, Submit / Skip */}
          {turn.status === "pending" &&
            turn.userChoicePrompt &&
            onUserChoiceAnswer &&
            (turn.userChoicePrompt.secret ? (
              <SecretQuestionPrompt
                prompt={turn.userChoicePrompt}
                onAnswer={(reply) => onUserChoiceAnswer(turn.id, reply)}
              />
            ) : (
              <UserChoicePrompt
                prompt={turn.userChoicePrompt}
                onAnswer={(reply) => onUserChoiceAnswer(turn.id, reply)}
              />
            ))}

          {/* A tool that asks before running: Approve / Decline. Plain text. */}
          {turn.status === "pending" && turn.toolConfirmPrompt && onToolConfirm && (
            <ToolConfirmPrompt
              prompt={turn.toolConfirmPrompt}
              onRespond={(approved, dontAskAgain) => onToolConfirm(turn.id, approved, dontAskAgain)}
            />
          )}

          {/* The soft tool-call limit's pause: Continue / Stop here */}
          {turn.status === "pending" && turn.toolLimitPrompt && onToolLimitAnswer && (
            <ToolLimitPrompt
              prompt={turn.toolLimitPrompt}
              onAnswer={(shouldContinue) => onToolLimitAnswer(turn.id, shouldContinue)}
            />
          )}

          {/* OAuth popup in progress */}
          {turn.status === "needs_consent" && turn.consentState && (
            <ConsentPopupStatus
              serverName={turn.consentState.mcp_server_name}
              reason={turn.consentState.reason}
              popupCount={popupCount}
            />
          )}

          {/* Previously declined — inline connect prompt */}
          {turn.status === "consent_declined" && turn.consentState?.type === "needs_consent" && (
            <InlineConsentMessage
              serverName={turn.consentState.mcp_server_name}
              onConnect={() => turn.consentState && onInlineConnect(turn.consentState)}
              onDismiss={() => {}}
            />
          )}

          {/* Cancelled or timed-out — simple status line */}
          {turn.status === "consent_declined" &&
            turn.consentState?.type === "consent_declined" &&
            turn.errorDetail && (
              <span style={{ color: "var(--color-text-secondary)", fontStyle: "italic" }}>
                {turn.errorDetail}
              </span>
            )}
          {turn.status === "consent_declined" &&
            turn.consentState?.type === "consent_declined" &&
            onRetry && (
              <RetryControl
                wroteTools={turn.wroteTools === undefined ? [] : turn.wroteTools}
                disabled={retryDisabled}
                onRetry={onRetry}
              />
            )}

          {/* Per-user static credential needed */}
          {turn.status === "needs_credential" && turn.credentialState && (
            <CredentialForm
              serverName={turn.credentialState.mcp_server_name}
              scheme={turn.credentialState.credential_scheme}
              onSubmit={(credential) =>
                onSubmitCredential?.(
                  turn.id,
                  turn.credentialState?.mcp_server_id ?? "",
                  credential
                ) ?? Promise.resolve(undefined)
              }
              onDismiss={() => onDismissCredential?.(turn.id)}
            />
          )}

          {/* The secrets a tool minted for the employee, masked, at the end */}
          {(turn.status === "done" || turn.status === "error") &&
            onRevealSecret &&
            onDismissSecret && (
              <SecretRevealBox
                secrets={turn.secrets ?? []}
                unavailable={turn.secretsUnavailable === true}
                onReveal={(secretId) => onRevealSecret(turn.id, secretId)}
                onDismiss={(secretId) => onDismissSecret(turn.id, secretId)}
              />
            )}

          {/* The "Save as a skill" / "Automate this" chip - the latest answer
              only, after any card above, before the trailing chrome */}
          {turn.status === "done" && turn.saveAsSuggestion && onSaveAs && onDismissSaveAs && (
            <SaveAsChip
              suggestion={turn.saveAsSuggestion}
              onUse={() => onSaveAs(turn.id)}
              onDismiss={() => onDismissSaveAs(turn.id)}
            />
          )}

          {/* The quiet note when the run compacted earlier tool results */}
          {turn.status === "done" && turn.toolResultsCompacted && <ToolResultsCompactedNote />}

          {/* Tokens and estimated cost, only when the server sent them */}
          {/* The bottom line: the ⋯ menu (Copy; Branch) beside the usage line */}
          {turn.status === "done" && (turn.usage || showAnswerMenu || checkMessageId !== null) && (
            <div style={{ display: "flex", alignItems: "center", gap: 10, marginTop: 6 }}>
              {showAnswerMenu && (
                <MessageMenu
                  copy={answerCopy}
                  onBranch={
                    branchMessageId !== null && onBranch
                      ? () => onBranch(branchMessageId)
                      : undefined
                  }
                  align="start"
                  testId="answer-menu"
                />
              )}
              {checkMessageId !== null && onCheckAnswer && onReadAnswerCheck && (
                <AnswerCheck
                  messageId={checkMessageId}
                  initial={turn.answerCheck}
                  version={turn.responseText.length}
                  onCheck={onCheckAnswer}
                  onRead={onReadAnswerCheck}
                  getAnswerRoot={() =>
                    document.querySelector<HTMLElement>(
                      `[data-answer-text="${CSS.escape(checkMessageId)}"]`
                    )
                  }
                />
              )}
              {turn.usage && <UsageLine usage={turn.usage} />}
            </div>
          )}

          {/* A turn running elsewhere, or stopped; else the error */}
          {turn.lastSeenAlive ? (
            <LastSeenAliveLine alive={turn.lastSeenAlive} />
          ) : (
            turn.status === "error" && (
              // A Stop is the employee's own doing, not a failure.
              <div
                data-testid={turn.stopped ? "stopped-turn-note" : undefined}
                style={{
                  color: turn.stopped ? "var(--color-text-secondary)" : "var(--color-error)",
                  fontStyle: turn.stopped ? "italic" : undefined,
                }}
              >
                {turn.errorDetail}
              </div>
            )
          )}
          {/* The quiet line when the Stop restarted the workspace's background processes */}
          {turn.workspaceDaemonsRestarted && (turn.stopped || turn.cutOffReason === "stopped") && (
            <WorkspaceDaemonsRestartedNote />
          )}

          {turn.status === "error" && (onResume || onRetry) && (
            <div
              data-testid="failed-turn-actions"
              style={{ display: "flex", flexWrap: "wrap", alignItems: "flex-start", columnGap: 14 }}
            >
              {onResume && (
                <ContinueControl
                  disabled={retryDisabled}
                  onContinue={onResume}
                  title="Carry on from the tool calls already made"
                />
              )}
              {onRetry && (
                <RetryControl
                  wroteTools={turn.wroteTools === undefined ? [] : turn.wroteTools}
                  disabled={retryDisabled}
                  onRetry={onRetry}
                />
              )}
            </div>
          )}

          {/* An answer cut off by the model's output limit: kept as
              written, with the note, Continue and ↻ Retry (latest turn only). */}
          {turn.status === "done" && turn.cutOff && (
            <CutOffNote
              wroteTools={turn.wroteTools === undefined ? [] : turn.wroteTools}
              onContinue={turn.responseUnreadable ? undefined : onContinue}
              onRetry={onRetry}
              disabled={retryDisabled}
              error={turn.continueError}
              reason={turn.cutOffReason}
              quiet={turn.responseUnreadable}
            />
          )}
          {/* A Continue that failed on an answer that is no longer cut off (reload/other tab) */}
          {turn.status === "done" && !turn.cutOff && turn.continueError && (
            <div role="alert" style={{ color: "var(--color-error)", fontSize: 12 }}>
              {turn.continueError}
            </div>
          )}

          {/* Continue / ↻ Retry of a failed automation run,
              under its failure message in the run's delivery thread */}
          {turn.runRetry && (onRunRetry || onRunContinue) && (
            <AutomationRunRedoControls
              canRetry={turn.runRetry.canRetry && !!onRunRetry}
              canContinue={turn.runRetry.canContinue && !!onRunContinue}
              wroteTools={turn.runRetry.wroteTools}
              disabled={runRedoDisabled}
              onRetry={() => onRunRetry?.()}
              onContinue={() => onRunContinue?.()}
            />
          )}
          {runRedoError && (
            <div role="alert" style={{ color: "var(--color-error)", fontSize: 12 }}>
              {runRedoError}
            </div>
          )}

          {/* A reloaded prompt that may still be running elsewhere */}
          {turn.stillRunning && !turn.lastSeenAlive && (
            <span style={{ color: "var(--color-text-secondary)", fontStyle: "italic" }}>
              Still working on this — reload to check.
            </span>
          )}

          {/* Empty-turn fallback — prevents a fully blank container */}
          {turn.status === "done" &&
            !turn.stillRunning &&
            !turn.responseText &&
            turn.traceEvents.length === 0 && (
              <span style={{ color: "var(--color-text-secondary)", fontStyle: "italic" }}>
                No response.
              </span>
            )}
        </div>
      </div>
    </div>
  );
}
