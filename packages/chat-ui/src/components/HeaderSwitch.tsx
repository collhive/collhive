// The chat header's labelled on/off switch (DEBUG, DETAILED). Square: a washed track
// with a hairline border, a square knob; on = accent fill with the fixed
// on-accent knob. `tone="debug"` paints the on state with --color-info (the
// DEBUG switch used the non-token --color-debug before it was tokenised).

interface Props {
  label: string;
  on: boolean;
  onToggle: () => void;
  tone?: "accent" | "debug";
}

export default function HeaderSwitch({ label, on, onToggle, tone = "accent" }: Props) {
  const onFill = tone === "debug" ? "var(--color-info)" : "var(--color-warm-authority)";
  return (
    <div
      style={{
        display: "flex",
        alignItems: "center",
        gap: 8,
        fontSize: 10,
        color: on && tone === "debug" ? "var(--color-info)" : "var(--color-text-secondary)",
        fontFamily: "var(--font-mono)",
        letterSpacing: "0.06em",
        userSelect: "none",
      }}
    >
      <span>{label}</span>
      <button
        type="button"
        role="switch"
        aria-label={label}
        aria-checked={on}
        onClick={onToggle}
        style={{
          width: 28,
          height: 16,
          background: on
            ? onFill
            : "color-mix(in srgb, var(--color-text-primary) 12%, transparent)",
          border: `1px solid ${on ? onFill : "var(--color-border-dark)"}`,
          position: "relative",
          cursor: "pointer",
          transition: "background 0.2s",
          flexShrink: 0,
          padding: 0,
        }}
      >
        <span
          style={{
            position: "absolute",
            top: 2,
            left: on ? 14 : 2,
            width: 10,
            height: 10,
            background: on ? "var(--color-on-accent)" : "var(--color-text-secondary)",
            transition: "left 0.2s",
          }}
        />
      </button>
    </div>
  );
}
