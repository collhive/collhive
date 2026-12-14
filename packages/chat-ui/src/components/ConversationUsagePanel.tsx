import { usageFigures } from "@collhive/chat-core";
import type { ConversationUsageModelOut, ConversationUsageOut } from "@collhive/types";
import { useEffect, useState } from "react";
import ConfirmModal from "./ConfirmModal";

interface Props {
  title: string;
  load: () => Promise<ConversationUsageOut>;
  onClose: () => void;
}

function figuresText(
  tokens: number | null | undefined,
  tokensPartial: boolean | null | undefined,
  cost: string | null | undefined,
  costPartial: boolean | null | undefined
): string {
  return usageFigures({ tokens, tokensPartial, cost, costPartial });
}

function modelTokens(m: ConversationUsageModelOut): number | null {
  return m.input_tokens == null || m.output_tokens == null
    ? null
    : m.input_tokens + m.output_tokens;
}

function rowFigures(m: ConversationUsageModelOut): string {
  const figures = figuresText(modelTokens(m), false, m.cost_usd, m.cost_partial);
  return figures ? ` · ${figures}` : "";
}

function modelName(m: ConversationUsageModelOut): string {
  return m.model ?? "Earlier answers (model not recorded)";
}

/**
 * The conversation's "Usage": total tokens and estimated cost,
 * with a breakdown by model. Shows exactly what the server sent - a field whose
 * box (Tokens, Cost) is off is absent. An estimate: each model's price when the
 * answer was written, so a figure that leaves something out says "(partial)".
 */
export default function ConversationUsagePanel({ title, load, onClose }: Props) {
  const [usage, setUsage] = useState<ConversationUsageOut | null>(null);
  const [failed, setFailed] = useState(false);

  // biome-ignore lint/correctness/useExhaustiveDependencies: loaded once when the panel opens
  useEffect(() => {
    let live = true;
    load().then(
      (u) => live && setUsage(u),
      () => live && setFailed(true)
    );
    return () => {
      live = false;
    };
  }, []);

  return (
    <ConfirmModal
      title={`Usage · ${title}`}
      onCancel={onClose}
      showCloseButton
      maxWidth={440}
      footer={<div />}
    >
      {failed ? (
        <div role="alert" style={{ color: "var(--color-error)", fontSize: 13 }}>
          Couldn't load usage. Try again later.
        </div>
      ) : usage === null ? (
        <div style={{ fontSize: 12, color: "var(--color-text-secondary)" }}>Loading…</div>
      ) : (usage.total_tokens ?? 0) === 0 && (usage.models ?? []).length === 0 ? (
        <div style={{ fontSize: 13, color: "var(--color-text-secondary)" }}>No usage yet.</div>
      ) : (
        <div style={{ display: "grid", gap: 10 }}>
          <div
            data-testid="usage-total"
            style={{ fontSize: 15, color: "var(--color-text-primary)" }}
          >
            {figuresText(
              usage.total_tokens,
              usage.tokens_partial,
              usage.cost_usd,
              usage.cost_partial
            )}
          </div>
          <ul style={{ listStyle: "none", margin: 0, padding: 0, display: "grid", gap: 6 }}>
            {(usage.models ?? []).map((m, i) => (
              <li
                // biome-ignore lint/suspicious/noArrayIndexKey: several rows have no model id; the position keeps keys unique
                key={`${m.model_id ?? "unknown"}-${i}`}
                data-testid="usage-model-row"
                style={{ fontSize: 12, color: "var(--color-text-secondary)" }}
              >
                <span style={{ color: "var(--color-text-primary)" }}>{modelName(m)}</span>
                {` · ${m.calls} ${m.calls === 1 ? "call" : "calls"}${rowFigures(m)}`}
              </li>
            ))}
          </ul>
          <div style={{ fontSize: 11, color: "var(--color-text-secondary)" }}>
            An estimate from each model's price when the answer was written.
          </div>
        </div>
      )}
    </ConfirmModal>
  );
}
