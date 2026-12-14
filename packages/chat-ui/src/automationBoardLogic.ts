/**
 * Pure, unit-tested logic for the graph-backed Board. No React here — every function takes
 * plain data (the client-joined `AutomationOut` graph) and returns plain
 * data or strings; `AutomationBoard*` components render the results.
 *
 * Two data gaps vs. the read API (flagged, not
 * guessed around): the user-facing `AutomationBlockOut` carries no
 * `config`/`caps` JSONB (those exist only on the admin `BlockResponse`), so
 * a for_each block's `default_item_cap`/`hard_ceiling` and a delivery/chat
 * block's `conversation_mode` are NOT available client-side. Both functions
 * below accept them as optional inputs and fall back to the same defaults
 * the engine itself uses (`backend/constants.py`
 * `DEFAULT_AUTOMATION_LOOP_ITEM_CAP`/`DEFAULT_AUTOMATION_LOOP_HARD_CEILING`)
 * when absent — honest given what the API exposes today, not a guess at
 * per-automation values the client cannot see.
 */
import { newId } from "@collhive/chat-core";
import type {
  AutomationBlockOut,
  AutomationEdgeOut,
  AutomationPathOut,
  AutomationStepOut,
  GraphValidationIssue,
} from "@collhive/types";
import { spreadSuffix } from "./scheduleFormat";

// ---------------------------------------------------------------------------
// Stage columns (role -> column)
// ---------------------------------------------------------------------------

export type BoardColumnId = "when" | "check" | "do" | "send";

export const BOARD_COLUMNS: readonly { id: BoardColumnId; label: string; addLabel: string }[] = [
  { id: "when", label: "WHEN", addLabel: "+ Trigger" },
  { id: "check", label: "CHECK", addLabel: "+ Check" },
  { id: "do", label: "DO", addLabel: "+ Step" },
  { id: "send", label: "SEND", addLabel: "+ Delivery" },
];

// role -> column:
// trigger -> WHEN, condition + for_each -> CHECK, action -> DO, delivery -> SEND.
const ROLE_TO_COLUMN: Record<string, BoardColumnId> = {
  trigger: "when",
  condition: "check",
  for_each: "check",
  action: "do",
  delivery: "send",
};

/** Null for an unrecognised role — callers should skip such a step rather than guess a column. */
export function deriveBoardColumn(role: string): BoardColumnId | null {
  return ROLE_TO_COLUMN[role] ?? null;
}

/**
 * Buckets a flat block list into the picker's four stage columns by each
 * block's own `kind` (`useAutomationBlockCatalog`'s
 * shared-fetch counterpart to `deriveBoardColumn`'s per-STEP role mapping
 * above; a block's `kind` and a step's `role` are the same closed set of
 * strings). A block whose kind maps to no column (defensive — every kind
 * `AutomationBlockOut` can carry today does map) is silently dropped, same
 * as `deriveBoardColumn`'s own `null` contract.
 */
export function groupBlocksByColumn(
  blocks: AutomationBlockOut[]
): Record<BoardColumnId, AutomationBlockOut[]> {
  const result: Record<BoardColumnId, AutomationBlockOut[]> = {
    when: [],
    check: [],
    do: [],
    send: [],
  };
  for (const b of blocks) {
    const column = deriveBoardColumn(b.kind);
    if (column) result[column].push(b);
  }
  return result;
}

// ---------------------------------------------------------------------------
// Loop cap (decision: N = min(params.item_cap ?? block config
// default_item_cap ?? 10, block caps hard_ceiling ?? 100))
// ---------------------------------------------------------------------------

/** Mirrors backend/constants.py — kept in sync by hand (no cross-language import). */
export const DEFAULT_AUTOMATION_LOOP_ITEM_CAP = 10;
export const DEFAULT_AUTOMATION_LOOP_HARD_CEILING = 100;

/**
 * Coerces a value to a positive whole number, mirroring the engine's
 * `_try_coerce_positive_int` (`backend/automations/graph_runner.py`)
 * exactly — a `bool`, `null`/`undefined`, zero/negative, a non-integral
 * float (`7.9`), `NaN`/`Infinity`, or a non-numeric string all fail to
 * `null`. A clean integral number (`7`, `7.0` — JS can't tell those apart)
 * IS accepted, and so — deliberately, matching the engine — is a numeric
 * STRING (`"7"` -> `7`): a `for_each` request body's `item_cap` can arrive
 * as a JSON string, and a client display that silently rejects the exact
 * shape the run itself honours is a drift bug. Shared by `computeLoopCap` (item_cap/default/ceiling)
 * and `deriveCardSubtitle` (a scheduled trigger's `interval_seconds`) so
 * both coercion seams stay in lockstep.
 */
export function coercePositiveInt(value: unknown): number | null {
  let candidate: number;
  if (typeof value === "number") {
    candidate = value;
  } else if (typeof value === "string") {
    const trimmed = value.trim();
    if (!/^[+-]?\d+$/.test(trimmed)) return null;
    candidate = Number.parseInt(trimmed, 10);
  } else {
    return null;
  }
  if (!Number.isFinite(candidate) || !Number.isInteger(candidate)) return null;
  return candidate > 0 ? candidate : null;
}

/**
 * Effective per-run iteration cap for a `for_each` step, computed exactly
 * like the engine's own resolution (`backend/automations/graph_runner.py`):
 * `min(user item_cap ?? block default_item_cap, block
 * hard_ceiling)`, each side defensively falling back to the engine's own
 * constants when absent/malformed. `defaultItemCap`/`hardCeiling` are
 * block-level values the current read API does NOT expose to the client
 * (see this module's docstring) — always `undefined` from a real
 * `AutomationBlockOut` today; accepted here so the rule is still faithfully
 * testable and ready the moment that gap closes.
 */
export function computeLoopCap(
  itemCapParam: unknown,
  defaultItemCap?: unknown,
  hardCeiling?: unknown
): number {
  const resolvedDefault = coercePositiveInt(defaultItemCap) ?? DEFAULT_AUTOMATION_LOOP_ITEM_CAP;
  const resolvedCeiling = coercePositiveInt(hardCeiling) ?? DEFAULT_AUTOMATION_LOOP_HARD_CEILING;
  const userCap = coercePositiveInt(itemCapParam);
  const baseCap = userCap ?? resolvedDefault;
  return Math.min(baseCap, resolvedCeiling);
}

// ---------------------------------------------------------------------------
// Path membership — the pinned traversal rule (spec + decisions-locked
// comment): a card carries a path's color iff EVERY route
// from a root (trigger) step to it passes through that path's outcome
// edge; a card on multiple paths or on none (pre-branch, or a fan-in fed by
// more than one path) has NO border.
// ---------------------------------------------------------------------------

export interface PathMembershipInput {
  steps: AutomationStepOut[];
  edges: AutomationEdgeOut[];
  paths: AutomationPathOut[];
}

function setIntersect(sets: ReadonlySet<string>[]): Set<string> {
  if (sets.length === 0) return new Set();
  let result = new Set(sets[0]);
  for (const s of sets.slice(1)) {
    result = new Set([...result].filter((v) => s.has(v)));
  }
  return result;
}

