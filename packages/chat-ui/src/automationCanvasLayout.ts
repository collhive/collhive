/**
 * Pure, unit-tested layout logic for the Canvas view. No React here — mirrors `automationBoardLogic.ts`'s
 * discipline: every function takes plain data (the client-joined `AutomationOut`
 * graph) and returns plain data; `AutomationCanvas*` components render the
 * results.
 *
 * Canvas node positions are a DERIVED auto-layout, never a
 * stored free x/y — no schema, no migration, no drag-to-move. Three rules,
 * applied in this order of precedence:
 *   1. band = role — a TOP-LEVEL step (no VALID `container_step_id` — see
 *      the note below) sits in the x-band matching `deriveBoardColumn(role)`.
 *      Band geometry is **CONTENT-DERIVED** (not the
 *      mock's literal offsets): the mock's own x-offsets (0/172/330/540,
 *      "Band x-offsets in the mock") were hand-placed for
 *      its one worked example and physically cannot hold a real `for_each`
 *      container in the 158px-wide CHECK band a node alone needs
 *      `CANVAS_NODE_X_INSET + CANVAS_NODE_WIDTH` = 174px, and a container
 *      needs `+ CANVAS_CONTAINER_PADDING` more = 186px, both wider than
 *      158px — which produced genuine cross-band overlap on the design's own
 *      canonical loop shape. Shrinking nodes below the handoff's own
 *      144-174px width floor would be the worse infidelity, so each band's
 *      width is instead `max(mock proportion, content span + gutter)`:
 *      the mock's own proportions (`CANVAS_BAND_MIN_WIDTHS`) are the FLOOR
 *      (so a sparse/empty band never collapses narrower than the mock drew
 *      it), and the content span (174px for a band of plain nodes, 186px
 *      when the band also hosts a `for_each` container — only ever CHECK,
 *      since `for_each` always maps there per `deriveBoardColumn`) grows the
 *      band when its own content needs more room. Bands are laid left to
 *      right in the fixed WHEN/CHECK/DO/SEND order (`BOARD_COLUMNS`), each
 *      starting exactly where the previous one's own computed width ends —
 *      by construction a band's content can never exceed its own width, so
 *      no node/container can ever cross into a neighbouring band's x-range
 *      (the overlap class once found here is structurally impossible now, not
 *      merely avoided by today's fixtures — see `automationCanvasLayout.
 *      test.ts`'s overlap-invariant property tests).
 *   2. vertical order = `position`, tiebroken by `id` — within a band, or
 *      within a container's own body, steps stack top-to-bottom in
 *      `position` order, order-independent of `steps`' own array order
 *      (exactly like `computePathMembership`'s reachability pass). Equal
 *      `position` values are broken by `id` (a bare `position`-only comparator is only stable
 *      because `Array.prototype.sort` is, which silently falls back to
 *      `steps[]`'s own array order on a tie; `computeNextPosition` numbers
 *      steps per BOARD COLUMN, not per container, so a loop body's first
 *      action and first delivery both land at `position: 0`, and nothing
 *      ever renumbers them — reachable through the app's own logic, not
 *      hostile data, and the DB itself breaks such ties by insertion order
 *      on reload, so an id-based tiebreak is what actually makes the
 *      "deterministic and order-independent" claim below true rather than
 *      merely usually true).
 *   3. loop bodies cluster inside their container's outline — a step with a
 *      VALID `container_step_id` (see below) is EXCLUDED from rule 1/2
 *      entirely (never placed in its own role's band) and instead stacked
 *      directly beneath its `for_each` container, at the SAME x as the
 *      container's own node, regardless of the body member's own role. This
 *      is the explicit override for loop bodies — chosen over "keep body
 *      members in their own natural band, tagged with a chip" (the BOARD's
 *      own rule, `AutomationBoardLoopChip`) because Canvas draws a real
 *      enclosing dashed outline, and an
 *      outline can only enclose a spatially CONTIGUOUS run of nodes — a
 *      body scattered across two or three x-bands would need either a
 *      non-contiguous outline (not what "enclosing its member nodes" means)
 *      or an outline spanning every band between its members' natural
 *      columns (crossing through unrelated top-level nodes in between).
 *      Clustering is the only reading of "loop bodies clustered inside
 *      their container's outline" that produces a sane, always-valid
 *      rectangle. This is an interpretive judgment call, not something the
 *      locked spec spells out geometrically — flagged here rather than
 *      silently assumed.
 *
 *      **A "VALID" `container_step_id`** means it names a step present in this graph slice whose OWN
 *      `role === "for_each"` — a dangling reference (the id isn't in
 *      `steps` at all) or one pointing at a non-`for_each` step (both
 *      already rejected by the backend's `invalid_container_reference`
 *      validator at save time, and `AutomationContainerSelect` only ever
 *      offers `for_each` steps as targets, so this is defensive, not a live
 *      path) is treated as if `container_step_id` were unset — the step
 *      falls back to its own role's band exactly like a top-level step,
 *      matching the BOARD's own behaviour (`AutomationBoard`'s column
 *      grouping never inspects `container_step_id` at all — every step
 *      always renders in its own role's column). Silently dropping such a
 *      step from Canvas entirely (the pre-fix behaviour) made it invisible
 *      and unselectable there while the Board still showed it — the two
 *      views must not disagree on "does this step exist."
 *
 * `computeCanvasLayout`'s signature — `(steps, edges) -> layout` — accepts
 * `edges` for parity with this module's sibling (`computePathMembership`'s
 * `{steps, edges, paths}`) and so the edge-rendering layer built on top of
 * this layout can stay a thin pass over the SAME two inputs; the v1
 * placement algorithm above derives entirely from `role`/`position`/`id`/
 * `container_step_id` and does not read `edges` itself. Recorded here
 * explicitly rather than silently dropping the parameter, since a reader
 * skimming the signature would otherwise reasonably assume edges affect
 * placement.
 */
