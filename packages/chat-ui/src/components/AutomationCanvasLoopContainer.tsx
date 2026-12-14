import type { CanvasRect } from "../automationCanvasLayout";

interface Props {
  rect: CanvasRect;
  /** e.g. "FOR EACH {overdue} · MAX 25" — `FOR EACH`/`MAX` are literal caps; the list-ref/fallback in between renders AS-TYPED (a machine token like `{overdue}` must not be force-uppercased into `{OVERDUE}`, matching every other surface that renders a token as-typed). */
  caption: string;
  isSelected: boolean;
  onSelect: () => void;
}

/**
 * The `for_each` loop container — a dashed outline enclosing its member nodes with a
 * top-left caption. The caption IS the `for_each` step's own visual
 * representation on Canvas (its "node" rect from `computeCanvasLayout` is
 * this same top strip — see that module's docstring) — clicking it selects
 * the `for_each` step, matching every other Canvas node's click-to-select
 * behavior, styled with the same selected-ring language rather than a
 * separate treatment.
 *
 * The caption button carries `data-automation-canvas-loop-caption` — the
 * ONLY part of this container excluded from `AutomationCanvas`'s pan-by-drag
 * and click-vs-drag deselect logic: the
 * rest of the dashed interior (the padding around body members) behaves
 * exactly like empty canvas background — it participates in panning and a
 * plain click there deselects — rather than being a dead zone.
 */
export default function AutomationCanvasLoopContainer({
  rect,
  caption,
  isSelected,
  onSelect,
}: Props) {
  return (
    <div
      data-automation-canvas-container="true"
      style={{
        position: "absolute",
        left: rect.x,
        top: rect.y,
        width: rect.w,
        height: rect.h,
        boxSizing: "border-box",
        border: isSelected
          ? "1.5px solid var(--color-composer-accent)"
          : "1px dashed var(--color-composer-logic-border)",
        borderStyle: isSelected ? "solid" : "dashed",
        borderRadius: 0,
        boxShadow: isSelected ? "0 0 0 4px var(--color-composer-accent-wash-09)" : "none",
      }}
    >
      <button
        type="button"
        data-automation-canvas-loop-caption="true"
        onClick={(e) => {
          e.stopPropagation();
          onSelect();
        }}
        style={{
          position: "absolute",
          left: 10,
          top: -9,
          padding: "1px 6px",
          border: "none",
          background: "var(--color-composer-canvas)",
          cursor: "pointer",
          fontFamily: "var(--font-composer-mono)",
          fontSize: 8.5,
          fontWeight: 500,
          color: "var(--color-composer-logic-text-2)",
          maxWidth: rect.w - 20,
          overflow: "hidden",
          textOverflow: "ellipsis",
          whiteSpace: "nowrap",
        }}
      >
        {caption}
      </button>
    </div>
  );
}