/**
 * Returns, for every step id, the single `AutomationPathOut` it belongs to
 * (per the rule above) or `null` when it belongs to zero or more-than-one.
 *
 * Algorithm: a step's "frontier" is the SET of path ids that every route
 * reaching it, so far, has crossed — computed by memoized recursion
 * (`resolve` below), not by a single forward pass over a topological order,
 * so a step's frontier is always resolved fully before it's read (immune to
 * any raciness between real edges and inherited container membership; see
 * the for_each note below). A genuine root (no incoming edges, no
 * container) starts with an empty frontier. An edge contributes
 * `frontier(from) ∪ {pathId}` when it is a branch edge (its `outcome_key`
 * resolves to a path) or `frontier(from)` unchanged when it's a plain edge.
 * A step reached by multiple edges takes the INTERSECTION of their
 * contributions — "every route" must agree. A step's final membership is
 * the single path in its frontier when the frontier has exactly one
 * element; `null` for zero (pre-branch), more than one (ambiguous —
 * multiple branches on every route, ONE of which is the nested-branch case:
 * a route through a second condition accumulates both paths' ids and so
 * also renders borderless), or the step is unreachable (see next
 * paragraph).
 *
 * `for_each` BODY steps: under well-formed data a body step has no edge
 * connecting it to anything outside its own container (see
 * `backend/automations/graph_runner.py`'s "for_each execution" section) —
 * so without special handling every body step would read as its own
 * (empty-frontier) root, losing the loop's own border color. Instead, a
 * step with no real inbound edges but a `container_step_id` inherits its
 * CONTAINER's frontier (recursively — a nested loop's body inherits through
 * its own container chain). A condition step inside a body still refines
 * that inherited frontier exactly like any other branch edge — the
 * container-seeding only changes what a body ROOT starts from, not the
 * general union/intersect rule above.
 *
 * A step never reached from any root — a cycle (storable; only self-loops
 * are DB-forbidden — see `graph_runner.py`) or a genuinely disconnected
 * node — gets DETERMINISTIC no-membership (`null`), regardless of
 * `steps[]` order: reachability is computed as plain forward-edge
 * reachability from the zero-incoming-edge roots (order-independent — a
 * step is reachable if ANY path reaches it, full stop), never from
 * per-node indegree exhaustion (which would wrongly mark a step
 * unreachable just because ONE of its several incoming edges dangles off
 * an unreached cycle). An edge FROM an unreached step contributes nothing
 * to its target's frontier (filtered out before the union/intersect above)
 * — so a disconnected cycle feeding into an otherwise legitimately-branched
 * step can never erase that step's real border.
 */
export function computePathMembership({
  steps,
  edges,
  paths,
}: PathMembershipInput): Map<string, AutomationPathOut | null> {
  const pathByConditionOutcome = new Map<string, AutomationPathOut>();
  for (const p of paths) {
    pathByConditionOutcome.set(`${p.condition_step_id}:${p.outcome_key}`, p);
  }

  const stepById = new Map(steps.map((s) => [s.id, s]));
  const incoming = new Map<string, AutomationEdgeOut[]>();
  const outgoing = new Map<string, AutomationEdgeOut[]>();
  const stepIds = new Set(steps.map((s) => s.id));
  for (const e of edges) {
    // Defensive: ignore an edge referencing a step not in this graph slice.
    if (!stepIds.has(e.from_step_id) || !stepIds.has(e.to_step_id)) continue;
    if (!incoming.has(e.to_step_id)) incoming.set(e.to_step_id, []);
    incoming.get(e.to_step_id)?.push(e);
    if (!outgoing.has(e.from_step_id)) outgoing.set(e.from_step_id, []);
    outgoing.get(e.from_step_id)?.push(e);
  }

  // Plain forward-edge reachability from every zero-incoming-edge root
  // (order-independent by construction — a step lands in `seen` the moment
  // ANY edge from an already-seen step reaches it, regardless of which
  // root or which order the frontier list is drained in).
  const rootIds = steps.map((s) => s.id).filter((id) => (incoming.get(id) ?? []).length === 0);
  const seen = new Set<string>();
  const frontierIds: string[] = [...rootIds];
  while (frontierIds.length > 0) {
    const id = frontierIds.pop() as string;
    if (seen.has(id)) continue;
    seen.add(id);
    for (const e of outgoing.get(id) ?? []) {
      if (!seen.has(e.to_step_id)) frontierIds.push(e.to_step_id);
    }
  }

  const frontier = new Map<string, Set<string> | null>();
  const resolving = new Set<string>();

  function resolve(id: string): Set<string> | null {
    if (frontier.has(id)) return frontier.get(id) ?? null;
    if (resolving.has(id)) {
      // A cycle in the resolution chain itself (container_step_id cycle —
      // shouldn't occur, `graph_runner.py` rejects it before a run) — bail
      // out to "unreached" rather than looping forever.
      frontier.set(id, null);
      return null;
    }
    resolving.add(id);
    let result: Set<string> | null;
    if (!seen.has(id)) {
      result = null; // never reached from any root — deterministic, see docstring
    } else {
      const inbound = (incoming.get(id) ?? []).filter((e) => seen.has(e.from_step_id));
      if (inbound.length === 0) {
        const containerId = stepById.get(id)?.container_step_id;
        result = containerId && stepById.has(containerId) ? resolve(containerId) : new Set();
      } else {
        const contributions = inbound.map((e) => {
          const from = resolve(e.from_step_id) ?? new Set<string>();
          if (e.outcome_key == null) return from;
          const path = pathByConditionOutcome.get(`${e.from_step_id}:${e.outcome_key}`);
          if (!path) return from; // no matching path row — treat as a plain edge defensively
          return new Set([...from, path.id]);
        });
        result = setIntersect(contributions);
      }
    }
    resolving.delete(id);
    frontier.set(id, result);
    return result;
  }

  const pathById = new Map(paths.map((p) => [p.id, p]));
  const result = new Map<string, AutomationPathOut | null>();
  for (const s of steps) {
    const f = resolve(s.id);
    if (f && f.size === 1) {
      const pathId = [...f][0];
      result.set(s.id, pathById.get(pathId) ?? null);
    } else {
      result.set(s.id, null);
    }
  }
  return result;
}

// ---------------------------------------------------------------------------
// Column counts (the DO column's "N · parallel" cosmetic suffix)
// ---------------------------------------------------------------------------

/**
 * "N" for every column, or "N · parallel" for DO specifically when at
 * least two of its cards share the same single path (per
 * `computePathMembership`) — the handoff's cosmetic parallelism signal.
 */
export function buildColumnCountLabel(
  column: BoardColumnId,
  columnStepIds: string[],
  membership: Map<string, AutomationPathOut | null>
): string {
  const count = columnStepIds.length;
  if (column !== "do") return String(count);

  const perPath = new Map<string, number>();
  for (const id of columnStepIds) {
    const path = membership.get(id);
    if (path) perPath.set(path.id, (perPath.get(path.id) ?? 0) + 1);
  }
  const isParallel = [...perPath.values()].some((n) => n >= 2);
  return isParallel ? `${count} · parallel` : String(count);
}

// ---------------------------------------------------------------------------
// Card subtitle rule table (ONE function — trigger/action/delivery cards
// only; condition and for_each cards render their own bespoke bodies, not
// this generic subtitle).
// ---------------------------------------------------------------------------

/**
 * Minimal shape of the block context a subtitle needs — deliberately
 * narrower than `AutomationBlockOut` so the rule table itself is easy to
 * unit-test without constructing a full block.
 */
export interface SubtitleBlockContext {
  kind: string;
  subtype: string;
}

/**
 * Minimal automation-level context a subtitle needs (the inbound webhook's
 * auth mode lives on `AutomationOut.webhooks`, not the block or the step —
 * see this module's docstring for why the OUTBOUND delivery/webhook auth
 * type and the delivery/chat conversation-mode can't be resolved the same
 * way). Looked up by THIS step's own id —
 * a graph may have more than one trigger/webhook step, each with its own
 * independently-rotatable credential and `auth_mode`.
 */
export interface SubtitleAutomationContext {
  webhooks?: Array<{ step_id?: string | null; auth_mode: string }> | null;
}

/**
 * The card subtitle rule table (spec, "Cards": "subtitle = the
 * handoff's mono line, derived by a small per-subtype rule"). Kept as ONE
 * function, in per-(kind,subtype) branches, so the whole rule table reads
 * at a glance and is exercised by one test suite.
 *
 * Rule table:
 *   trigger/scheduled — from the step's own params: "every {n} s" when
 *     `interval_seconds` is set, else the backend's `schedule_summary`, else "cron {cron} · {timezone}" (zone UTC when unset), else "schedule"
 *     (defensive fallback — every real scheduled step has one or the other).
 *   trigger/webhook   — THIS step's own credential's `auth_mode` (matched
 *     by `step_id` in `automation.webhooks`): "hmac · signed" | "token" |
 *     "webhook" (fallback — no matching credential yet populated/available).
 *   action/ai_step     — "ai step" (literal).
 *   delivery/chat      — "chat" (conversation-mode is block `config`, not
 *     exposed by `AutomationBlockOut` today — see this module's docstring;
 *     honest fallback rather than a guessed "same/new conversation").
 *   delivery/webhook   — "webhook" (auth-type/signing is block `config` +
 *     an automation field that is NULL on every GET/list except the one
 *     minting response — same gap).
 *   anything else       — the block's own `subtype` as a last-resort label.
 */