import type { AutomationEdgeOut, AutomationPathOut, AutomationStepOut } from "@collhive/types";
import {
  BOARD_COLUMNS,
  type BoardColumnId,
  deriveBoardColumn,
  resolvePathTone,
} from "./automationBoardLogic";

// ---------------------------------------------------------------------------
// Ghost stage bands (rule 1) — see this module's docstring for the
// content-derived geometry rule (pin).
// ---------------------------------------------------------------------------

export interface CanvasBandDef {
  id: BoardColumnId;
  label: string;
  x: number;
  width: number;
}

/**
 * The mock's own band proportions ("Band x-offsets in the
 * mock: 0, 172, 330, 540" — read as widths 172/158/210/298, the last one a
 * same-proportioned SEND width derived from the mock's own total canvas
 * width, 1290 - 178 (palette) - 274 (inspector) = 838, i.e. 838 - 540 =
 * 298; both the palette and the inspector are superseded, but the
 * band proportions they were sized against are not). Now a FLOOR, not the
 * literal x-offset table — see this module's docstring.
 */
export const CANVAS_BAND_MIN_WIDTHS: Readonly<Record<BoardColumnId, number>> = {
  when: 172,
  check: 158,
  do: 210,
  send: 298,
};

/**
 * Breathing room after a band's own content span, before the next band's
 * dashed separator — matches `CANVAS_NODE_X_INSET` so the content's left and
 * right margins within its band are symmetric.
 */
export const CANVAS_BAND_GUTTER = 14;

// ---------------------------------------------------------------------------
// Node/container geometry constants. Not pixel-pinned by the handoff beyond
// the 144-174px node-width range and the loop container's own radius/border
// tokens (both honored by the rendering components, not this module) — the
// exact spacing values below (gaps, insets, caption height) are this
// module's own reasonable choices, documented so a future pass can retune
// them without re-deriving the whole layout algorithm.
// ---------------------------------------------------------------------------

