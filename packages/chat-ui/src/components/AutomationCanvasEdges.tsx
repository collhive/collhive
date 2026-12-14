import type { AutomationEdgeOut, AutomationPathOut } from "@collhive/types";
import type { CanvasRect } from "../automationCanvasLayout";
import { deriveCanvasEdgeColor } from "../automationCanvasLayout";

interface Props {
  edges: AutomationEdgeOut[];
  nodeRects: Map<string, CanvasRect>;
  membership: Map<string, AutomationPathOut | null>;
  width: number;
  height: number;
}

/**
 * A cubic bezier from the source's right-mid port to the target's left-mid
 * port — the normal left-to-right flow between bands.
 *
 * When source and target share the same x-column — a `for_each` container fanning into its own body, or one body
 * member into another (the layout's rule 3 clusters a loop's whole body at the
 * SAME x as its container) — right→left anchoring draws the edge running
 * BACKWARDS across its own nodes instead of down the stack they're actually
 * laid out in. Both shapes are first-class, validator-blessed graphs (the
 * engine explicitly permits `loop → body` and any `body → body` edge inside
 * the same container), so this isn't hostile data to defend against — it's
 * the common case for every intra-loop edge. Anchoring bottom-mid → top-mid
 * (or the reverse, when the target happens to sit ABOVE the source) instead
 * draws the vertical flow the stack actually has.
 */
function edgePath(
  from: CanvasRect,
  to: CanvasRect
): { d: string; sx: number; sy: number; tx: number; ty: number } {
  if (from.x === to.x) {
    const downward = to.y >= from.y;
    const sx = from.x + from.w / 2;
    const sy = downward ? from.y + from.h : from.y;
    const tx = to.x + to.w / 2;
    const ty = downward ? to.y : to.y + to.h;
    const dy = (ty - sy) / 2;
    return { d: `M ${sx},${sy} C ${sx},${sy + dy} ${tx},${ty - dy} ${tx},${ty}`, sx, sy, tx, ty };
  }
  const sx = from.x + from.w;
  const sy = from.y + from.h / 2;
  const tx = to.x;
  const ty = to.y + to.h / 2;
  const dx = (tx - sx) / 2;
  return { d: `M ${sx},${sy} C ${sx + dx},${sy} ${tx - dx},${ty} ${tx},${ty}`, sx, sy, tx, ty };
}

/**
 * The Canvas edge layer ("edges render (bezier, ports
 * as dots, colours via the SAME `computePathMembership`)"). An SVG
 * overlaying the whole canvas world (same coordinate space as the node
 * rects, so no extra transform math is needed beyond the world's own
 * pan/zoom). No port-drag here — wiring-by-dragging is deliberately left out;
 * every edge is drawn read-only from the draft, exactly as authored via the
 * Board/panel wiring surfaces (fan-in checkboxes, the branch editor).
 *
 * `membership` is `computePathMembership({steps, edges, paths})` — the
 * IDENTICAL function/output the Board's own card left-borders read
 * (pinned by a test); this component does no membership computation
 * of its own (see `deriveCanvasEdgeColor`, which is a thin lookup over
 * that same map).
 */
export default function AutomationCanvasEdges({
  edges,
  nodeRects,
  membership,
  width,
  height,
}: Props) {
  return (
    <svg
      role="presentation"
      aria-hidden="true"
      width={width}
      height={height}
      style={{ position: "absolute", left: 0, top: 0, pointerEvents: "none" }}
    >
      {edges.map((edge) => {
        const from = nodeRects.get(edge.from_step_id);
        const to = nodeRects.get(edge.to_step_id);
        if (!from || !to) return null; // defensive — an endpoint outside this layout (e.g. filtered role)
        const { d, sx, sy, tx, ty } = edgePath(from, to);
        const color = deriveCanvasEdgeColor(edge, membership);
        return (
          <g key={edge.id}>
            <path d={d} stroke={color} strokeWidth={1.5} fill="none" />
            <circle cx={sx} cy={sy} r={3} fill={color} />
            <circle cx={tx} cy={ty} r={3} fill={color} />
          </g>
        );
      })}
    </svg>
  );
}