export function deriveCardSubtitle(
  step: AutomationStepOut,
  block: SubtitleBlockContext | undefined,
  automation: SubtitleAutomationContext
): string {
  const kind = block?.kind;
  const subtype = block?.subtype;

  if (kind === "trigger" && subtype === "scheduled") {
    const params = (step.params ?? {}) as {
      cron?: string | null;
      timezone?: string | null;
      interval_seconds?: unknown;
      jitter_seconds?: unknown;
    };
    // `coercePositiveInt`, not `typeof === "number"` — a JSON-string
    // interval (`"300"`) is exactly what `scheduler.py`'s `int(raw_interval)`
    // happily runs on; the card
    // must not silently fall through to "cron .../schedule" for a value
    // the engine actually honours.
    const intervalSeconds = coercePositiveInt(params.interval_seconds);
    if (intervalSeconds !== null) {
      return `every ${intervalSeconds} s`;
    }
    if (step.schedule_summary) return step.schedule_summary;
    if (params.cron) {
      return `cron ${params.cron} · ${params.timezone || "UTC"}${spreadSuffix(params.jitter_seconds)}`;
    }
    return "schedule";
  }

  if (kind === "trigger" && subtype === "webhook") {
    const credential = automation.webhooks?.find((w) => w.step_id === step.id);
    if (credential?.auth_mode === "hmac") return "hmac · signed";
    if (credential?.auth_mode === "token") return "token";
    return "webhook";
  }

  if (kind === "action" && subtype === "ai_step") {
    return "ai step";
  }

  if (kind === "action" && subtype === "personal_skill") {
    return "your skill";
  }

  if (kind === "delivery" && subtype === "chat") {
    return "chat";
  }

  if (kind === "delivery" && subtype === "webhook") {
    return "webhook";
  }

  return subtype ?? "";
}

// ---------------------------------------------------------------------------
// Sparse-state hint
// ---------------------------------------------------------------------------

/** True when the automation has zero condition steps — the hint-line trigger. */
export function hasNoBranches(steps: AutomationStepOut[]): boolean {
  return !steps.some((s) => s.role === "condition");
}

// ---------------------------------------------------------------------------
// Path-tone tokens (paths bar pill / card left-border / outcome chips)
// ---------------------------------------------------------------------------

export interface PathTone {
  /** Border color for a pill/chip. */
  border: string;
  /** Wash background for the paths-bar pill (handoff alpha .09). */
  pillBackground: string;
  /** Wash background for a condition card's outcome chip (handoff alpha .1). */
  chipBackground: string;
  /**
   * Swatch color (the pill's/chip's small square) — the handoff pins this
   * SEPARATE from `text` for the blue path (swatch `#5f8fa8`, label text
   * `#7fa8bd`: the paths bar's "all clear" state). Only the accent tone happens to use the same hex for
   * both, which is why this drift (swatch rendering `text`'s color instead)
   * went unnoticed until a second path existed.
   */
  swatch: string;
  /** Label text color. */
  text: string;
}

const KNOWN_PATH_TONES: Record<string, PathTone> = {
  // "overdue" tone — accent (#d9b878), the handoff's only two example
  // colors. Swatch and text
  // are the SAME hex for this tone, per the handoff.
  "#d9b878": {
    border: "var(--color-composer-accent-border)",
    pillBackground: "var(--color-composer-accent-wash-09)",
    chipBackground: "var(--color-composer-accent-wash-10)",
    swatch: "var(--color-composer-accent)",
    text: "var(--color-composer-accent-text)",
  },
  // "all clear" tone — path-blue. Swatch (#5f8fa8) and text (#7fa8bd) are
  // DIFFERENT hexes for this tone, per the handoff — see the PathTone.swatch
  // doc above.
  "#5f8fa8": {
    border: "var(--color-composer-path-blue-border)",
    pillBackground: "var(--color-composer-blue-wash-09)",
    chipBackground: "var(--color-composer-blue-wash-10)",
    swatch: "var(--color-composer-path-blue)",
    text: "var(--color-composer-path-blue-text)",
  },
};

/**
 * Resolves a stored `AutomationPathOut.color` (a DATA value from the DB,
 * not a code literal — see the branding-page hex carve-out this mirrors)
 * to the handoff's exact wash/border/swatch/text tokens for the two colors
 * the design specifies. A future path color outside that two-tone set (an
 * auto-assigned palette) falls back to using the raw color
 * for the border/swatch/text directly, with no wash background (there is
 * no design-system rule yet for computing a faithful alpha wash of an
 * arbitrary color).
 */
export function resolvePathTone(color: string): PathTone {
  const known = KNOWN_PATH_TONES[color.toLowerCase()];
  if (known) return known;
  return {
    border: "var(--color-composer-border)",
    pillBackground: "transparent",
    chipBackground: "transparent",
    swatch: color,
    text: color,
  };
}

// ---------------------------------------------------------------------------
// The block picker's insertion logic.
// Pure functions only — `useAutomationDraft` calls these to mutate the
// draft; `AutomationBlockPicker`/`AutomationsScreen` never compute wiring
// themselves.
// ---------------------------------------------------------------------------

/**
 * Mirrors `backend/constants.py`'s `AUTOMATION_PATH_COLOR_PALETTE` (kept in
 * sync by hand, same convention as `DEFAULT_AUTOMATION_LOOP_ITEM_CAP` above
 * — no cross-language import). Index 0 is the "accent" tone (`resolvePathTone`
 * renders it as the "overdue" example color), index 1 the "path-blue" tone —
 * the server's own auto-assign (`save_automation_graph`, step 8) walks this same
 * list by each path's position within its condition's own path list, so a
 * client-seeded pair using these two colors in this order round-trips
 * through a save with the identical colors it was given (no server-side
 * recolor surprise).
 */
export const AUTOMATION_PATH_COLOR_PALETTE: readonly string[] = ["#d9b878", "#5f8fa8"];

/** The next `position` for a step being appended to the end of a column (0 for an empty column). */
export function computeNextPosition(steps: AutomationStepOut[], column: BoardColumnId): number {
  const inColumn = steps.filter((s) => deriveBoardColumn(s.role) === column);
  if (inColumn.length === 0) return 0;
  return Math.max(...inColumn.map((s) => s.position)) + 1;
}

export interface InsertionAnchorInput {
  /** The new step's own role (== the picked block's `kind`). */
  role: string;
  /** The column the new step lands in (`deriveBoardColumn(role)`). */
  column: BoardColumnId;
  /** The draft's CURRENT steps, before this insertion. */
  steps: AutomationStepOut[];
  /**
   * The insertion anchor (selection = insertion anchor) — the
   * selection as SNAPSHOTTED at the moment the column was armed, not
   * whatever `selectedStepId` happens to hold at pick time (the Board's click-away deselects on any non-card
   * mousedown, the "+" and picker rows included, so a live read here would
   * always see `null` by the time a block is picked — see
   * `AutomationsScreen`'s `armedAnchorStepId`).
   */
  selectedStepId: string | null;
}