/** Within the 144-174px node-width range. */
export const CANVAS_NODE_WIDTH = 160;
/** Uniform for every node — Canvas nodes show only a kind label + title, unlike the Board's richer per-role card bodies, so a single fixed height is faithful, not a simplification of the design. A condition node's outcome chips render past this nominal height via `overflow: visible` — the same accepted precedent the issue/blocked markers already use — rather than this module growing per-role heights and re-deriving vertical spacing. */
export const CANVAS_NODE_HEIGHT = 56;
export const CANVAS_NODE_GAP_Y = 14;
/** Below the 8.5px band label. */
export const CANVAS_BAND_TOP_INSET = 34;
export const CANVAS_NODE_X_INSET = 14;
export const CANVAS_CONTAINER_PADDING = 12;
/** The loop container's own top strip — the for_each step's clickable/edge-anchor rect, doubling as the caption row. */
export const CANVAS_CONTAINER_CAPTION_HEIGHT = 20;

export interface CanvasRect {
  x: number;
  y: number;
  w: number;
  h: number;
}

export interface CanvasLayoutResult {
  /** Every step's own rect — for a `for_each` step, its caption/anchor strip at the top of its container (see `CANVAS_CONTAINER_CAPTION_HEIGHT`), not the whole container box (that's `containers`). */
  nodes: Map<string, CanvasRect>;
  /** One rect per `for_each` step — the dashed outline enclosing that step's own node + every (possibly nested) body member. */
  containers: Map<string, CanvasRect>;
  /** Content-derived (pin) — computed fresh per call, not a static table, since a band's width depends on what it holds. */
  bands: readonly CanvasBandDef[];
  width: number;
  height: number;
}

/** Total-order comparator for rule 2 — `position`, tiebroken by `id` so equal-position siblings have a single, reproducible order regardless of `steps[]`'s own array order. */
function comparePositionThenId(a: AutomationStepOut, b: AutomationStepOut): number {
  return a.position - b.position || a.id.localeCompare(b.id);
}

/**
 * The derived auto-layout (this module's docstring has the full rule
 * table). Deterministic and order-independent in `steps`/`edges` — every
 * grouping below is built from `steps` then explicitly re-sorted by
 * `position`/`id`, never relies on `steps`' own array order.
 */
