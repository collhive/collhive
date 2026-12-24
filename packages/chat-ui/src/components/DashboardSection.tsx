import { countLabel, DASHBOARD_SECTION_LIMIT, type DashboardItem } from "@collhive/chat-core";
import type { EmployeePersona } from "@collhive/types";
import { useId, useState } from "react";
import DashboardRow from "./DashboardRow";

interface Props {
  /** Stable id for tests and anchors, e.g. "needs-you". */
  id: string;
  title: string;
  items: DashboardItem[];
  /** The server cut the list this section is fed from: its count is a lower bound. */
  cut?: boolean;
  /** Shown while the section has no items, e.g. "Nothing needs you" (a cut list says it was cut instead). */
  emptyText: string;
  /** Show every item, with no "Show all" (a section that is capped by what it is). */
  showAllByDefault?: boolean;
  personas: EmployeePersona[];
  onOpen: (item: DashboardItem) => void;
  onStop: (conversationId: string) => void;
  onAnswerConfirm: (
    conversationId: string,
    requestId: string,
    approved: boolean,
    dontAskAgain: boolean
  ) => void;
  canAct: boolean;
}

/** A dashboard section: its heading with the total, up to five rows, "Show all". */
export default function DashboardSection({
  id,
  title,
  items,
  cut = false,
  emptyText,
  showAllByDefault = false,
  personas,
  onOpen,
  onStop,
  onAnswerConfirm,
  canAct,
}: Props) {
  const [expanded, setExpanded] = useState(false);
  const headingId = useId();
  const open = expanded || showAllByDefault;
  const shown = open ? items : items.slice(0, DASHBOARD_SECTION_LIMIT);

  return (
    <section data-testid={`dashboard-section-${id}`} aria-labelledby={headingId}>
      <h2
        id={headingId}
        style={{
          margin: "0 0 4px",
          fontSize: 11,
          fontWeight: 600,
          letterSpacing: "0.06em",
          textTransform: "uppercase",
          color: "var(--color-text-secondary)",
          fontFamily: "var(--font-mono)",
        }}
      >
        {title}{" "}
        <span data-testid={`dashboard-count-${id}`} style={{ color: "var(--color-accent-text)" }}>
          {countLabel(items.length, cut)}
        </span>
      </h2>
      {items.length === 0 ? (
        <p style={{ margin: "6px 0 0", fontSize: 12, color: "var(--color-text-secondary)" }}>
          {cut ? "None among your most recent conversations" : emptyText}
        </p>
      ) : (
        <ul style={{ margin: 0, padding: 0 }}>
          {shown.map((item) => (
            <DashboardRow
              key={item.key}
              item={item}
              personas={personas}
              onOpen={onOpen}
              onStop={onStop}
              onAnswerConfirm={onAnswerConfirm}
              canAct={canAct}
            />
          ))}
        </ul>
      )}
      {!showAllByDefault && items.length > DASHBOARD_SECTION_LIMIT && (
        <button
          type="button"
          data-testid={`dashboard-show-all-${id}`}
          onClick={() => setExpanded(!expanded)}
          aria-expanded={expanded}
          style={{
            marginTop: 6,
            background: "none",
            border: "none",
            padding: 0,
            fontFamily: "var(--font-mono)",
            fontSize: 11,
            color: "var(--color-accent-text)",
            cursor: "pointer",
          }}
        >
          {expanded ? "Show fewer" : `Show all (${countLabel(items.length, cut)})`}
        </button>
      )}
    </section>
  );
}
