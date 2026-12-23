import {
  describeRequestSizes,
  describeRequestTitle,
  formatRequestContext,
  parseRequestPayload,
} from "@collhive/chat-core";
import type { CSSProperties } from "react";
import CopyButton from "./CopyButton";
import RequestContextEntries from "./RequestContextEntries";
import RequestContextSection from "./RequestContextSection";
import RequestContextTools from "./RequestContextTools";
import { REQUEST_CONTEXT_TEXT } from "./requestContextStyles";

interface Props {
  /** The `llm_request_payload` trace row's payload. */
  payload: unknown;
  /** This call is the one that wrote the final answer. */
  isFinalAnswer?: boolean;
}

const MONO: CSSProperties = { fontFamily: "var(--font-mono)", fontSize: 10 };

/**
 * DEBUG: what one model call was actually sent, drawn readably. Built from the
 * call's `llm_request_payload` (the messages and tool definitions as the model wrapper passed
 * them on), collapsed by default; the tools list is collapsed too, each tool's parameter schema
 * behind a second disclosure. The Copy button copies the whole block as plain text.
 */
export default function RequestContextBlock({ payload, isFinalAnswer = false }: Props) {
  const view = parseRequestPayload(payload);
  if (!view) return null;
  const hasTools = view.tools.length > 0 || view.outputTools.length > 0;
  return (
    <details
      data-testid="request-context"
      style={{
        marginBottom: 4,
        border: "1px solid var(--color-border-accent)",
        // The info colour as a rule, not as the summary's text: --color-info on this wash over
        // the bubble is 4.35:1 in light.
        borderLeft: "2px solid var(--color-info)",
        background: "color-mix(in srgb, var(--color-info) 4%, transparent)",
        ...MONO,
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
        <span>Context sent · {describeRequestTitle(view, isFinalAnswer)}</span>
        <CopyButton
          getText={() => formatRequestContext(view, isFinalAnswer)}
          title="Copy context"
        />
      </summary>

      <RequestContextSection title="Model">
        <div style={{ color: "var(--color-text-secondary)" }}>
          {view.model}
          {view.identifier ? ` (${view.identifier})` : ""}
          {view.provider ? ` · ${view.provider}` : ""} · {view.purpose}
          {view.actor ? ` (${view.actor})` : ""} · {view.role.toLowerCase()}
          {view.callIndex !== null ? ` · call ${view.callIndex}` : ""}
        </div>
        {isFinalAnswer && (
          <div data-testid="request-final-answer" style={{ color: "var(--color-text-primary)" }}>
            This call wrote the final answer.
          </div>
        )}
      </RequestContextSection>

      <RequestContextSection title="System prompt">
        {view.systemPrompt !== null ? (
          <pre style={REQUEST_CONTEXT_TEXT}>{view.systemPrompt}</pre>
        ) : (
          <div
            data-testid="request-system-prompt-missing"
            style={{ color: "var(--color-text-secondary)", fontStyle: "italic" }}
          >
            {view.systemPromptMissing}
          </div>
        )}
      </RequestContextSection>

      <RequestContextSection title={`Tools (${view.tools.length})`}>
        {hasTools ? (
          <details data-testid="request-tools">
            <summary style={{ cursor: "pointer", color: "var(--color-text-secondary)" }}>
              {view.tools.length} tool{view.tools.length === 1 ? "" : "s"}
              {view.outputTools.length > 0 ? `, ${view.outputTools.length} for the answer` : ""}
            </summary>
            <RequestContextTools list={view.tools} />
            {view.outputTools.length > 0 && (
              <>
                <div style={{ color: "var(--color-text-primary)", margin: "4px 0 2px" }}>
                  Answer tools
                </div>
                <RequestContextTools list={view.outputTools} />
              </>
            )}
          </details>
        ) : (
          <div style={{ color: "var(--color-text-secondary)", fontStyle: "italic" }}>
            No tools were sent.
          </div>
        )}
      </RequestContextSection>

      <RequestContextSection title="History">
        {view.history.length > 0 ? (
          <RequestContextEntries list={view.history} />
        ) : (
          <div style={{ color: "var(--color-text-secondary)", fontStyle: "italic" }}>
            No earlier messages.
          </div>
        )}
      </RequestContextSection>

      <RequestContextSection title="This message">
        <pre style={REQUEST_CONTEXT_TEXT}>{view.message}</pre>
        {view.afterMessage.length > 0 && (
          <div style={{ marginTop: 4 }}>
            <RequestContextEntries list={view.afterMessage} />
          </div>
        )}
      </RequestContextSection>

      {view.sizes && (
        <RequestContextSection title="Sizes">
          <div style={{ color: "var(--color-text-secondary)" }}>
            {describeRequestSizes(view.sizes)}
          </div>
        </RequestContextSection>
      )}
    </details>
  );
}
