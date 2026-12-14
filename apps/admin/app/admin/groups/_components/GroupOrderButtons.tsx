"use client";

import { ArrowDown, ArrowUp } from "lucide-react";

const BUTTON_CLASS =
  "flex h-8 w-8 shrink-0 items-center justify-center rounded-none transition-colors disabled:opacity-30";
const BUTTON_STYLE = {
  border: "1px solid var(--color-border-dark)",
  color: "var(--color-text-secondary)",
  background: "transparent",
};

/**
 * Move up / Move down for one group in the precedence order.
 * Real buttons, labelled with the group's name, so the order is changed by
 * keyboard with no drag. The ids let the page put focus back on the same
 * button after the row has moved.
 */
export function GroupOrderButtons({
  groupId,
  name,
  position,
  isFirst,
  isLast,
  onMove,
}: {
  groupId: string;
  name: string;
  /** 1-based place in the order. */
  position: number;
  isFirst: boolean;
  isLast: boolean;
  onMove: (delta: -1 | 1) => void;
}) {
  return (
    <div className="flex items-center gap-1">
      <span
        className="w-5 text-right font-mono text-xs"
        style={{ color: "var(--color-text-muted)" }}
        aria-hidden="true"
      >
        {position}
      </span>
      <button
        type="button"
        id={`group-move-up-${groupId}`}
        data-agent-id={`group-move-up-${groupId}`}
        aria-label={`Move ${name} up`}
        title={`Move ${name} up`}
        disabled={isFirst}
        onClick={() => onMove(-1)}
        className={BUTTON_CLASS}
        style={BUTTON_STYLE}
      >
        <ArrowUp size={13} />
      </button>
      <button
        type="button"
        id={`group-move-down-${groupId}`}
        data-agent-id={`group-move-down-${groupId}`}
        aria-label={`Move ${name} down`}
        title={`Move ${name} down`}
        disabled={isLast}
        onClick={() => onMove(1)}
        className={BUTTON_CLASS}
        style={BUTTON_STYLE}
      >
        <ArrowDown size={13} />
      </button>
    </div>
  );
}
