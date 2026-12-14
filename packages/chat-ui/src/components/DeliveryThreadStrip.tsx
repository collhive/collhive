import type { AutomationDeliveryOut, EmployeePersona } from "@collhive/types";
import {
  formatRunDateTime,
  formatStatusLabel,
  formatTokenUsage,
  runStatusColorToken,
} from "../runFormatting";
import PersonaAvatar from "./PersonaAvatar";

/**
 * The delivery-thread strip anchoring an open conversation to the automation
 * run that created it — a persona pill, the automation name, the run's
 * time and status (and token usage, when the run dispatched at least one
 * ai_step), and the "view automation" bridge back to the Automations screen
 * (a deep link to the delivering automation).
 *
 * Rendered by `ChatScreen` only when the currently open conversation IS a
 * delivery thread — i.e. its id matches a row in the already-fetched
 * `GET /api/automations/deliveries` list (`useDeliveries`). No separate
 * fetch: every field this strip needs (`display_name`, `run_at`, `status`,
 * `token_usage`) already rides on `AutomationDeliveryOut`, added for exactly
 * this purpose (see that schema's own docstring).
 *
 * Status label/color, token, and date formatting all come from the shared
 * `runFormatting` module — this component's own
 * copies WERE the canonical ones every other consumer had drifted from
 * (status/token) or duplicated byte-for-byte (date); all three moved out
 * rather than being kept as a fourth/second copy. This strip
 * draws "run Mon 24 Aug 09:00" — the
 * function's default, plain-space separator; `AutomationRunHistoryRow`
 * wants a middle-dot instead, passed as the second argument
 * there.
 */

interface Props {
  delivery: AutomationDeliveryOut;
  persona: EmployeePersona | undefined;
  onOpenAutomation: () => void;
}

export default function DeliveryThreadStrip({ delivery, persona, onOpenAutomation }: Props) {
  const tokenLabel = formatTokenUsage(delivery.token_usage);
  const statusLabel = formatStatusLabel(delivery.status);
  return (
    <div
      data-testid="delivery-thread-strip"
      style={{
        display: "flex",
        alignItems: "center",
        gap: 10,
        padding: "8px 24px",
        borderBottom: "1px solid var(--color-border-dark)",
        flexShrink: 0,
      }}
    >
      {persona && (
        <span
          style={{
            display: "inline-flex",
            alignItems: "center",
            gap: 8,
            padding: "2px 8px 2px 2px",
            background: "color-mix(in srgb, var(--color-warm-authority) 10%, transparent)",
            border: "1px solid var(--color-border-accent)",
          }}
        >
          <PersonaAvatar name={persona.name} iconUrl={persona.icon_url} size={18} />
          <span
            style={{
              fontSize: 11,
              color: "var(--color-accent-text)",
              fontFamily: "var(--font-mono)",
              letterSpacing: "0.04em",
            }}
          >
            {persona.name}
          </span>
        </span>
      )}
      <span
        style={{
          fontSize: 10,
          color: "var(--color-text-secondary)",
          fontFamily: "var(--font-mono)",
          letterSpacing: "0.04em",
        }}
      >
        {delivery.display_name} · delivery thread · run {formatRunDateTime(delivery.run_at)} ·{" "}
        <span
          style={{
            color: runStatusColorToken(delivery.status),
          }}
        >
          {statusLabel}
        </span>
        {tokenLabel && <> · {tokenLabel}</>}
      </span>
      <span style={{ flex: 1 }} />
      <button
        type="button"
        onClick={onOpenAutomation}
        style={{
          fontSize: 10,
          color: "var(--color-accent-text)",
          fontFamily: "var(--font-mono)",
          letterSpacing: "0.04em",
          background: "none",
          border: "none",
          cursor: "pointer",
          padding: 0,
        }}
      >
        view automation ›
      </button>
    </div>
  );
}