/**
 * The ONE incoming edge a
 * newly-picked non-trigger step gets, computed BEFORE the step itself is
 * added to the draft (`steps` is the pre-insertion list). Returns the
 * `from_step_id` to wire a plain edge from, or `null` for no edge at all
 * (a trigger, or a graph with nothing yet to anchor to).
 *
 * Order of preference:
 *   1. The selected card, when one is selected AND it still exists in the
 *      draft AND is not itself a `for_each` body step (selection = insertion
 *      anchor — see the `container_step_id` note below).
 *   2. Else the last card (by `position`) of the NEAREST EARLIER non-empty
 *      column (searching backward through `BOARD_COLUMNS` from the new
 *      step's own column) — "earlier" meaning WHEN < CHECK < DO < SEND.
 *      Since only `role=trigger` steps ever map to WHEN (`deriveBoardColumn`)
 *      and WHEN is always the last column this search reaches, this rule
 *      already covers the third preference ("else the trigger") for free —
 *      there is no separate trigger-fallback branch to write, because by
 *      the time the search would reach WHEN, "the nearest earlier
 *      non-empty column" and "the trigger" are the exact same column.
 *   3. Else `null` — nothing to anchor to (a genuinely empty graph, or a
 *      role that itself maps to WHEN — see the `role === "trigger"` guard
 *      below, which returns `null` before any of this runs).
 *
 * `for_each` BODY steps (`container_step_id != null`) are never a valid
 * anchor, in EITHER branch above: wiring
 * a plain edge onto a step that lives inside a loop container produces
 * `edge_crosses_loop_boundary` at save time, and there is no delete affordance
 * to recover from it — Discard (losing every other edit) is the only escape.
 * A selected body card falls back to the tail-search rule exactly as if
 * nothing were selected; the tail search itself skips body steps when
 * scanning a column's candidates, so a column whose only cards are body
 * steps is treated as empty and the search continues to the earlier column.
 *
 * A trigger step ALWAYS gets `null` (it's a root — a
 * new trigger gets no edges). Insertion never rewires an EXISTING edge —
 * this function only ever produces the one new edge for the step being
 * inserted; it never inspects or changes `edges`.
 */
export function computeInsertionEdge(input: InsertionAnchorInput): { from_step_id: string } | null {
  if (input.role === "trigger") return null;

  const { steps, selectedStepId, column } = input;

  const selected = selectedStepId
    ? steps.find((s) => s.id === selectedStepId && s.container_step_id == null)
    : undefined;
  if (selected) {
    return { from_step_id: selected.id };
  }

  const columnIndex = BOARD_COLUMNS.findIndex((c) => c.id === column);
  for (let i = columnIndex - 1; i >= 0; i--) {
    const candidates = steps.filter(
      (s) => deriveBoardColumn(s.role) === BOARD_COLUMNS[i].id && s.container_step_id == null
    );
    if (candidates.length === 0) continue;
    const last = candidates.reduce((a, b) => (b.position > a.position ? b : a));
    return { from_step_id: last.id };
  }

  return null;
}

/**
 * Inserting a condition block also seeds its two
 * default outcome paths — `when:'true'` key/name `"yes"`, `when:'false'`
 * key/name `"no"` — colored from `AUTOMATION_PATH_COLOR_PALETTE` in order,
 * so the condition card's outcome chips render immediately and the server's
 * `missing_true_path` rule is satisfied. The step config panel renames/recolors these; insertion
 * only ever seeds the pair once, at insertion time.
 */
export function seedConditionPaths(conditionStepId: string): AutomationPathOut[] {
  return [
    {
      id: newId(),
      condition_step_id: conditionStepId,
      outcome_key: "yes",
      name: "yes",
      color: AUTOMATION_PATH_COLOR_PALETTE[0],
      when: "true",
    },
    {
      id: newId(),
      condition_step_id: conditionStepId,
      outcome_key: "no",
      name: "no",
      color: AUTOMATION_PATH_COLOR_PALETTE[1],
      when: "false",
    },
  ];
}

// ---------------------------------------------------------------------------
// Write-blocked blocks in the picker.
// ---------------------------------------------------------------------------

/**
 * Read via an index-signature type (not a plain `{ x?: ... }` object
 * type) so passing a real `AutomationBlockOut` doesn't trip TypeScript's
 * weak-type excess-property check, and so a plain test fixture object
 * (not a full `AutomationBlockOut`) can still be passed to
 * `isPickerBlockWriteBlocked` directly.
 */
export interface PickerBlockWriteContext {
  [key: string]: unknown;
  blocked_write_tools?: unknown;
}

/**
 * Whether a picker row should render visible-but-disabled with the
 * "writes, automations can't write in this workspace" caption.
 *
 * `AutomationBlockOut.blocked_write_tools` (the employee-facing
 * `GET /api/automations/blocks` response field — `backend/schemas/
 * automations.py`; the older boolean `blocked_write_skill`
 * is gone) names the tools the read-only autonomy ceiling would block at
 * dispatch time — the block's skill's declared tools whose `mutating is not
 * False` — computed server-side per listed block by
 * `blocked_write_tools_by_listed_block`. Blocked iff the list is non-empty;
 * anything that is not an array reads as not blocked.
 */
export function isPickerBlockWriteBlocked(block: PickerBlockWriteContext): boolean {
  const tools = block.blocked_write_tools;
  // While the workspace lets automations write, the catalogue marks each write tool
  // `approval: "needs_approval"` - the block can be picked (its tools are approved per step). A
  // tool without `approval` is still blocked (writes switched off in the workspace).
  return (
    Array.isArray(tools) &&
    tools.length > 0 &&
    tools.some((t) => !(t as { approval?: unknown } | null)?.approval)
  );
}

/** A picker block that can write and is selectable - every write tool needs the
 * owner's approval on the step, so the row says so instead of disabling the block. */
export function isPickerBlockWriteNeedsApproval(block: PickerBlockWriteContext): boolean {
  const tools = block.blocked_write_tools;
  return Array.isArray(tools) && tools.length > 0 && !isPickerBlockWriteBlocked(block);
}

/**
 * Whether a saved step's run would reach a tool the read-only ceiling
 * blocks — `AutomationStepOut.blocked_write_tools` is
 * non-empty (the one preview field; the boolean
 * `blocked_write_skill` is gone).
 */
export function isStepWriteBlocked(step: { blocked_write_tools?: unknown[] | null }): boolean {
  return (step.blocked_write_tools?.length ?? 0) > 0;
}

// ---------------------------------------------------------------------------
// 422 error surfacing ("v1: an error panel listing
// messages, each prefixed with the offending step's card title when
// step_id maps" — full card-pinning is separate).
// ---------------------------------------------------------------------------

/**
 * Formats one `GraphValidationIssue` for the plain v1 error panel:
 * `"<card title>: <message>"` when `issue.step_id` names a step in the
 * draft (resolved to its block's `display_name`, falling back to
 * `"<role> step"` for a block missing from `blockById` — same fallback
 * `AutomationBoardStepCard` uses), else just `issue.message` (a
 * graph-wide issue, or one addressed by `edge`/`path_id` instead — pinning
 * those to a specific edge/outcome chip is also later polish).
 */
export function formatGraphIssueMessage(
  issue: Pick<GraphValidationIssue, "message" | "step_id">,
  steps: AutomationStepOut[],
  blockById: Map<string, AutomationBlockOut>,
  personalSkillNames?: ReadonlyMap<string, string>
): string {
  if (!issue.step_id) return issue.message;
  const step = steps.find((s) => s.id === issue.step_id);
  if (!step) return issue.message;
  const title =
    personalStepTitle(step, personalSkillNames) ??
    blockById.get(step.block_id)?.display_name ??
    `${step.role} step`;
  return `${title}: ${issue.message}`;
}

// ---------------------------------------------------------------------------
// the config panel header (SPEC): "STAGE · KIND" label.
// ---------------------------------------------------------------------------

/** "for_each" -> "FOR EACH", "condition" -> "CONDITION", etc. */
export function stepRoleLabel(role: string): string {
  return role.replace(/_/g, " ").toUpperCase();
}

// ---------------------------------------------------------------------------
// The 422 code -> field mapping table ("422
// wiring"). ONE table, tested — every other issue code stays unmapped and is
// left for the panel-level issues list (`AutomationGraphIssuesPanel`).
// Deliberately narrow: only codes that name a specific, always-rendered
// panel field are here — a code like `step_not_reachable` is real and
// step-scoped but has no single field to point at (it's a graph-shape
// problem), so it stays unmapped on purpose.
// ---------------------------------------------------------------------------

