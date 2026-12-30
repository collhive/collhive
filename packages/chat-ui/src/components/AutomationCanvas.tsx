import type { AutomationBlockOut, AutomationOut } from "@collhive/types";
import { useEffect, useMemo, useRef } from "react";
import {
  computeLoopCap,
  computePathMembership,
  isStepWriteBlocked,
  personalStepTitle,
} from "../automationBoardLogic";
import { computeCanvasLayout, deriveCanvasKindLabel } from "../automationCanvasLayout";
import AutomationCanvasEdges from "./AutomationCanvasEdges";
import AutomationCanvasLoopContainer from "./AutomationCanvasLoopContainer";
import AutomationCanvasNode from "./AutomationCanvasNode";

export interface CanvasPan {
  x: number;
  y: number;
}

interface Props {
  automation: AutomationOut;
  /** block_id -> block, merged across every kind the caller has fetched (mirrors `AutomationBoard`). */
  blockById: Map<string, AutomationBlockOut>;
  selectedStepId: string | null;
  onSelectStep: (id: string | null) => void;
  issueStepIds?: ReadonlySet<string>;
  unreachableStepIds?: ReadonlySet<string>;
  /** Personal skill id -> display name, for personal-skill node titles. */
  personalSkillNames?: ReadonlyMap<string, string>;
  /** Session component state owned by the caller (`AutomationsScreen`), NOT this component, so it survives an unmount/remount across the Board<->Canvas flip. */
  zoomPercent: number;
  pan: CanvasPan;
  onPanChange: (pan: CanvasPan) => void;
}

/** Pointer movement (px) below which a mousedown→mouseup pair on the canvas counts as a CLICK (deselect-eligible), not a pan. */
const CANVAS_CLICK_VS_DRAG_THRESHOLD_PX = 4;

/**
 * The Canvas view. Renders the
 * SAME graph the Board renders, laid out by the pure, derived
 * `computeCanvasLayout` (no stored x/y, no drag-to-move).
 *
 * Two deliberate scope cuts (documented here):
 *   - No port-drag edge creation. Every edge renders read-only; wiring
 *     stays the Board/panel's checkbox-based surfaces (`AutomationFanInEditor`,
 *     the branch editor in `AutomationConditionConfigFields`) — a Canvas
 *     drag-to-wire interaction would be a second write path for edges, the
 *     exact class of bug already paid down three times
 *     (edges, `step_id`, disabled blocks).
 *   - No add/armed affordances (no palette, no "+"). Inserting a new step
 *     only happens via the Board's block picker — there is no
 *     palette or inspector column here; the
 *     step config panel (shared, docked by the CALLER exactly as it docks
 *     over the Board) is this view's only editing surface, for the
 *     ALREADY-SELECTED step.
 *
 * Zoom/pan are lifted to the caller ("session component state... the
 * view toggle preserves selection, scroll, and open config across the
 * flip") precisely because THIS component unmounts whenever the toolbar
 * flips back to Board — state owned here would be lost on every flip.
 */
