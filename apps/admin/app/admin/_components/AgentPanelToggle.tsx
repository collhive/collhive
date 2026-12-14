"use client";

// Token aliases — this used to be a private hard-coded
// palette (`#C8AB6B`, `#5C5C5C`, and 8%/10%/40% literal white/gold
// washes) that never repainted for the light theme (ConfirmPrompt.tsx and AgentPanel.tsx had
// the same pattern).
const T = {
  gold: "var(--color-accent-text)",
  goldBg: "color-mix(in srgb, var(--color-warm-authority) 10%, transparent)",
  goldBorder: "var(--color-border-accent)",
  borderDark: "var(--color-border-dark)",
  textMuted: "var(--color-text-muted)",
} as const;

export function AgentPanelToggle({
  label,
  active,
  onClick,
}: {
  label: string;
  active: boolean;
  onClick: () => void;
}) {
  return (
    <button
      type="button"
      onClick={onClick}
      className="rounded-none px-2 py-0.5 text-[10px] font-medium uppercase tracking-wider transition-colors"
      style={
        active
          ? { background: T.goldBg, border: `1px solid ${T.goldBorder}`, color: T.gold }
          : { background: "transparent", border: `1px solid ${T.borderDark}`, color: T.textMuted }
      }
    >
      {label}
    </button>
  );
}