export const GRAPH_ISSUE_CODE_FIELD: Readonly<Record<string, string>> = {
  missing_condition_left_ref: "left_ref",
  invalid_condition_operator: "operator",
  missing_condition_right: "right",
  invalid_condition_regex: "right",
  missing_for_each_list_ref: "list_ref",
  invalid_item_cap: "item_cap",
  invalid_output_key_slug: "output_key",
  duplicate_output_key: "output_key",
  missing_output_key_fan_in_source: "output_key",
  missing_output_key_loop_sink: "output_key",
  reserved_output_key: "output_key",
};

/** The panel field key a `GraphValidationIssue.code` pins to, or `null` if it has none (stays in the panel list). */
export function mapGraphIssueCodeToField(code: string): string | null {
  return GRAPH_ISSUE_CODE_FIELD[code] ?? null;
}

// ---------------------------------------------------------------------------
// Which fields the config panel actually renders for a given step. Mirrors
// `AutomationStepConfigPanel`'s own rendering rules (the condition/for_each
// special cases, output_key visibility, and the generic schema-property
// fields) so `mapGraphIssueCodeToField`'s 422 pinning can check BEFORE
// removing an issue from the panel's top-level list: a mapped field the
// panel doesn't render for this step's role must keep the issue in that
// list rather than silently dropping it (the reproduced bug — a trigger's
// output_key issue vanished nowhere, because `mapGraphIssueCodeToField`
// said "pin it to the field" while the field itself wasn't rendered for
// that role).
// ---------------------------------------------------------------------------

/**
 * Roles whose config panel body has NO output_key field — EMPTY. Was `new Set(["delivery"])` on the
 * premise "a sink's output_key is never referenceable" — falsified by the
 * later surfaces: the fan-in editor has no role filter (a delivery can be
 * one of a fan-in target's >=2 live sources) and the container select
 * renders for delivery too (a delivery can be a loop body's co-sink
 * alongside another sink). Both trip the backend's real
 * `missing_output_key_fan_in_source`/`missing_output_key_loop_sink` rules
 * with no field in the panel to fix them — an unfixable 422. Nothing on the
 * backend rejects a delivery's `output_key`, so the fix is to stop hiding
 * it: every role shows the field now; `fieldIsRenderedForStep`'s declutter
 * guard (used below) remains the structural safety net keeping a mapped 422
 * from vanishing. Going forward: hide a field only on a validator-backed
 * impossibility, never on a shape assumption — this premise already died
 * once for triggers (the runner's root-key resolution) and once for delivery
 * (this note).
 */
const ROLES_WITHOUT_OUTPUT_KEY = new Set<string>();

const CONDITION_FIELDS: ReadonlySet<string> = new Set(["left_ref", "operator", "right"]);
const FOR_EACH_FIELDS: ReadonlySet<string> = new Set(["list_ref", "item_cap"]);

/** Minimal block shape this check needs — just the schema, same narrowing convention as `SubtitleBlockContext`. */
export interface FieldRenderContext {
  parameter_schema?: unknown;
}

/**
 * Whether the config panel renders `field` for a step of this `role` (and,
 * for the generic renderer, this `block`'s `parameter_schema`). The single
 * source of truth both `AutomationStepConfigPanel` and the 422 declutter
 * guard above key off, so the two can never drift apart.
 */
export function fieldIsRenderedForStep(
  field: string,
  role: string,
  block: FieldRenderContext | undefined
): boolean {
  if (field === "output_key") return !ROLES_WITHOUT_OUTPUT_KEY.has(role);
  if (role === "condition") return CONDITION_FIELDS.has(field);
  if (role === "for_each") return FOR_EACH_FIELDS.has(field);
  const properties = (
    block?.parameter_schema as { properties?: Record<string, unknown> } | undefined
  )?.properties;
  return properties ? field in properties : false;
}

// ---------------------------------------------------------------------------
// output_key slugify-as-you-type (SPEC, item 2). Mirrors
// the DB CHECK `ck_automation_steps_output_key_slug` (migration 0077,
// `[A-Za-z0-9_]+`) and the reserved-root rule
// (`backend/automations/variables.py` RESERVED_ROOTS) so the user can never
// type their way into the raw 422 `invalid_output_key_slug`/
// `reserved_output_key`.
// ---------------------------------------------------------------------------

/** Mirrors `backend/automations/variables.py`'s `RESERVED_ROOTS` (kept in sync by hand, same convention as this module's other backend mirrors). */
export const AUTOMATION_RESERVED_OUTPUT_KEYS: ReadonlySet<string> = new Set(["trigger", "each"]);

/**
 * Sanitizes free-typed text into a valid `output_key` candidate as the user
 * types: runs/whitespace/hyphens collapse to a single underscore, then
 * anything still outside `[A-Za-z0-9_]` is dropped. Never produces a string
 * that could fail the DB's grammar CHECK — the reserved-name check is
 * separate (`outputKeyError` below), since a reserved name IS valid grammar.
 */
export function slugifyOutputKey(raw: string): string {
  return raw.replace(/[\s-]+/g, "_").replace(/[^A-Za-z0-9_]/g, "");
}

/**
 * The inline message to show under the output_key field, or `null` when the
 * (already-slugified) value is fine. An empty string is always valid — it
 * means "this step doesn't publish a variable" (`AutomationStepOut.output_key
 * = null`).
 */
export function outputKeyError(key: string): string | null {
  if (key === "") return null;
  if (AUTOMATION_RESERVED_OUTPUT_KEYS.has(key)) {
    return `"${key}" is reserved and can't be used as an output key.`;
  }
  return null;
}

// ---------------------------------------------------------------------------
// reference hints (SPEC). TS mirror of
// `backend/automations/variables.py::available_roots` — same algorithm
// (reserved "trigger" always available; "each" iff inside a for_each
// container chain; a step's `output_key` iff it's a transitive ancestor over
// `edges`), extended to return every KNOWN root in the automation (not just
// the available ones) so the panel can render the unavailable ones
// shown-but-disabled (the "teaches ordering" pillar — the server's own rule,
// reused here client-side).
// ---------------------------------------------------------------------------

export interface ReferenceRoot {
  /** The bare root token — insert as `{token}`. */
  token: string;
  available: boolean;
}

export interface AvailableRootsInput {
  steps: AutomationStepOut[];
  edges: AutomationEdgeOut[];
  targetStepId: string;
}

/**
 * Every root referenceable-in-principle from `targetStepId`'s automation,
 * each flagged `available` per the server's reference rule. `"trigger"` is always first and
 * always available. `"each"` is included only when at least one `for_each`
 * step exists anywhere in the automation (nothing to teach about otherwise),
 * available iff `targetStepId` is nested inside one. Every other step's
 * non-null `output_key` (excluding the target's own) follows, sorted for a
 * stable chip order, available iff that step is a transitive ancestor of
 * the target over `edges`.
 */
export function computeAvailableRoots({
  steps,
  edges,
  targetStepId,
}: AvailableRootsInput): ReferenceRoot[] {
  const stepsById = new Map(steps.map((s) => [s.id, s]));
  const target = stepsById.get(targetStepId);

  // "each": walk the container_step_id chain looking for an enclosing
  // for_each (mirrors the backend's cycle-safe walk).
  let eachAvailable = false;
  const visitedContainers = new Set<string>();
  let current = target?.container_step_id ?? null;
  while (current && !visitedContainers.has(current)) {
    visitedContainers.add(current);
    const container = stepsById.get(current);
    if (!container) break;
    if (container.role === "for_each") eachAvailable = true;
    current = container.container_step_id ?? null;
  }

  // Ancestors: BFS backward over edges from targetStepId.
  const predecessors = new Map<string, Set<string>>();
  for (const e of edges) {
    if (!predecessors.has(e.to_step_id)) predecessors.set(e.to_step_id, new Set());
    predecessors.get(e.to_step_id)?.add(e.from_step_id);
  }
  const ancestors = new Set<string>();
  const stack: string[] = [targetStepId];
  const seen = new Set<string>([targetStepId]);
  while (stack.length > 0) {
    const node = stack.pop() as string;
    for (const pred of predecessors.get(node) ?? []) {
      if (!seen.has(pred)) {
        seen.add(pred);
        ancestors.add(pred);
        stack.push(pred);
      }
    }
  }
  const availableOutputKeys = new Set<string>();
  for (const ancestorId of ancestors) {
    const ancestor = stepsById.get(ancestorId);
    if (ancestor?.output_key) availableOutputKeys.add(ancestor.output_key);
  }

  const allOutputKeys = new Set<string>();
  for (const s of steps) {
    if (s.id !== targetStepId && s.output_key) allOutputKeys.add(s.output_key);
  }

  const roots: ReferenceRoot[] = [{ token: "trigger", available: true }];
  if (steps.some((s) => s.role === "for_each")) {
    roots.push({ token: "each", available: eachAvailable });
  }
  for (const key of [...allOutputKeys].sort()) {
    roots.push({ token: key, available: availableOutputKeys.has(key) });
  }
  return roots;
}