export function computeCanvasLayout(
  steps: AutomationStepOut[],
  // Accepted for signature parity with `computePathMembership` and the
  // edge-rendering layer built on this layout — see this module's
  // docstring for why v1 placement doesn't read it.
  edges: AutomationEdgeOut[]
): CanvasLayoutResult {
  void edges;

  const stepsById = new Map(steps.map((s) => [s.id, s]));

  /** A container reference is VALID only when it names a present `for_each` step — see this module's docstring. */
  function isValidContainer(containerId: string | null | undefined): boolean {
    if (!containerId) return false;
    return stepsById.get(containerId)?.role === "for_each";
  }

  const childrenByContainer = new Map<string, AutomationStepOut[]>();
  for (const s of steps) {
    const containerId = s.container_step_id;
    if (containerId && isValidContainer(containerId)) {
      if (!childrenByContainer.has(containerId)) childrenByContainer.set(containerId, []);
      childrenByContainer.get(containerId)?.push(s);
    }
  }
  for (const list of childrenByContainer.values()) {
    list.sort(comparePositionThenId);
  }

  const topLevelByBand = new Map<BoardColumnId, AutomationStepOut[]>();
  for (const c of BOARD_COLUMNS) topLevelByBand.set(c.id, []);
  for (const s of steps) {
    if (isValidContainer(s.container_step_id)) continue; // placed via its container's cluster instead (rule 3)
    const band = deriveBoardColumn(s.role);
    if (!band) continue;
    topLevelByBand.get(band)?.push(s);
  }
  for (const list of topLevelByBand.values()) {
    list.sort(comparePositionThenId);
  }

  // Content-derived band geometry (pin) — see this module's
  // docstring. Computed fresh from `topLevelByBand` so a band's width
  // reflects what it actually holds; laid left to right in the fixed
  // WHEN/CHECK/DO/SEND order so bands never reorder.
  const bands: CanvasBandDef[] = [];
  let cursorX = 0;
  for (const column of BOARD_COLUMNS) {
    const stepsInBand = topLevelByBand.get(column.id) ?? [];
    const minWidth = CANVAS_BAND_MIN_WIDTHS[column.id];
    let width = minWidth;
    if (stepsInBand.length > 0) {
      const hasContainer = stepsInBand.some((s) => s.role === "for_each");
      const contentSpan =
        CANVAS_NODE_X_INSET + CANVAS_NODE_WIDTH + (hasContainer ? CANVAS_CONTAINER_PADDING : 0);
      width = Math.max(minWidth, contentSpan + CANVAS_BAND_GUTTER);
    }
    bands.push({ id: column.id, label: column.label, x: cursorX, width });
    cursorX += width;
  }
  const totalWidth = cursorX;

  const nodes = new Map<string, CanvasRect>();
  const containers = new Map<string, CanvasRect>();

  /**
   * Places a `for_each` step's own caption/anchor node at `(x, topY)`, then
   * stacks its body members (recursing for a nested `for_each`) directly
   * beneath it at the SAME x, and finally records the enclosing container
   * rect. Returns the container's bottom y — the caller's cursor for the
   * NEXT sibling in the same stack.
   */
  function placeForEachContainer(step: AutomationStepOut, x: number, topY: number): number {
    nodes.set(step.id, { x, y: topY, w: CANVAS_NODE_WIDTH, h: CANVAS_CONTAINER_CAPTION_HEIGHT });

    const body = childrenByContainer.get(step.id) ?? [];
    let cursorY = topY + CANVAS_CONTAINER_CAPTION_HEIGHT + CANVAS_NODE_GAP_Y;
    for (const member of body) {
      if (member.role === "for_each") {
        const memberBottom = placeForEachContainer(member, x, cursorY);
        cursorY = memberBottom + CANVAS_NODE_GAP_Y;
      } else {
        nodes.set(member.id, { x, y: cursorY, w: CANVAS_NODE_WIDTH, h: CANVAS_NODE_HEIGHT });
        cursorY += CANVAS_NODE_HEIGHT + CANVAS_NODE_GAP_Y;
      }
    }
    const contentBottom =
      body.length > 0 ? cursorY - CANVAS_NODE_GAP_Y : topY + CANVAS_CONTAINER_CAPTION_HEIGHT;
    const containerBottom = contentBottom + CANVAS_CONTAINER_PADDING;

    containers.set(step.id, {
      x: x - CANVAS_CONTAINER_PADDING,
      y: topY - CANVAS_CONTAINER_PADDING,
      w: CANVAS_NODE_WIDTH + CANVAS_CONTAINER_PADDING * 2,
      h: containerBottom - (topY - CANVAS_CONTAINER_PADDING),
    });
    return containerBottom;
  }

  for (const bandDef of bands) {
    let cursorY = CANVAS_BAND_TOP_INSET;
    const x = bandDef.x + CANVAS_NODE_X_INSET;
    for (const step of topLevelByBand.get(bandDef.id) ?? []) {
      if (step.role === "for_each") {
        const bottom = placeForEachContainer(step, x, cursorY);
        cursorY = bottom + CANVAS_NODE_GAP_Y;
      } else {
        nodes.set(step.id, { x, y: cursorY, w: CANVAS_NODE_WIDTH, h: CANVAS_NODE_HEIGHT });
        cursorY += CANVAS_NODE_HEIGHT + CANVAS_NODE_GAP_Y;
      }
    }
  }

  let maxBottom = CANVAS_BAND_TOP_INSET;
  for (const r of nodes.values()) maxBottom = Math.max(maxBottom, r.y + r.h);
  for (const r of containers.values()) maxBottom = Math.max(maxBottom, r.y + r.h);

  return {
    nodes,
    containers,
    bands,
    width: totalWidth,
    height: maxBottom + 40,
  };
}

