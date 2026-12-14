import type { AutomationBlockOut } from "@collhive/types";
import PersonalSkillMarker from "./PersonalSkillMarker";

interface Props {
  block: AutomationBlockOut;
  /**
   * Extended to the picker — `isPickerBlockWriteBlocked`.
   * Distinct from `frozen` below: this is WHY the row can never be picked
   * (drives the "writes — unavailable" caption + the danger-toned glyph) — a `frozen` row is pickable in
   * principle, just not right now.
   */
  writeBlocked: boolean;
  /** The block can write and is selectable - caption "writes, needs approval". */
  writeNeedsApproval?: boolean;
  /**
   * True while a save is in flight — the
   * row renders disabled exactly like a `writeBlocked` one, but WITHOUT the
   * writes caption (the reason is unrelated to write-capability).
   */
  frozen?: boolean;
  /** One of the owner's personal skills ("Your skills" group) — shows the only-you marker. */
  personal?: boolean;
  onPick: () => void;
}

/**
 * The kind glyph (the Canvas palette's glyph language, reused here since the
 * simplified picker has no glyph spec of its own): trigger = filled accent dot, condition = rotated logic square,
 * for_each = logic ring, action = neutral rounded square, delivery =
 * filled ok-tone dot. A `writeBlocked` row renders its glyph in the danger
 * token instead of its normal kind color — a `frozen` (save-in-flight) row keeps its normal color,
 * since `writeBlocked` is the only reason the mock reserves the danger tone
 * for.
 */
/**
 * Exported for reuse by `AutomationStepConfigPanel` — its
 * "kind glyph" header ornament is the same glyph language, just reused
 * rather than redrawn for a second surface.
 */
export function glyphFor(kind: string, writeBlocked: boolean) {
  const base: React.CSSProperties = { flexShrink: 0, display: "inline-block" };
  const dangerColor = "var(--color-composer-danger)";
  switch (kind) {
    case "trigger":
      return (
        <span
          style={{
            ...base,
            width: 6,
            height: 6,
            borderRadius: 0,
            background: writeBlocked ? dangerColor : "var(--color-composer-accent)",
          }}
        />
      );
    case "condition":
      return (
        <span
          style={{
            ...base,
            width: 6,
            height: 6,
            background: writeBlocked ? dangerColor : "var(--color-composer-logic)",
            transform: "rotate(45deg)",
          }}
        />
      );
    case "for_each":
      return (
        <span
          style={{
            ...base,
            width: 7,
            height: 7,
            borderRadius: 0,
            border: `1.5px solid ${writeBlocked ? dangerColor : "var(--color-composer-logic)"}`,
          }}
        />
      );
    case "delivery":
      return (
        <span
          style={{
            ...base,
            width: 6,
            height: 6,
            borderRadius: 0,
            background: writeBlocked ? dangerColor : "var(--color-composer-ok)",
          }}
        />
      );
    default:
      // action, and any future kind — the handoff's "action = neutral
      // rounded square" glyph.
      return (
        <span
          style={{
            ...base,
            width: 6,
            height: 6,
            borderRadius: 0,
            background: writeBlocked ? dangerColor : "var(--color-composer-neutral-glyph)",
          }}
        />
      );
  }
}

/**
 * One row in the block picker (`padding 9px 11px`, bordered,
 * glyph + title + mono description). A
 * write-blocked row renders visible but non-
 * interactive with the "writes, automations can't write in this workspace" caption —
 * never hidden (the handoff: "Write-capable blocks are always
 * visible-but-disabled, never hidden"). A `frozen` row (save in flight) gets the same visible-but-disabled
 * treatment, minus the caption.
 */
export default function AutomationBlockPickerRow({
  block,
  writeBlocked,
  writeNeedsApproval = false,
  frozen = false,
  personal = false,
  onPick,
}: Props) {
  const disabled = writeBlocked || frozen;
  return (
    <button
      type="button"
      onClick={onPick}
      disabled={disabled}
      aria-disabled={disabled}
      style={{
        textAlign: "left",
        width: "100%",
        display: "flex",
        alignItems: "flex-start",
        gap: 9,
        padding: "9px 11px",
        border: "1px solid var(--color-composer-border)",
        borderRadius: 0,
        background: "var(--color-composer-card)",
        cursor: disabled ? "not-allowed" : "pointer",
        opacity: disabled ? 0.5 : 1,
        fontFamily: "var(--font-composer-sans)",
      }}
    >
      <span style={{ marginTop: 4 }}>{glyphFor(block.kind, writeBlocked)}</span>
      <span style={{ display: "flex", flexDirection: "column", gap: 3, minWidth: 0 }}>
        {/* Row title: weight 500, `--color-composer-text` (#ebe5da family)
            per the 2a mock — was text-secondary. */}
        <span
          style={{
            display: "flex",
            alignItems: "center",
            gap: 7,
            fontSize: 12.5,
            fontWeight: 500,
            color: "var(--color-composer-text)",
          }}
        >
          {block.display_name}
          {personal && <PersonalSkillMarker />}
        </span>
        {writeBlocked ? (
          <span
            style={{
              fontFamily: "var(--font-composer-mono)",
              fontSize: 10,
              color: "var(--color-composer-danger-text)",
            }}
          >
            writes, automations can't write in this workspace
          </span>
        ) : writeNeedsApproval ? (
          <span
            data-testid="picker-row-writes-needs-approval"
            style={{
              fontFamily: "var(--font-composer-mono)",
              fontSize: 10,
              color: "var(--color-composer-text-dim-2)",
            }}
          >
            writes, needs approval
          </span>
        ) : (
          block.description && (
            <span
              style={{
                fontFamily: "var(--font-composer-mono)",
                fontSize: 10,
                color: "var(--color-composer-text-faint)",
              }}
            >
              {block.description}
            </span>
          )
        )}
      </span>
    </button>
  );
}