// ---------------------------------------------------------------------------
// Cursor-position token insertion ("chips that
// insert the token on click"). Pure so the insertion math is unit-testable
// without a real DOM selection.
// ---------------------------------------------------------------------------

/**
 * Inserts `{token}` into `value` at the given selection (or appends to the
 * end when there's no known selection — e.g. the field was never focused).
 * Any selected text between `selectionStart`/`selectionEnd` is replaced.
 */
export function insertTokenAtCursor(
  value: string,
  selectionStart: number | null | undefined,
  selectionEnd: number | null | undefined,
  token: string
): { value: string; cursor: number } {
  const insertion = `{${token}}`;
  const start = Math.max(0, Math.min(selectionStart ?? value.length, value.length));
  const end = Math.max(start, Math.min(selectionEnd ?? start, value.length));
  const newValue = value.slice(0, start) + insertion + value.slice(end);
  return { value: newValue, cursor: start + insertion.length };
}

// ---------------------------------------------------------------------------
// wiring + structural ops (SPEC). Pure graph-surgery
// functions only — `useAutomationDraft` calls these to mutate the draft;
// components never compute wiring themselves (same discipline as the
// insertion logic above).
// ---------------------------------------------------------------------------

/** The plain {steps, edges, paths} shape every graph-surgery function
 * reads/returns — structurally identical to `useAutomationDraft`'s own
 * `DraftGraph` (kept as a separate type here so this module has no
 * dependency on the hook file; any object with these three arrays is
 * accepted). */
export interface GraphSlice {
  steps: AutomationStepOut[];
  edges: AutomationEdgeOut[];
  paths: AutomationPathOut[];
}

/**
 * Every step id `targetStepId` could legitimately receive a new plain
 * fan-in edge FROM: not the target itself, not a
 * DESCENDANT of the target (a candidate already reachable FROM the target
 * would create a cycle if wired back to it), and the loop-boundary rule —
 * mirrored EXACTLY from the backend's `edge_crosses_loop_boundary` check
 * (`backend/automations/graph_validation.py`, deliberately asymmetric):
 * valid iff the candidate and target share the same `container_step_id`
 * (both top-level, or both in the same loop body), OR the target is inside
 * a loop body and the candidate IS that loop's own step (loop -> its own
 * body — the one cross-boundary edge the engine tolerates). A body member
 * can never fan out directly to a step outside its own body, and a
 * top-level step can never fan directly into a body member (only the loop
 * node's own edge may).
 *
 * Returns `false` for `targetStepId` itself and for every excluded
 * candidate; `true` for every eligible one. A `targetStepId` absent from
 * `steps` yields an empty map (nothing to evaluate against).
 */
export function computeFanInEligibility(
  steps: AutomationStepOut[],
  edges: AutomationEdgeOut[],
  targetStepId: string
): Map<string, boolean> {
  const result = new Map<string, boolean>();
  const stepsById = new Map(steps.map((s) => [s.id, s]));
  const target = stepsById.get(targetStepId);
  if (!target) return result;

  const outgoing = new Map<string, string[]>();
  for (const e of edges) {
    if (!outgoing.has(e.from_step_id)) outgoing.set(e.from_step_id, []);
    outgoing.get(e.from_step_id)?.push(e.to_step_id);
  }
  // Descendants of the target (forward reachability) — a candidate in this
  // set would close a cycle if wired as a new upstream source of the target.
  const descendants = new Set<string>();
  const stack = [...(outgoing.get(targetStepId) ?? [])];
  while (stack.length > 0) {
    const id = stack.pop() as string;
    if (descendants.has(id)) continue;
    descendants.add(id);
    for (const next of outgoing.get(id) ?? []) stack.push(next);
  }

  const targetContainer = target.container_step_id ?? null;
  for (const s of steps) {
    if (s.id === targetStepId) {
      result.set(s.id, false);
      continue;
    }
    if (descendants.has(s.id)) {
      result.set(s.id, false);
      continue;
    }
    const sameContainer = (s.container_step_id ?? null) === targetContainer;
    const isLoopIntoOwnBody = targetContainer !== null && s.id === targetContainer;
    result.set(s.id, sameContainer || isLoopIntoOwnBody);
  }
  return result;
}

/**
 * Every step transitively contained by `containerId` — direct body members
 * AND their own nested bodies, walked to any depth. The composer itself never authors nesting today
 * (the container select still excludes `for_each` — the "no nesting" rule), so
 * a direct-members-only count is exact for composer-built graphs — but an
 * API-authored graph can nest, and counting only `container_step_id ===
 * containerId` would then undercount the loop-delete confirm's stated body
 * count against the true membership.
 */
export function countContainedSteps(steps: AutomationStepOut[], containerId: string): number {
  const childrenByParent = new Map<string, string[]>();
  for (const s of steps) {
    if (s.container_step_id) {
      if (!childrenByParent.has(s.container_step_id)) childrenByParent.set(s.container_step_id, []);
      childrenByParent.get(s.container_step_id)?.push(s.id);
    }
  }
  let count = 0;
  const seen = new Set<string>();
  const stack = [...(childrenByParent.get(containerId) ?? [])];
  while (stack.length > 0) {
    const id = stack.pop() as string;
    if (seen.has(id)) continue;
    seen.add(id);
    count += 1;
    for (const child of childrenByParent.get(id) ?? []) stack.push(child);
  }
  return count;
}

/**
 * Every step reachable from some trigger, mirroring the backend validator's
 * `_compute_reachable` (`backend/automations/graph_validation.py`) exactly:
 * plain forward-edge BFS from every trigger-role step, THEN extended so a
 * `for_each` body step inherits its (transitively) reachable container's
 * reachability — a body step has no edge connecting it to anything outside
 * its own loop, so plain edge-reachability alone would flag every
 * legitimate loop body as unreachable.
 */
function computeReachableStepIds(
  steps: AutomationStepOut[],
  edges: AutomationEdgeOut[]
): Set<string> {
  const stepsById = new Map(steps.map((s) => [s.id, s]));
  const outgoing = new Map<string, string[]>();
  for (const e of edges) {
    if (!stepsById.has(e.from_step_id) || !stepsById.has(e.to_step_id)) continue;
    if (!outgoing.has(e.from_step_id)) outgoing.set(e.from_step_id, []);
    outgoing.get(e.from_step_id)?.push(e.to_step_id);
  }

  const reachable = new Set<string>(steps.filter((s) => s.role === "trigger").map((s) => s.id));
  const stack = [...reachable];
  while (stack.length > 0) {
    const id = stack.pop() as string;
    for (const next of outgoing.get(id) ?? []) {
      if (!reachable.has(next)) {
        reachable.add(next);
        stack.push(next);
      }
    }
  }

  let changed = true;
  while (changed) {
    changed = false;
    for (const s of steps) {
      if (reachable.has(s.id)) continue;
      let current = s.container_step_id ?? null;
      const visited = new Set<string>();
      while (current && !visited.has(current)) {
        visited.add(current);
        const container = stepsById.get(current);
        if (!container) break;
        if (reachable.has(current) && container.role === "for_each") {
          reachable.add(s.id);
          changed = true;
          break;
        }
        current = container.container_step_id ?? null;
      }
    }
  }
  return reachable;
}

export interface DraftFlags {
  /** Non-trigger step ids with no live inbound path from any trigger. */
  unreachableStepIds: ReadonlySet<string>;
}

