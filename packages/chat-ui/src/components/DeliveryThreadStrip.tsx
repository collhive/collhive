import type { AutomationDeliveryOut, EmployeePersona } from "@collhive/types";
import { ChevronDown, ChevronUp } from "lucide-react";
import { type ReactNode, useEffect, useState } from "react";
import { getDeliveryStripCollapsed, setDeliveryStripCollapsed } from "../localUserSettings";
import { isNarrowWindow } from "../narrowWindow";
import {
  formatRunDateTime,
  formatStatusLabel,
  formatTokenUsage,
  isOkStatus,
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

/**
 * Collapsed or not: the viewer's stored choice (one for every automation chat on
 * this device), else the window width — collapsed on a phone, followed live until
 * a choice is made. The strip only mounts once a conversation and its delivery
 * have loaded in the browser, so storage and width are read in the initializers:
 * the first paint is already the right state, with no expanded flash on a phone.
 */
function useStripCollapsed(): [boolean, () => void] {
  const [choice, setChoice] = useState<boolean | undefined>(() => getDeliveryStripCollapsed());
  const [narrow, setNarrow] = useState(() => isNarrowWindow());
  useEffect(() => {
    const update = () => setNarrow(isNarrowWindow());
    update();
    window.addEventListener("resize", update);
    return () => window.removeEventListener("resize", update);
  }, []);
  const collapsed = choice ?? narrow;
  const toggle = () => {
    setDeliveryStripCollapsed(!collapsed);
    setChoice(!collapsed);
  };
  return [collapsed, toggle];
}

export default function DeliveryThreadStrip({ delivery, persona, onOpenAutomation }: Props) {
  const [collapsed, toggle] = useStripCollapsed();
  const tokenLabel = formatTokenUsage(delivery.token_usage);
  const statusLabel = formatStatusLabel(delivery.status);
  const Chevron = collapsed ? ChevronDown : ChevronUp;
  const toggleButton = (
    <button
      key="strip-toggle"
      type="button"
      data-testid="delivery-thread-strip-toggle"
      onClick={toggle}
      aria-expanded={!collapsed}
      aria-label={collapsed ? "Expand run details" : "Collapse run details"}
      style={{
        display: "inline-flex",
        alignItems: "center",
        justifyContent: "center",
        flexShrink: 0,
        // A 32 px tap target; the negative margin keeps the line as tall as the icon.
        minWidth: 32,
        minHeight: 32,
        margin: -7,
        color: "var(--color-text-secondary)",
        background: "none",
        border: "none",
        cursor: "pointer",
        padding: 2,
      }}
    >
      <Chevron size={14} aria-hidden="true" />
    </button>
  );
  const mono = {
    fontFamily: "var(--font-mono)",
    letterSpacing: "0.04em",
  } as const;
  // The toggle is the strip's last child, outside the content that can overflow or
  // wrap, so it stays inside the chat column at any width (the column clips overflow).
  const frame = (collapsedStrip: boolean, content: ReactNode) => (
    <div
      data-testid="delivery-thread-strip"
      data-collapsed={collapsedStrip ? "true" : undefined}
      style={{
        display: "flex",
        alignItems: "center",
        gap: 8,
        padding: collapsedStrip ? "4px 24px" : "8px 24px",
        borderBottom: "1px solid var(--color-border-dark)",
        flexShrink: 0,
      }}
    >
      {content}
      {toggleButton}
    </div>
  );
  if (collapsed) {
    return frame(
      true,
      <div style={{ flex: 1, minWidth: 0, display: "flex", alignItems: "center", gap: 8 }}>
        {persona && <PersonaAvatar name={persona.name} iconUrl={persona.icon_url} size={18} />}
        <span
          style={{
            flex: 1,
            minWidth: 0,
            overflow: "hidden",
            textOverflow: "ellipsis",
            whiteSpace: "nowrap",
            fontSize: 11,
            color: "var(--color-text-secondary)",
            ...mono,
          }}
        >
          {delivery.display_name}
        </span>
        {!isOkStatus(delivery.status) && (
          <span
            style={{ flexShrink: 0, fontSize: 11, color: "var(--color-text-secondary)", ...mono }}
          >
            {statusLabel}
          </span>
        )}
        <span
          role="img"
          aria-label={`Status: ${statusLabel}`}
          title={statusLabel}
          style={{
            width: 8,
            height: 8,
            flexShrink: 0,
            borderRadius: "50%",
            background: runStatusColorToken(delivery.status),
          }}
        />
      </div>
    );
  }
  return frame(
    false,
    <div
      style={{
        flex: 1,
        minWidth: 0,
        display: "flex",
        flexWrap: "wrap",
        alignItems: "center",
        gap: "4px 10px",
      }}
    >
      {persona && (
        <span
          style={{
            display: "inline-flex",
            alignItems: "center",
            gap: 8,
            minWidth: 0,
            maxWidth: "100%",
            padding: "2px 8px 2px 2px",
            background: "color-mix(in srgb, var(--color-warm-authority) 10%, transparent)",
            border: "1px solid var(--color-border-accent)",
          }}
        >
          <PersonaAvatar name={persona.name} iconUrl={persona.icon_url} size={18} />
          <span
            style={{
              minWidth: 0,
              overflow: "hidden",
              textOverflow: "ellipsis",
              whiteSpace: "nowrap",
              fontSize: 11,
              color: "var(--color-accent-text)",
              ...mono,
            }}
          >
            {persona.name}
          </span>
        </span>
      )}
      <span
        style={{
          minWidth: 0,
          overflowWrap: "anywhere",
          fontSize: 10,
          color: "var(--color-text-secondary)",
          ...mono,
        }}
      >
        {delivery.display_name} · delivery thread · run {formatRunDateTime(delivery.run_at)} ·{" "}
        <span style={{ color: runStatusColorToken(delivery.status) }}>{statusLabel}</span>
        {tokenLabel && <> · {tokenLabel}</>}
      </span>
      <button
        type="button"
        onClick={onOpenAutomation}
        style={{
          marginLeft: "auto",
          fontSize: 10,
          color: "var(--color-accent-text)",
          ...mono,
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
