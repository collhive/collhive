/**
 * The docked config panel's "RUNS AS YOU · READ-ONLY" footnote (the second of the two read-only sections the superseded
 * bespoke Canvas inspector uniquely had, folded into the SHARED step config panel;
 * exact copy from the design handoff). Static —
 * no props, no per-step branching: the read-only autonomy ceiling applies
 * uniformly to every automation step, not just action/ai_step ones.
 */
export default function AutomationRunsAsYouFootnote() {
  return (
    <div
      style={{
        padding: 10,
        border: "1px solid var(--color-composer-border)",
        borderRadius: 0,
        background: "var(--color-composer-chrome)",
        display: "flex",
        flexDirection: "column",
        gap: 4,
      }}
    >
      <span
        style={{
          fontFamily: "var(--font-mono)",
          fontSize: 10,
          letterSpacing: "0.14em",
          color: "var(--color-composer-text-dim-2)",
          textTransform: "uppercase",
        }}
      >
        Runs as you · read-only
      </span>
      {/* Sans, not mono — the handoff's own
          rule ("anything the user wrote / prose is sans") applies to this
          explanatory sentence exactly like every other prose surface;
          size/line-height/color are exact (`#6f6862` = text-dim-3). */}
      <span
        style={{
          fontFamily: "inherit",
          fontSize: 11,
          lineHeight: 1.55,
          color: "var(--color-composer-text-dim-2)",
        }}
      >
        Uses your permissions and can only read. Skills that write are blocked before they run.
      </span>
    </div>
  );
}