/**
 * The draft-validation pass (a step's problems are
 * flagged on the Board via the draft-validation state) — a
 * lightweight, CLIENT-SIDE-ONLY structural check, deliberately narrow (NOT
 * a validator fork): it exists
 * solely to surface, before Save, the unspliceable orphans the
 * splice-on-delete can leave behind and the dangling targets a last-
 * inbound-edge removal can create. Everything else (condition/for_each
 * shape, output_key rules, reference resolution, …) stays exclusively
 * the server's job at save time.
 */
export function computeDraftFlags({
  steps,
  edges,
}: Pick<GraphSlice, "steps" | "edges">): DraftFlags {
  const reachable = computeReachableStepIds(steps, edges);
  const unreachableStepIds = new Set<string>();
  for (const s of steps) {
    if (s.role !== "trigger" && !reachable.has(s.id)) unreachableStepIds.add(s.id);
  }
  return { unreachableStepIds };
}

/** A stable "does this edge already exist" key — (from, to, outcome_key). */
function edgeKey(
  e: Pick<AutomationEdgeOut, "from_step_id" | "to_step_id" | "outcome_key">
): string {
  return `${e.from_step_id}:${e.to_step_id}:${e.outcome_key ?? ""}`;
}

/**
 * Rejoins `upstream` edges (into the deleted step) to `downstream` edges
 * (out of the deleted step) as a cross product, one new edge per (upstream,
 * downstream) pair — the splice step. The new edge ALWAYS carries the
 * upstream edge's own `outcome_key`:
 * that label belongs to whatever produced the upstream edge (an ancestor
 * condition, if any) — never to the step being deleted, whose own outgoing
 * label is simply never read here (only `downstream`'s `to_step_id` is
 * used, never its `outcome_key`). This is what makes a deleted condition's
 * OWN yes/no branching collapse to always-run (nothing ever copies
 * `downstream`'s label forward) while an UNRELATED ancestor's label riding
 * in on `upstream` survives the splice intact (`D→C[yes]`, `C→X` deleting
 * C now correctly splices to `D→X[yes]`, not `D→X[null]` — the earlier
 * `preserveLabel: false` arm for a deleted condition wrongly zeroed the
 * upstream edge's label too, silently widening D's gate). Self-loops (an
 * upstream source that is also a downstream target) and exact duplicates of
 * `existing` (the server's `duplicate_edge` rule) are both skipped, never
 * produced.
 */
function spliceEdgePairs(
  upstream: AutomationEdgeOut[],
  downstream: AutomationEdgeOut[],
  existing: AutomationEdgeOut[]
): AutomationEdgeOut[] {
  const seen = new Set(existing.map(edgeKey));
  const result: AutomationEdgeOut[] = [];
  for (const u of upstream) {
    for (const d of downstream) {
      if (u.from_step_id === d.to_step_id) continue; // would self-loop
      const candidate = {
        from_step_id: u.from_step_id,
        to_step_id: d.to_step_id,
        outcome_key: u.outcome_key ?? null,
      };
      const key = edgeKey(candidate);
      if (seen.has(key)) continue;
      seen.add(key);
      result.push({ id: newId(), ...candidate });
    }
  }
  return result;
}

/**
 * Splice-on-delete — the pure graph surgery
 * behind `useAutomationDraft.deleteStep`. Returns a NEW `GraphSlice` with
 * `stepId` (and, for a `for_each`, its whole body) removed; a `stepId`
 * absent from `draft.steps` returns `draft` unchanged.
 *
 * - **plain step** (trigger/action/delivery): its upstream edges are
 *   rejoined to its downstream targets, PRESERVING each upstream edge's
 *   `outcome_key` through the splice (a labelled branch that fed this step
 *   keeps its label on the rejoined edge) — deduped against the exact-edge
 *   rule.
 * - **condition**: its own path rows die with it; its upstream edges are
 *   rejoined to its downstream targets, still preserving each upstream
 *   edge's OWN `outcome_key` (see
 *   `spliceEdgePairs`'s docstring for why this is the correct rule even for
 *   a condition: the condition's own yes/no branching is never copied
 *   forward regardless, because only the upstream edge's label is ever
 *   read). The condition's own branches collapse to always-run from ITS
 *   downstream targets' perspective; an unrelated ANCESTOR condition's
 *   label riding in on an upstream edge survives intact.
 * - **for_each**: every step whose `container_step_id === stepId` (its
 *   body) is removed together with it, along with every edge
 *   with either endpoint in that combined set; the loop's own upstream
 *   edges (excluding any sourced from a body member about to be removed —
 *   defensive: only reachable from an already-boundary-invalid
 *   draft) are then rejoined to its (non-body) downstream targets exactly
 *   like a plain step, preserving labels.
 *
 * Orphans the splice can't prevent (e.g. a deleted branch's exclusively-
 * reachable subtree, once its only inbound edge collapses to nothing) are
 * left as-is — `computeDraftFlags` surfaces them; this function never
 * auto-reassigns.
 */
export function spliceStepDeletion(draft: GraphSlice, stepId: string): GraphSlice {
  const step = draft.steps.find((s) => s.id === stepId);
  if (!step) return draft;

  if (step.role === "for_each") {
    const bodyIds = new Set(
      draft.steps.filter((s) => s.container_step_id === stepId).map((s) => s.id)
    );
    const idsToRemove = new Set<string>([stepId, ...bodyIds]);
    // Excludes a body member as an upstream source (defensive): an edge from a body step back
    // into the loop node is itself already boundary-invalid (the server rejects
    // `body → loop`), but without this filter it would still be accepted
    // here as a splice source whose OWN step is simultaneously being
    // deleted — producing a new edge sourced from a step id that no longer
    // exists in the returned draft (a dangling edge).
    const upstream = draft.edges.filter(
      (e) => e.to_step_id === stepId && !idsToRemove.has(e.from_step_id)
    );
    const downstream = draft.edges.filter(
      (e) => e.from_step_id === stepId && !idsToRemove.has(e.to_step_id)
    );
    const remainingEdges = draft.edges.filter(
      (e) => !idsToRemove.has(e.from_step_id) && !idsToRemove.has(e.to_step_id)
    );
    const newEdges = spliceEdgePairs(upstream, downstream, remainingEdges);
    return {
      steps: draft.steps.filter((s) => !idsToRemove.has(s.id)),
      edges: [...remainingEdges, ...newEdges],
      paths: draft.paths.filter((p) => !idsToRemove.has(p.condition_step_id)),
    };
  }

  const upstream = draft.edges.filter((e) => e.to_step_id === stepId);
  const downstream = draft.edges.filter((e) => e.from_step_id === stepId);
  const remainingEdges = draft.edges.filter(
    (e) => e.from_step_id !== stepId && e.to_step_id !== stepId
  );
  const newEdges = spliceEdgePairs(upstream, downstream, remainingEdges);
  return {
    steps: draft.steps.filter((s) => s.id !== stepId),
    edges: [...remainingEdges, ...newEdges],
    paths:
      step.role === "condition"
        ? draft.paths.filter((p) => p.condition_step_id !== stepId)
        : draft.paths,
  };
}

/**
 * Groups a condition step's own outgoing edges into the three branch-editor
 * rows: `yes` (edges whose `outcome_key`
 * matches the `when='true'` path), `no` (matches `when='false'`, when that
 * path exists), `always` (everything else — a plain edge, or one whose
 * `outcome_key` doesn't resolve to either path row).
 */
export interface ConditionBranchRows {
  yes: AutomationEdgeOut[];
  no: AutomationEdgeOut[];
  always: AutomationEdgeOut[];
}

export function computeBranchRows(
  conditionStepId: string,
  edges: AutomationEdgeOut[],
  paths: AutomationPathOut[]
): ConditionBranchRows {
  const outgoing = edges.filter((e) => e.from_step_id === conditionStepId);
  const yesPath = paths.find((p) => p.condition_step_id === conditionStepId && p.when === "true");
  const noPath = paths.find((p) => p.condition_step_id === conditionStepId && p.when === "false");
  const rows: ConditionBranchRows = { yes: [], no: [], always: [] };
  for (const e of outgoing) {
    if (yesPath && e.outcome_key === yesPath.outcome_key) rows.yes.push(e);
    else if (noPath && e.outcome_key === noPath.outcome_key) rows.no.push(e);
    else rows.always.push(e);
  }
  return rows;
}

