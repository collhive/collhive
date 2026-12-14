import type { FeedsIntoTarget } from "../automationBoardLogic";

interface Props {
  targets: FeedsIntoTarget[];
}

/**
 * The docked config panel's "FEEDS INTO" section (one
 * of the two read-only sections the superseded bespoke Canvas inspector
 * uniquely had, folded into the SHARED step config panel so it renders identically
 * over both the Board and Canvas). Read-only — fan-in ("receives from") has
 * its own live editor (`AutomationFanInEditor`); this is its downstream
 * mirror, with no edit affordance of its own (only the SOURCE end of an
 * edge is ever edited, from the target step's own panel).
 */
export default function AutomationFeedsIntoSection({ targets }: Props) {
  return (
    <div style={{ display: "flex", flexDirection: "column", gap: 6 }}>
      <span
        style={{
          fontSize: 9,
          fontFamily: "var(--font-composer-mono)",
          fontWeight: 500,
          letterSpacing: "0.14em",
          color: "var(--color-composer-text-faint)",
          textTransform: "uppercase",
        }}
      >
        Feeds into
      </span>
      {targets.length === 0 ? (
        <span
          style={{
            fontFamily: "var(--font-composer-mono)",
            fontSize: 10.5,
            color: "var(--color-composer-text-ghost)",
          }}
        >
          Nothing yet — add a step downstream to feed this one forward.
        </span>
      ) : (
        <div style={{ display: "flex", flexDirection: "column", gap: 4 }}>
          {/* Mock row recipe: field bg + the
              `--color-composer-border` token (not hairline) + `7px 9px`
              padding + a 6px ok-toned glyph — was chrome bg + hairline +
              `6px 9px` + no glyph, a different row recipe than drawn. */}
          {targets.map((target) => (
            <span
              key={target.id}
              style={{
                display: "flex",
                alignItems: "center",
                gap: 7,
                padding: "7px 9px",
                border: "1px solid var(--color-composer-border)",
                borderRadius: 0,
                background: "var(--color-composer-field)",
                fontFamily: "var(--font-composer-sans)",
                fontSize: 11.5,
                color: "var(--color-composer-text-secondary)",
              }}
            >
              <span
                style={{
                  width: 6,
                  height: 6,
                  borderRadius: 0,
                  background: "var(--color-composer-ok)",
                  flexShrink: 0,
                }}
              />
              {target.title}
            </span>
          ))}
        </div>
      )}
    </div>
  );
}