export default function AutomationCanvas({
  automation,
  blockById,
  selectedStepId,
  onSelectStep,
  issueStepIds,
  unreachableStepIds,
  personalSkillNames,
  zoomPercent,
  pan,
  onPanChange,
}: Props) {
  const steps = automation.steps ?? [];
  const edges = automation.edges ?? [];
  const paths = automation.paths ?? [];

  const membership = useMemo(
    () => computePathMembership({ steps, edges, paths }),
    [steps, edges, paths]
  );
  const layout = useMemo(() => computeCanvasLayout(steps, edges), [steps, edges]);

  // Click-vs-drag deselect. Keyed off
  // `mouseup` with a movement threshold, NOT `mousedown` alone: the
  // pan-by-drag gesture below also begins with a mousedown on empty
  // canvas, so the earlier mousedown-only version treated the FIRST pixel
  // of every pan as "outside the graph, deselect" — destroying the
  // selection and closing the docked config panel the instant a pan
  // started, the one thing that must be protected. A genuine click
  // (down and up within `CANVAS_CLICK_VS_DRAG_THRESHOLD_PX` of each other)
  // still deselects, exactly as before; a drag that moves past the
  // threshold does not. Excludes the same chrome selectors the old
  // mousedown-only effect did, PLUS the loop caption specifically (nodes
  // and the caption are the only clickable/selectable leaves inside the
  // canvas world — see `AutomationCanvasLoopContainer`'s docstring on why
  // the rest of a container's interior is intentionally NOT excluded here).
  // `data-automation-composer-validate` is excluded alongside `-save` for
  // the identical reason (same class as the Save
  // exclusion these chrome exclusions were built for) — without it, clicking
  // Validate in Canvas view deselected the node and closed the panel out
  // from under its own response, exactly as an un-excluded Save would have.
  const clickCandidateRef = useRef<{ x: number; y: number } | null>(null);

  useEffect(() => {
    if (!selectedStepId) return;
    function isExcluded(target: EventTarget | null): boolean {
      // Defensive — a real browser never targets the `Document` node
      // itself with a mouse event, but nothing enforces that at the type
      // level, and `Document` has no `.closest`.
      if (!(target instanceof Element)) return false;
      return !!target.closest(
        "[data-automation-canvas-node], [data-automation-canvas-loop-caption], [data-automation-step-config-panel], [data-automation-composer-save], [data-automation-composer-validate], [data-automation-composer-view-toggle], [data-automation-canvas-zoom-cluster]"
      );
    }
    function handlePointerDown(e: MouseEvent) {
      clickCandidateRef.current = isExcluded(e.target) ? null : { x: e.clientX, y: e.clientY };
    }
    function handlePointerUp(e: MouseEvent) {
      const start = clickCandidateRef.current;
      clickCandidateRef.current = null;
      if (!start || isExcluded(e.target)) return;
      const moved = Math.hypot(e.clientX - start.x, e.clientY - start.y);
      if (moved > CANVAS_CLICK_VS_DRAG_THRESHOLD_PX) return; // a pan, not a click
      onSelectStep(null);
    }
    document.addEventListener("mousedown", handlePointerDown);
    document.addEventListener("mouseup", handlePointerUp);
    return () => {
      document.removeEventListener("mousedown", handlePointerDown);
      document.removeEventListener("mouseup", handlePointerUp);
    };
  }, [selectedStepId, onSelectStep]);

  // Pan-by-drag on empty canvas, including a loop container's own dashed
  // interior (the container div used to be
  // excluded wholesale, making its whole interior an un-draggable dead
  // zone; only its caption button, tagged `data-automation-canvas-loop-
  // caption`, is excluded now — see `AutomationCanvasLoopContainer`'s
  // docstring). Left-button only — a right-click's context menu
  // must not also arm a pan. Global mousemove/mouseup track the drag (a
  // plain onMouseMove on the div would miss the pointer once it leaves the
  // element mid-drag); the button-state check in `handleMouseMove` and the
  // window `blur` listener both end a stuck drag whose mouseup never
  // reaches this window (a "lost mouseup" — released outside the
  // window, or the window itself lost focus mid-drag, e.g. alt-tab).
  const dragRef = useRef<{ startX: number; startY: number; startPan: CanvasPan } | null>(null);

  function handleMouseDown(e: React.MouseEvent<HTMLDivElement>) {
    if (e.button !== 0) return;
    const target = e.target as HTMLElement;
    if (target.closest("[data-automation-canvas-node], [data-automation-canvas-loop-caption]")) {
      return;
    }
    dragRef.current = { startX: e.clientX, startY: e.clientY, startPan: pan };
  }

  useEffect(() => {
    function handleMouseMove(e: MouseEvent) {
      const drag = dragRef.current;
      if (!drag) return;
      if ((e.buttons & 1) === 0) {
        // The left button is no longer held (released outside this
        // window/element with no mouseup delivered here) — stop panning
        // rather than keep following an untouched pointer.
        dragRef.current = null;
        return;
      }
      onPanChange({
        x: drag.startPan.x + (e.clientX - drag.startX),
        y: drag.startPan.y + (e.clientY - drag.startY),
      });
    }
    function endDrag() {
      dragRef.current = null;
    }
    document.addEventListener("mousemove", handleMouseMove);
    document.addEventListener("mouseup", endDrag);
    window.addEventListener("blur", endDrag);
    return () => {
      document.removeEventListener("mousemove", handleMouseMove);
      document.removeEventListener("mouseup", endDrag);
      window.removeEventListener("blur", endDrag);
    };
  }, [onPanChange]);

  const scale = zoomPercent / 100;

  return (
    // A pan-by-drag canvas surface (mouse-only, like any graph/diagram
    // editor's canvas) has no discrete ARIA widget role to assign — the
    // actual interactive elements are the node/container buttons rendered
    // inside it, which are independently keyboard/focus-accessible.
    // biome-ignore lint/a11y/noStaticElementInteractions: see comment above
    <div
      data-automation-canvas="true"
      data-scroll-x
      onMouseDown={handleMouseDown}
      style={{
        position: "relative",
        height: 600,
        overflow: "hidden",
        background: "var(--color-composer-canvas)",
        backgroundImage: "radial-gradient(var(--color-composer-grid-dot) 1px, transparent 1px)",
        backgroundSize: "22px 22px",
        cursor: "grab",
        borderRadius: 0,
        border: "1px solid var(--color-composer-hairline)",
      }}
    >
      <div
        style={{
          position: "absolute",
          left: 0,
          top: 0,
          width: layout.width,
          height: layout.height,
          transform: `translate(${pan.x}px, ${pan.y}px) scale(${scale})`,
          transformOrigin: "0 0",
        }}
      >
        {/* Ghost stage bands — purely
            visual guides; nodes are NOT clipped to their band's width (a
            node can be wider than a narrow band, e.g. CHECK — see
            `automationCanvasLayout.ts`'s docstring). Tints WHEN and DO
            (the mock tints bands 1 and 3;
            the original `i % 2 === 1` check tinted CHECK/SEND instead). */}
        {layout.bands.map((band, i) => (
          <div
            key={band.id}
            style={{
              position: "absolute",
              left: band.x,
              top: 0,
              width: band.width,
              height: layout.height,
              borderRight:
                i < layout.bands.length - 1 ? "1px dashed var(--color-composer-grid-dot)" : "none",
              background:
                i % 2 === 0
                  ? "color-mix(in srgb, var(--color-text-primary) 1%, transparent)"
                  : "transparent",
            }}
          >
            <span
              style={{
                position: "absolute",
                left: 0,
                top: 10,
                fontFamily: "var(--font-composer-mono)",
                fontSize: 8.5,
                fontWeight: 600,
                letterSpacing: "0.15em",
                color: "var(--color-composer-text-ghost-2)",
              }}
            >
              {band.label}
            </span>
          </div>
        ))}

        <AutomationCanvasEdges
          edges={edges}
          nodeRects={layout.nodes}
          membership={membership}
          width={layout.width}
          height={layout.height}
        />

        {steps
          .filter((s) => s.role === "for_each")
          .map((step) => {
            const container = layout.containers.get(step.id);
            if (!container) return null;
            const params = (step.params ?? {}) as { list_ref?: string; item_cap?: unknown };
            const block = blockById.get(step.block_id);
            // `computeLoopCap`, not an inline `?? 10` (the Board and Canvas must agree on the
            // SAME effective cap for the same loop; a hand-rolled fallback
            // here could silently diverge from the engine's own
            // min(item_cap, hard_ceiling) rule). `listRefDisplay` renders
            // AS-TYPED — no forced uppercase (see `AutomationCanvasLoop
            // Container`'s `caption` prop doc).
            const maxItems = computeLoopCap(params.item_cap);
            const listRefDisplay = params.list_ref || block?.display_name || "ITEMS";
            const caption = `FOR EACH ${listRefDisplay} · MAX ${maxItems}`;
            return (
              <AutomationCanvasLoopContainer
                key={step.id}
                rect={container}
                caption={caption}
                isSelected={selectedStepId === step.id}
                onSelect={() => onSelectStep(step.id)}
              />
            );
          })}

        {steps
          // The loop caption IS the for_each step's own representation on
          // Canvas (`AutomationCanvas
          // LoopContainer`'s own docstring already said so; this was the
          // one place that contract wasn't honored) — rendering a SECOND,
          // card-styled node squeezed into its 20px caption/anchor strip
          // is a duplicate, not a fallback. The layout still gives the
          // for_each step a node rect (`layout.nodes`) — it's the edge
          // anchor `AutomationCanvasEdges` reads — it's just never handed
          // to `AutomationCanvasNode`.
          .filter((step) => step.role !== "for_each")
          .map((step) => {
            const rect = layout.nodes.get(step.id);
            if (!rect) return null;
            const block = blockById.get(step.block_id);
            const path = membership.get(step.id);
            const kindLabel = deriveCanvasKindLabel(step, block, path?.name ?? null);
            const title =
              personalStepTitle(step, personalSkillNames) ??
              block?.display_name ??
              `${step.role} step`;
            const outcomes =
              step.role === "condition" ? paths.filter((p) => p.condition_step_id === step.id) : [];
            return (
              <AutomationCanvasNode
                key={step.id}
                rect={rect}
                role={step.role}
                kindLabel={kindLabel}
                title={title}
                isSelected={selectedStepId === step.id}
                isBlocked={isStepWriteBlocked(step)}
                blockedTools={step.blocked_write_tools ?? []}
                hasIssue={issueStepIds?.has(step.id) ?? false}
                unreachable={unreachableStepIds?.has(step.id) ?? false}
                pathColor={path?.color ?? null}
                outcomes={outcomes}
                onSelect={() => onSelectStep(step.id)}
              />
            );
          })}
      </div>

      {/* Hint chip — reworded from the
          handoff's drag-to-connect copy (no port-drag exists in v1).
          Positioned relative to the OUTER (unscaled) wrapper, not the
          zoomed/panned world, so it stays put regardless of zoom/pan. */}
      <div
        style={{
          position: "absolute",
          left: 10,
          bottom: 10,
          padding: "6px 9px",
          border: "1px solid var(--color-composer-hairline)",
          borderRadius: 0,
          background: "color-mix(in srgb, var(--color-composer-canvas) 92%, transparent)",
          fontFamily: "var(--font-composer-mono)",
          fontSize: 10,
          color: "var(--color-composer-text-faint)",
          pointerEvents: "none",
        }}
      >
        edges inherit the path colour · wiring is edited in the panel
      </div>
    </div>
  );
}