/**
 * Restores a condition's `when='false'` path ("add an outcome" reduces to restoring the false branch) with the
 * same name/color rules `seedConditionPaths` uses for a brand new
 * condition: name "no", colored from `AUTOMATION_PATH_COLOR_PALETTE` by
 * this path's position within the condition's OWN existing path list (the
 * same rule the server's own auto-assign walks) — so restoring immediately after
 * removal reproduces the exact same color a fresh two-path condition would
 * get.
 *
 * `outcome_key` defaults to `"no"` but is suffixed (`"no_2"`, `"no_3"`, …)
 * when that key is already taken on THIS condition — `automation_paths.outcome_key` is free text and
 * the composer isn't its only writer, so a surviving `when='true'` path
 * could in principle already own `"no"` (server-authored data, or a rename
 * that happens to collide); shipping the collision would 422 with
 * `duplicate_path_outcome_key` at save and misfile every "no"-labelled edge
 * under the branch editor's "yes" row (`computeBranchRows` matches the true
 * path first). Cheap defensive guard — not reachable with today's
 * composer-only data, where every path is seeded yes/no.
 */
export function buildFalsePath(
  conditionStepId: string,
  existingPaths: AutomationPathOut[]
): AutomationPathOut {
  const ownPaths = existingPaths.filter((p) => p.condition_step_id === conditionStepId);
  const indexInCondition = ownPaths.length;
  const takenKeys = new Set(ownPaths.map((p) => p.outcome_key));
  let outcomeKey = "no";
  let suffix = 2;
  while (takenKeys.has(outcomeKey)) {
    outcomeKey = `no_${suffix}`;
    suffix += 1;
  }
  return {
    id: newId(),
    condition_step_id: conditionStepId,
    outcome_key: outcomeKey,
    name: "no",
    color: AUTOMATION_PATH_COLOR_PALETTE[indexInCondition % AUTOMATION_PATH_COLOR_PALETTE.length],
    when: "false",
  };
}

// ---------------------------------------------------------------------------
// Canvas: the superseded
// bespoke Canvas inspector's "FEEDS INTO" list, folded into the SHARED step
// config panel so it renders identically over both the Board and the Canvas
// (the panel is view-agnostic by construction — see
// `AutomationStepConfigPanel`'s own docstring).
// ---------------------------------------------------------------------------

export interface FeedsIntoTarget {
  id: string;
  /** The target step's display title — the same `block.display_name` fallback rule every other card/panel surface uses. Disambiguated with the target's own `output_key` (or role, when it has none) when two rows would otherwise share the same title — see this function's docstring. */
  title: string;
}

/**
 * The step's own downstream targets, straight from the draft's edges (epic
 * "FEEDS INTO (the step's downstream targets from the draft
 * edges)"). One row per distinct outgoing edge target, in edge-array order
 * (not sorted — the draft's own edge order is stable enough for a short
 * read-only list); a target id missing from `draftSteps` (defensive — an
 * edge referencing a step outside this change) is skipped rather than
 * guessed at.
 *
 * Rows sharing the same block are common — the handoff's own FEEDS INTO
 * example fans a step out to two deliveries of the same kind — so a row
 * whose title collides with another row's is suffixed with the target's own
 * `output_key` when it has one, else its `role`:
 * "Post to AP thread" alone reads as one downstream step
 * twice when there are genuinely two.
 */
export function computeFeedsInto(
  stepId: string,
  draftSteps: AutomationStepOut[],
  draftEdges: AutomationEdgeOut[],
  blockById: Map<string, AutomationBlockOut>,
  personalSkillNames?: ReadonlyMap<string, string>
): FeedsIntoTarget[] {
  const stepsById = new Map(draftSteps.map((s) => [s.id, s]));
  const seen = new Set<string>();
  const collected: { id: string; title: string; outputKey: string | null; role: string }[] = [];
  for (const e of draftEdges) {
    if (e.from_step_id !== stepId) continue;
    if (seen.has(e.to_step_id)) continue;
    const target = stepsById.get(e.to_step_id);
    if (!target) continue;
    seen.add(e.to_step_id);
    const title = stepTitle(target, blockById, personalSkillNames);
    collected.push({
      id: target.id,
      title,
      outputKey: target.output_key ?? null,
      role: target.role,
    });
  }

  const titleCounts = new Map<string, number>();
  for (const c of collected) titleCounts.set(c.title, (titleCounts.get(c.title) ?? 0) + 1);

  return collected.map((c) => {
    if ((titleCounts.get(c.title) ?? 0) <= 1) return { id: c.id, title: c.title };
    const suffix = c.outputKey ?? c.role;
    return { id: c.id, title: `${c.title} · ${suffix}` };
  });
}

// ---------------------------------------------------------------------------
// Own automations bound to a persona, personal-skill steps.
// ---------------------------------------------------------------------------

/** The text of a personal-skill step whose skill was deleted. */
export const PERSONAL_SKILL_DELETED_MESSAGE =
  "This skill was deleted. Replace or remove this step.";

/**
 * Validate-endpoint codes that describe a STORED step's standing problem
 * with no save behind them (a step whose skill the persona
 * stopped offering shows the composer's issue marker). `personal_skill_
 * deleted` is derived locally from the step instead.
 */
export const STANDING_STEP_ISSUE_CODES: ReadonlySet<string> = new Set([
  "skill_not_offered_by_persona",
  "personal_skill_not_found",
  "personal_skill_not_allowed",
]);

/** A step that runs one of the owner's personal skills, live or deleted. */
export function isPersonalSkillStep(step: {
  personal_skill_id?: string | null;
  personal_skill_deleted?: boolean;
}): boolean {
  return Boolean(step.personal_skill_id) || Boolean(step.personal_skill_deleted);
}

/**
 * The one title rule for a step in any list (container select, branch
 * chips, fan-in, feeds-into): a personal-skill step reads as its skill (or
 * "Deleted skill"), every other step as its block's name.
 */
export function stepTitle(
  step: {
    role: string;
    block_id: string;
    personal_skill_id?: string | null;
    personal_skill_deleted?: boolean;
  },
  blockById: Map<string, AutomationBlockOut>,
  names?: ReadonlyMap<string, string>
): string {
  return (
    personalStepTitle(step, names) ??
    blockById.get(step.block_id)?.display_name ??
    `${step.role} step`
  );
}

/**
 * A personal-skill step's card/panel title: the skill's own name (the step
 * shares the ONE generic block with every other personal step), or a plain
 * label once the skill is gone. `null` for every other step — the caller
 * falls back to the block's name.
 */
export function personalStepTitle(
  step: { personal_skill_id?: string | null; personal_skill_deleted?: boolean },
  names: ReadonlyMap<string, string> | undefined
): string | null {
  if (step.personal_skill_deleted) return "Deleted skill";
  if (!step.personal_skill_id) return null;
  return names?.get(step.personal_skill_id) ?? "Your skill";
}

/**
 * A personal skill option as the generic block a personal-skill step points
 * at: the id is the BLOCK's (what the step stores as
 * `block_id`), the name and description are the skill's. One definition for
 * the picker row and the composer's step insertion.
 */
export function personalSkillAsBlock(option: {
  skill_id: string;
  block_id: string;
  display_name: string;
  description?: string | null;
  parameter_schema?: Record<string, unknown>;
}): AutomationBlockOut {
  return {
    id: option.block_id,
    kind: "action",
    subtype: "personal_skill",
    display_name: option.display_name,
    description: option.description ?? null,
    parameter_schema: option.parameter_schema ?? PERSONAL_SKILL_DEFAULT_SCHEMA,
  };
}

/** The generic block's params schema — a required prompt — when no option carries one. */
export const PERSONAL_SKILL_DEFAULT_SCHEMA: Record<string, unknown> = {
  type: "object",
  properties: { prompt: { type: "string", title: "Prompt" } },
  required: ["prompt"],
};
