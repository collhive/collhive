import type { ReferenceRoot } from "../automationBoardLogic";

interface Props {
  roots: ReferenceRoot[];
  onInsert: (token: string) => void;
}

/**
 * The reference-hint chip row (spec: "a hint row of
 * referenceable roots for the selected step"): one chip per
 * `computeAvailableRoots` entry, clickable-to-insert when available,
 * shown-but-disabled when not (the "teaches ordering" pillar — a
 * downstream/unreachable step's output is visible so the user learns WHY it
 * can't be used yet, not hidden as if it didn't exist). No autocomplete
 * engine — a click always inserts the literal `{token}` at the focused
 * field's cursor (see `AutomationStepConfigPanel`'s `insertTokenAtCursor`
 * wiring).
 */
export default function AutomationReferenceHints({ roots, onInsert }: Props) {
  if (roots.length === 0) return null;

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: 6 }}>
      <span
        style={{
          fontFamily: "var(--font-composer-mono)",
          fontSize: 9,
          fontWeight: 500,
          letterSpacing: "0.14em",
          color: "var(--color-composer-text-faint)",
          textTransform: "uppercase",
        }}
      >
        Insert a value
      </span>
      <div style={{ display: "flex", flexWrap: "wrap", gap: 6 }}>
        {roots.map((root) => (
          <button
            key={root.token}
            type="button"
            disabled={!root.available}
            aria-disabled={!root.available}
            title={
              root.available
                ? `Insert {${root.token}}`
                : `{${root.token}} isn't available here yet — it runs after this step, or outside its scope.`
            }
            onClick={() => root.available && onInsert(root.token)}
            style={{
              padding: "3px 8px",
              border: `1px solid ${root.available ? "var(--color-composer-border)" : "var(--color-composer-hairline)"}`,
              borderRadius: 0,
              background: "var(--color-composer-field)",
              fontFamily: "var(--font-composer-mono)",
              fontSize: 10.5,
              // Available -> text-muted (the mock's `{trigger.time}` family);
              // disabled keeps text-ghost.
              color: root.available
                ? "var(--color-composer-text-muted)"
                : "var(--color-composer-text-ghost)",
              opacity: root.available ? 1 : 0.55,
              cursor: root.available ? "pointer" : "not-allowed",
            }}
          >
            {/* Disabled chips gain the mock's inline "· downstream"
                annotation alongside the tooltip — the
                "teaches ordering" pillar restated in the chip's own text,
                not just on hover. */}
            {root.available ? `{${root.token}}` : `{${root.token}} · downstream`}
          </button>
        ))}
      </div>
    </div>
  );
}
