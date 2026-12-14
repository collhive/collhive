"use client";

import type { AgentAction } from "@collhive/types";

// Token aliases — this used to be a private hard-coded
// palette (`#C8AB6B` and 6%/40% literal gold washes) that never repainted
// for the light theme; ConfirmPrompt.tsx, AgentPanel.tsx and
// AgentPanelToggle.tsx had the same pattern.
const gold = "var(--color-accent-text)";
const goldSubtle = "color-mix(in srgb, var(--color-warm-authority) 10%, transparent)";

const ACTION_LABELS: Record<string, string> = {
  navigate_to: "navigate",
  highlight_element: "highlight",
  open_drawer: "open drawer",
  prefill_field: "prefill",
  focus_element: "focus",
};

export function ActionChip({ action }: { action: AgentAction }) {
  const type = action.action_type ?? "unknown";
  const label = ACTION_LABELS[type] ?? type;
  const detail =
    type === "navigate_to" && "route" in action
      ? (action as { route: string }).route
      : type === "prefill_field" && "field_id" in action
        ? (action as { field_id: string }).field_id
        : null;
  return (
    <span
      className="inline-flex items-center gap-1.5 rounded-none px-2 py-1 font-mono text-xs"
      // No border: --color-border-accent
      // failed 3:1 in light when this was decided (it has cleared 3:1 since
      // then). The wash is the sole visual boundary, bumped 6% ->
      // 10% to stay legible without it.
      style={{ background: goldSubtle, color: gold }}
    >
      <span style={{ opacity: 0.7 }}>▶</span>
      {label}
      {detail && <span style={{ opacity: 0.6 }}>· {detail}</span>}
    </span>
  );
}
