/**
 * Small membership chip marking a card as a `for_each` loop body member
 * (body cards render in their natural role
 * columns "each tagged with a small loop chip"; no static
 * design depicts this exact affordance, so this reuses the
 * Canvas palette's "loop = ring" glyph language rather
 * than inventing new copy). Purely a membership marker — no interaction.
 */
export default function AutomationBoardLoopChip() {
  return (
    <span
      style={{
        display: "inline-flex",
        alignItems: "center",
        gap: 4,
        marginTop: 6,
        alignSelf: "flex-start",
        padding: "1px 6px",
        borderRadius: 0,
        background: "var(--color-composer-logic-wash-10)",
      }}
    >
      <span
        style={{
          width: 6,
          height: 6,
          borderRadius: 0,
          border: "1.5px solid var(--color-composer-logic)",
          flexShrink: 0,
        }}
      />
      <span
        style={{
          fontFamily: "var(--font-composer-mono)",
          fontSize: 9,
          color: "var(--color-composer-logic-text)",
        }}
      >
        in loop
      </span>
    </span>
  );
}