// ---------------------------------------------------------------------------
// Node kind label ("an 8.5px mono kind label above
// the title (e.g. 'SCHEDULE', 'WEBHOOK', 'CHECK', 'AI STEP · OVERDUE',
// 'DELIVERY · CHAT')"). Only two of the five examples show a " · SUFFIX"
// (an action step's own PATH name; a delivery step's own SUBTYPE) — read
// pragmatically here as two distinct per-role suffix rules rather than one
// general one, since the two examples don't agree on what the suffix IS.
// ---------------------------------------------------------------------------

export function deriveCanvasKindLabel(
  step: Pick<AutomationStepOut, "role">,
  block: { subtype?: string | null } | undefined,
  /** The step's own resolved path name (from `computePathMembership`), when it has exactly one — only ever appended for an `action` step (see this section's docstring). */
  pathName?: string | null
): string {
  const subtype = block?.subtype;
  switch (step.role) {
    case "trigger":
      if (subtype === "scheduled") return "SCHEDULE";
      if (subtype === "webhook") return "WEBHOOK";
      return "TRIGGER";
    case "condition":
      return "CHECK";
    case "for_each":
      return "LOOP";
    case "action":
      return pathName ? `AI STEP · ${pathName.toUpperCase()}` : "AI STEP";
    case "delivery":
      return subtype ? `DELIVERY · ${subtype.toUpperCase()}` : "DELIVERY";
    default:
      return step.role.toUpperCase();
  }
}

// ---------------------------------------------------------------------------
// Edge color ("colours via the SAME computePathMembership the Board
// uses"). Deliberately not a new membership computation: an edge's color is
// simply its TARGET step's resolved path (the same map Board's card
// left-borders read), falling back to the neutral `border-strong` token
// ("Neutral #3b352e before the branch").
// ---------------------------------------------------------------------------

export const CANVAS_EDGE_NEUTRAL_COLOR = "var(--color-composer-border-strong)";

export function deriveCanvasEdgeColor(
  edge: Pick<AutomationEdgeOut, "to_step_id">,
  membership: Map<string, AutomationPathOut | null>
): string {
  const path = membership.get(edge.to_step_id);
  if (!path) return CANVAS_EDGE_NEUTRAL_COLOR;
  return resolvePathTone(path.color).swatch;
}

// ---------------------------------------------------------------------------
// Zoom ("session component state"). Clamped to
// [`CANVAS_ZOOM_MIN`, `CANVAS_ZOOM_MAX`] AND snapped to the `CANVAS_ZOOM_STEP`
// grid — `CANVAS_ZOOM_MIN` is itself a
// multiple of the step (30, not the mock-adjacent-but-off-grid 25) so the
// ladder from the floor and the ladder from the 100% default are the SAME
// grid: 100% is always exactly reachable by repeatedly clicking + / − from
// any on-grid value, including the floor, instead of drifting to values like
// 35/45/... that can never land back on 100.
// ---------------------------------------------------------------------------

export const CANVAS_ZOOM_MIN = 30;
export const CANVAS_ZOOM_MAX = 200;
export const CANVAS_ZOOM_STEP = 10;
export const CANVAS_ZOOM_DEFAULT = 100;

export function clampCanvasZoom(value: number): number {
  const snapped = Math.round(value / CANVAS_ZOOM_STEP) * CANVAS_ZOOM_STEP;
  return Math.min(CANVAS_ZOOM_MAX, Math.max(CANVAS_ZOOM_MIN, snapped));
}
