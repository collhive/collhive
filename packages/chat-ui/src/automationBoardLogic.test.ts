/**
 * Unit tests for the Board's pure logic. No React, no
 * mocks — every function here takes plain data and returns plain data.
 */
import type {
  AutomationBlockOut,
  AutomationEdgeOut,
  AutomationPathOut,
  AutomationStepOut,
} from "@collhive/types";
import { describe, expect, it } from "vitest";
import {
  AUTOMATION_PATH_COLOR_PALETTE,
  buildColumnCountLabel,
  buildFalsePath,
  computeAvailableRoots,
  computeBranchRows,
  computeDraftFlags,
  computeFanInEligibility,
  computeFeedsInto,
  computeInsertionEdge,
  computeLoopCap,
  computeNextPosition,
  computePathMembership,
  countContainedSteps,
  deriveBoardColumn,
  deriveCardSubtitle,
  fieldIsRenderedForStep,
  formatGraphIssueMessage,
  GRAPH_ISSUE_CODE_FIELD,
  groupBlocksByColumn,
  hasNoBranches,
  insertTokenAtCursor,
  isPickerBlockWriteBlocked,
  isPickerBlockWriteNeedsApproval,
  mapGraphIssueCodeToField,
  outputKeyError,
  resolvePathTone,
  seedConditionPaths,
  slugifyOutputKey,
  spliceStepDeletion,
  stepRoleLabel,
} from "./automationBoardLogic";

function step(
  overrides: Partial<AutomationStepOut> & { id: string; role: string }
): AutomationStepOut {
  return {
    block_id: "block-x",
    position: 0,
    params: {},
    ...overrides,
  } as AutomationStepOut;
}

function edge(
  from: string,
  to: string,
  outcomeKey: string | null = null,
  id?: string
): AutomationEdgeOut {
  return {
    id: id ?? `${from}->${to}:${outcomeKey ?? "plain"}`,
    from_step_id: from,
    to_step_id: to,
    outcome_key: outcomeKey,
  };
}

function path(
  id: string,
  conditionStepId: string,
  outcomeKey: string,
  name: string,
  color: string,
  when: string = "true"
): AutomationPathOut {
  return { id, condition_step_id: conditionStepId, outcome_key: outcomeKey, name, color, when };
}

describe("deriveBoardColumn", () => {
  it("maps trigger -> when, condition/for_each -> check, action -> do, delivery -> send", () => {
    expect(deriveBoardColumn("trigger")).toBe("when");
    expect(deriveBoardColumn("condition")).toBe("check");
    expect(deriveBoardColumn("for_each")).toBe("check");
    expect(deriveBoardColumn("action")).toBe("do");
    expect(deriveBoardColumn("delivery")).toBe("send");
  });

  it("returns null for an unrecognised role", () => {
    expect(deriveBoardColumn("bogus")).toBeNull();
  });
});

function block(id: string, kind: string): AutomationBlockOut {
  return { id, kind, subtype: "x", display_name: id } as AutomationBlockOut;
}

// `useAutomationBlockCatalog`'s shared-fetch
// counterpart to `deriveBoardColumn` above, one bucket per kind.
describe("groupBlocksByColumn", () => {
  it("buckets a flat block list into the four stage columns by kind", () => {
    const result = groupBlocksByColumn([
      block("trigger-1", "trigger"),
      block("cond-1", "condition"),
      block("loop-1", "for_each"),
      block("action-1", "action"),
      block("delivery-1", "delivery"),
    ]);
    expect(result.when.map((b) => b.id)).toEqual(["trigger-1"]);
    expect(result.check.map((b) => b.id)).toEqual(["cond-1", "loop-1"]);
    expect(result.do.map((b) => b.id)).toEqual(["action-1"]);
    expect(result.send.map((b) => b.id)).toEqual(["delivery-1"]);
  });

  it("drops a block whose kind maps to no column, and returns empty arrays for an empty input", () => {
    expect(groupBlocksByColumn([block("bogus-1", "bogus")])).toEqual({
      when: [],
      check: [],
      do: [],
      send: [],
    });
    expect(groupBlocksByColumn([])).toEqual({ when: [], check: [], do: [], send: [] });
  });

  it("preserves input order within a column", () => {
    const result = groupBlocksByColumn([block("a", "action"), block("b", "action")]);
    expect(result.do.map((b) => b.id)).toEqual(["a", "b"]);
  });
});

describe("computeLoopCap (min(user item_cap ?? default, hard_ceiling))", () => {
  it("falls back to the engine defaults (10 / 100) when nothing is supplied", () => {
    expect(computeLoopCap(undefined)).toBe(10);
  });

  it("uses the user-supplied item_cap when under the ceiling", () => {
    expect(computeLoopCap(25)).toBe(25);
  });

  it("clamps a user item_cap that exceeds the (default) hard ceiling", () => {
    expect(computeLoopCap(500)).toBe(100);
  });

  it("uses the block's default_item_cap when no user item_cap is given", () => {
    expect(computeLoopCap(undefined, 40)).toBe(40);
  });

  it("clamps to a custom hard_ceiling when supplied", () => {
    expect(computeLoopCap(80, 40, 50)).toBe(50);
  });

  it("ignores malformed input (non-integer, zero, negative, non-numeric, NaN, Infinity) and falls back", () => {
    expect(computeLoopCap(0)).toBe(10);
    expect(computeLoopCap(-5)).toBe(10);
    expect(computeLoopCap(7.9)).toBe(10);
    expect(computeLoopCap(Number.NaN)).toBe(10);
    expect(computeLoopCap(Number.POSITIVE_INFINITY)).toBe(10);
    expect(computeLoopCap("bogus")).toBe(10);
    expect(computeLoopCap(undefined, "bogus", "bogus")).toBe(10);
  });

  // Coercion parity with the engine's `_try_coerce_positive_int` — a numeric STRING and a clean
  // integral
  // float are both accepted, exactly like the engine.
  it("accepts a numeric string item_cap, matching the engine's own coercion", () => {
    expect(computeLoopCap("7")).toBe(7);
    expect(computeLoopCap("7", "40", "50")).toBe(7);
  });

  it("accepts a clean integral float (7.0), matching the engine's own coercion", () => {
    expect(computeLoopCap(7.0)).toBe(7);
  });
});

describe("computePathMembership — the pinned traversal rule", () => {
  it("assigns no path to any step in a linear chain with zero branch edges", () => {
    const steps = [
      step({ id: "t", role: "trigger" }),
      step({ id: "a", role: "action" }),
      step({ id: "d", role: "delivery" }),
    ];
    const edges = [edge("t", "a"), edge("a", "d")];
    const result = computePathMembership({ steps, edges, paths: [] });
    expect(result.get("t")).toBeNull();
    expect(result.get("a")).toBeNull();
    expect(result.get("d")).toBeNull();
  });

  it("assigns the correct single path to each branch's downstream card", () => {
    const yes = path("path-yes", "c", "yes", "Overdue", "#d9b878");
    const no = path("path-no", "c", "no", "All clear", "#5f8fa8");
    const steps = [
      step({ id: "t", role: "trigger" }),
      step({ id: "c", role: "condition" }),
      step({ id: "a1", role: "action" }),
      step({ id: "a2", role: "action" }),
    ];
    const edges = [edge("t", "c"), edge("c", "a1", "yes"), edge("c", "a2", "no")];
    const result = computePathMembership({ steps, edges, paths: [yes, no] });
    expect(result.get("t")).toBeNull();
    expect(result.get("c")).toBeNull(); // pre-branch — the condition step itself carries no path
    expect(result.get("a1")?.id).toBe("path-yes");
    expect(result.get("a2")?.id).toBe("path-no");
  });

  it("propagates a path across multiple plain edges downstream of a branch (parallel siblings)", () => {
    const yes = path("path-yes", "c", "yes", "Overdue", "#d9b878");
    const steps = [
      step({ id: "c", role: "condition" }),
      step({ id: "a1", role: "action" }),
      step({ id: "a2", role: "action" }), // a second action fed off the SAME branch edge target chain
    ];
    // c -yes-> a1 -> a2 (a2 is downstream of a1, still on the same path)
    const edges = [edge("c", "a1", "yes"), edge("a1", "a2")];
    const result = computePathMembership({ steps, edges, paths: [yes] });
    expect(result.get("a1")?.id).toBe("path-yes");
    expect(result.get("a2")?.id).toBe("path-yes");
  });

  it("a fan-in join fed by BOTH branches gets no border (the key case)", () => {
    // t -> c -yes-> a1 -> d
    //        -no--> a2 -> d
    // d has two incoming (plain) edges whose sources carry DIFFERENT
    // paths — "every route" does not agree, so d's membership is null.
    const yes = path("path-yes", "c", "yes", "Overdue", "#d9b878");
    const no = path("path-no", "c", "no", "All clear", "#5f8fa8");
    const steps = [
      step({ id: "t", role: "trigger" }),
      step({ id: "c", role: "condition" }),
      step({ id: "a1", role: "action" }),
      step({ id: "a2", role: "action" }),
      step({ id: "d", role: "delivery" }),
    ];
    const edges = [
      edge("t", "c"),
      edge("c", "a1", "yes"),
      edge("c", "a2", "no"),
      edge("a1", "d"),
      edge("a2", "d"),
    ];
    const result = computePathMembership({ steps, edges, paths: [yes, no] });
    expect(result.get("a1")?.id).toBe("path-yes");
    expect(result.get("a2")?.id).toBe("path-no");
    expect(result.get("d")).toBeNull();
  });

  it("a fan-in fed by the SAME path from both routes still resolves to that one path", () => {
    // c -yes-> a1 -> d
    //        -yes-> a2 -> d  (two targets on the SAME branch, both feed d)
    const yes = path("path-yes", "c", "yes", "Overdue", "#d9b878");
    const steps = [
      step({ id: "c", role: "condition" }),
      step({ id: "a1", role: "action" }),
      step({ id: "a2", role: "action" }),
      step({ id: "d", role: "delivery" }),
    ];
    const edges = [
      edge("c", "a1", "yes"),
      edge("c", "a2", "yes"),
      edge("a1", "d"),
      edge("a2", "d"),
    ];
    const result = computePathMembership({ steps, edges, paths: [yes] });
    expect(result.get("d")?.id).toBe("path-yes");
  });

  it("is defensive against an orphan step with no edges at all (treated as its own root)", () => {
    const steps = [step({ id: "orphan", role: "action" })];
    const result = computePathMembership({ steps, edges: [], paths: [] });
    expect(result.get("orphan")).toBeNull();
  });
});

// A `for_each` BODY step (no
// real inbound edge under well-formed data, per `graph_runner.py`'s "a body
// step has no edge connecting it to anything outside its own container")
// seeds its initial frontier from its CONTAINER step's frontier, so it
// carries the loop's own border color instead of rendering as an
// artificial root.
describe("computePathMembership — for_each body inheritance (pinned rule)", () => {
  it("a body card inherits the loop card's colour (loop itself is branched)", () => {
    const overdue = path("path-overdue", "c", "overdue", "Overdue", "#d9b878");
    const steps = [
      step({ id: "t", role: "trigger" }),
      step({ id: "c", role: "condition" }),
      step({ id: "loop", role: "for_each" }),
      step({ id: "body1", role: "action", container_step_id: "loop" }),
    ];
    // No edge from "loop" into "body1" — the well-formed, container-only
    // shape (an edge here is exactly the malformed shape graph_runner.py
    // filters out before a run).
    const edges = [edge("t", "c"), edge("c", "loop", "overdue")];
    const result = computePathMembership({ steps, edges, paths: [overdue] });
    expect(result.get("loop")?.id).toBe("path-overdue");
    expect(result.get("body1")?.id).toBe("path-overdue");
  });

  it("a body-of-a-borderless-loop stays borderless", () => {
    const steps = [
      step({ id: "t", role: "trigger" }),
      step({ id: "loop", role: "for_each" }),
      step({ id: "body1", role: "action", container_step_id: "loop" }),
    ];
    const edges = [edge("t", "loop")]; // plain edge — loop is on no path
    const result = computePathMembership({ steps, edges, paths: [] });
    expect(result.get("loop")).toBeNull();
    expect(result.get("body1")).toBeNull();
  });

  it("a condition INSIDE a body refines the inherited frontier via the normal branch rule", () => {
    const branchA = path("path-a", "body-cond", "a", "Branch A", "#d9b878");
    const branchB = path("path-b", "body-cond", "b", "Branch B", "#5f8fa8");
    const steps = [
      step({ id: "t", role: "trigger" }),
      step({ id: "loop", role: "for_each" }),
      step({ id: "body-cond", role: "condition", container_step_id: "loop" }),
      step({ id: "body-s1", role: "action", container_step_id: "loop" }),
      step({ id: "body-s2", role: "action", container_step_id: "loop" }),
    ];
    const edges = [
      edge("t", "loop"), // loop itself is borderless (no branch above it)
      edge("body-cond", "body-s1", "a"),
      edge("body-cond", "body-s2", "b"),
    ];
    const result = computePathMembership({ steps, edges, paths: [branchA, branchB] });
    // body-cond inherits the loop's EMPTY frontier — pre-branch, no border.
    expect(result.get("body-cond")).toBeNull();
    // Each downstream body card is refined by its OWN branch edge.
    expect(result.get("body-s1")?.id).toBe("path-a");
    expect(result.get("body-s2")?.id).toBe("path-b");
  });

  it("inheritance is recursive through a nested for_each's own container chain", () => {
    const overdue = path("path-overdue", "c", "overdue", "Overdue", "#d9b878");
    const steps = [
      step({ id: "t", role: "trigger" }),
      step({ id: "c", role: "condition" }),
      step({ id: "outer-loop", role: "for_each" }),
      step({ id: "inner-loop", role: "for_each", container_step_id: "outer-loop" }),
      step({ id: "inner-body", role: "action", container_step_id: "inner-loop" }),
    ];
    const edges = [edge("t", "c"), edge("c", "outer-loop", "overdue")];
    const result = computePathMembership({ steps, edges, paths: [overdue] });
    expect(result.get("outer-loop")?.id).toBe("path-overdue");
    expect(result.get("inner-loop")?.id).toBe("path-overdue");
    expect(result.get("inner-body")?.id).toBe("path-overdue");
  });
});

// A step never reached from any
// root gets deterministic no-membership, and an edge FROM such a step
// contributes nothing to its target's frontier.
describe("computePathMembership — unreachable/cyclic data", () => {
  it("a disconnected cycle behind a branch edge gets null, not the branch's path", () => {
    // "t" is an isolated root (no edges at all); "c"/"x" form a cycle fully
    // disconnected from t — c -yes-> x -> c. Neither is reachable from any
    // root, so BOTH are null (the old "leftover, appended in steps[]
    // order" pass wrongly gave x the "yes" path).
    const yes = path("path-yes", "c", "yes", "Overdue", "#d9b878");
    const steps = [
      step({ id: "t", role: "trigger" }),
      step({ id: "c", role: "condition" }),
      step({ id: "x", role: "action" }),
    ];
    const edges = [edge("c", "x", "yes"), edge("x", "c")];
    const result = computePathMembership({ steps, edges, paths: [yes] });
    expect(result.get("c")).toBeNull();
    expect(result.get("x")).toBeNull();
  });

  it("a disconnected cycle feeding into a legitimately-branched step never erases its real border", () => {
    const yes = path("path-yes", "c", "yes", "Overdue", "#d9b878");
    const steps = [
      step({ id: "t", role: "trigger" }),
      step({ id: "c", role: "condition" }),
      step({ id: "a", role: "action" }),
      step({ id: "x", role: "action" }),
      step({ id: "y", role: "action" }),
    ];
    // t -> c -yes-> a is a's real, legitimate route. x <-> y is a fully
    // disconnected orphan cycle that ALSO happens to feed an extra edge
    // into "a" — that extra edge must contribute NOTHING (x/y are never
    // reached from any root), so "a" keeps its real border.
    const edges = [
      edge("t", "c"),
      edge("c", "a", "yes"),
      edge("x", "y"),
      edge("y", "x"),
      edge("y", "a"),
    ];
    const result = computePathMembership({ steps, edges, paths: [yes] });
    expect(result.get("a")?.id).toBe("path-yes");
    expect(result.get("x")).toBeNull();
    expect(result.get("y")).toBeNull();
  });

  it("membership for unreached/cyclic nodes is deterministic regardless of steps[] order", () => {
    const yes = path("path-yes", "c", "yes", "Overdue", "#d9b878");
    const edges = [
      edge("t", "c"),
      edge("c", "a", "yes"),
      edge("x", "y"),
      edge("y", "x"),
      edge("y", "a"),
    ];
    const ids = ["t", "c", "a", "x", "y"];
    const roleOf = (id: string) => (id === "t" ? "trigger" : id === "c" ? "condition" : "action");
    const steps = ids.map((id) => step({ id, role: roleOf(id) }));
    // Same steps, different array order — identical data, only shuffled.
    const reordered = [steps[4], steps[1], steps[3], steps[0], steps[2]];

    const toComparable = (m: Map<string, { id: string } | null>) =>
      [...m.entries()]
        .map(([id, p]) => [id, p?.id ?? null] as const)
        .sort((a, b) => a[0].localeCompare(b[0]));

    const resultA = computePathMembership({ steps, edges, paths: [yes] });
    const resultB = computePathMembership({ steps: reordered, edges, paths: [yes] });
    expect(toComparable(resultB)).toEqual(toComparable(resultA));
  });
});

// Recorded (was previously
// correct-but-unpinned): a route through a SECOND condition accumulates
// BOTH paths in its frontier, so everything below it is borderless — the
// literal reading of "a card on multiple paths has no border" applied to
// nesting, not just fan-in.
describe("computePathMembership — nested branch (pinned)", () => {
  it("a route through a nested condition renders the sub-tree below it borderless", () => {
    const a1 = path("path-a1", "condA", "a1", "Branch A1", "#d9b878");
    const b1 = path("path-b1", "condB", "b1", "Branch B1", "#5f8fa8");
    const steps = [
      step({ id: "t", role: "trigger" }),
      step({ id: "condA", role: "condition" }),
      step({ id: "s1", role: "action" }),
      step({ id: "condB", role: "condition" }),
      step({ id: "s2", role: "action" }),
    ];
    const edges = [
      edge("t", "condA"),
      edge("condA", "s1", "a1"),
      edge("s1", "condB"),
      edge("condB", "s2", "b1"),
    ];
    const result = computePathMembership({ steps, edges, paths: [a1, b1] });
    expect(result.get("s1")?.id).toBe("path-a1");
    expect(result.get("condB")?.id).toBe("path-a1"); // still single-path, pre-second-branch
    expect(result.get("s2")).toBeNull(); // frontier = {A1, B1} — nested branch, no border
  });
});

describe("buildColumnCountLabel", () => {
  const yes = path("path-yes", "c", "yes", "Overdue", "#d9b878");
  const no = path("path-no", "c", "no", "All clear", "#5f8fa8");

  it("returns the plain count for non-DO columns", () => {
    expect(buildColumnCountLabel("when", ["t1", "t2"], new Map())).toBe("2");
    expect(buildColumnCountLabel("check", ["c1"], new Map())).toBe("1");
    expect(buildColumnCountLabel("send", ["d1", "d2", "d3"], new Map())).toBe("3");
  });

  it("DO shows a plain count when fewer than two cards share a path", () => {
    const membership = new Map([
      ["a1", yes],
      ["a2", no],
    ]);
    expect(buildColumnCountLabel("do", ["a1", "a2"], membership)).toBe("2");
  });

  it("DO appends '· parallel' when at least two cards share the SAME single path", () => {
    const membership = new Map([
      ["a1", yes],
      ["a2", yes],
      ["a3", no],
    ]);
    expect(buildColumnCountLabel("do", ["a1", "a2", "a3"], membership)).toBe("3 · parallel");
  });

  it("DO does not count null-membership (no-border) cards toward parallelism", () => {
    const membership = new Map([
      ["a1", null],
      ["a2", null],
    ]);
    expect(buildColumnCountLabel("do", ["a1", "a2"], membership)).toBe("2");
  });
});

describe("deriveCardSubtitle — the rule table", () => {
  it("trigger/scheduled: 'every N s' when interval_seconds is set", () => {
    const s = step({ id: "t", role: "trigger", params: { interval_seconds: 300 } });
    expect(deriveCardSubtitle(s, { kind: "trigger", subtype: "scheduled" }, {})).toBe(
      "every 300 s"
    );
  });

  // A JSON-string interval is
  // exactly what scheduler.py's int(raw_interval) happily runs on; the card
  // must not silently fall through past it.
  it("trigger/scheduled: 'every N s' also for a numeric-STRING interval_seconds (engine coercion parity)", () => {
    const s = step({ id: "t", role: "trigger", params: { interval_seconds: "300" } });
    expect(deriveCardSubtitle(s, { kind: "trigger", subtype: "scheduled" }, {})).toBe(
      "every 300 s"
    );
  });

  it("trigger/scheduled: 'cron {cron} · UTC' when cron is set", () => {
    const s = step({ id: "t", role: "trigger", params: { cron: "0 8 * * *" } });
    expect(deriveCardSubtitle(s, { kind: "trigger", subtype: "scheduled" }, {})).toBe(
      "cron 0 8 * * * · UTC"
    );
  });

  it("trigger/scheduled: shows the backend's schedule_summary when it has one", () => {
    const s = {
      ...step({
        id: "t",
        role: "trigger",
        params: { cron: "0 9 * * 1", timezone: "Europe/Berlin" },
      }),
      schedule_summary: "Mondays at 09:00 (Europe/Berlin)",
    };
    expect(deriveCardSubtitle(s, { kind: "trigger", subtype: "scheduled" }, {})).toBe(
      "Mondays at 09:00 (Europe/Berlin)"
    );
  });

  it("trigger/scheduled: shows the window summary, and the raw fallback says it is a window", () => {
    const base = step({
      id: "t",
      role: "trigger",
      params: { cron: "0 9 * * *", timezone: "Europe/Berlin", jitter_seconds: 7200 },
    });
    expect(
      deriveCardSubtitle(
        { ...base, schedule_summary: "Every day between 09:00 and 11:00 (Europe/Berlin)" },
        { kind: "trigger", subtype: "scheduled" },
        {}
      )
    ).toBe("Every day between 09:00 and 11:00 (Europe/Berlin)");
    expect(deriveCardSubtitle(base, { kind: "trigger", subtype: "scheduled" }, {})).toBe(
      "cron 0 9 * * * · Europe/Berlin, at a random time up to 2 h after"
    );
  });

  it("trigger/scheduled: an interval keeps its 'every N s' text even with a summary", () => {
    const s = {
      ...step({ id: "t", role: "trigger", params: { cron: "0 9 * * 1", interval_seconds: 300 } }),
      schedule_summary: "Mondays at 09:00 (UTC)",
    };
    expect(deriveCardSubtitle(s, { kind: "trigger", subtype: "scheduled" }, {})).toBe(
      "every 300 s"
    );
  });

  it("trigger/scheduled: falls back to 'schedule' with neither param", () => {
    const s = step({ id: "t", role: "trigger", params: {} });
    expect(deriveCardSubtitle(s, { kind: "trigger", subtype: "scheduled" }, {})).toBe("schedule");
  });

  it("trigger/webhook: 'hmac · signed' for hmac auth (matched by this step's own id)", () => {
    const s = step({ id: "t", role: "trigger", params: {} });
    expect(
      deriveCardSubtitle(
        s,
        { kind: "trigger", subtype: "webhook" },
        { webhooks: [{ step_id: "t", auth_mode: "hmac" }] }
      )
    ).toBe("hmac · signed");
  });

  it("trigger/webhook: 'token' for token auth (matched by this step's own id)", () => {
    const s = step({ id: "t", role: "trigger", params: {} });
    expect(
      deriveCardSubtitle(
        s,
        { kind: "trigger", subtype: "webhook" },
        { webhooks: [{ step_id: "t", auth_mode: "token" }] }
      )
    ).toBe("token");
  });

  it("trigger/webhook: falls back to 'webhook' with no auth-mode info", () => {
    const s = step({ id: "t", role: "trigger", params: {} });
    expect(deriveCardSubtitle(s, { kind: "trigger", subtype: "webhook" }, {})).toBe("webhook");
  });

  // A graph may have MORE than one
  // trigger/webhook step, each with its OWN credential — proves the lookup
  // is by THIS step's own id, not just "the first entry in the list"
  // (which would silently mislabel every step after the first).
  it("trigger/webhook: matches THIS step's own credential, not the first entry in the list", () => {
    const s = step({ id: "step-b", role: "trigger", params: {} });
    expect(
      deriveCardSubtitle(
        s,
        { kind: "trigger", subtype: "webhook" },
        {
          webhooks: [
            { step_id: "step-a", auth_mode: "hmac" },
            { step_id: "step-b", auth_mode: "token" },
          ],
        }
      )
    ).toBe("token");
  });

  it("action/ai_step: literal 'ai step'", () => {
    const s = step({ id: "a", role: "action" });
    expect(deriveCardSubtitle(s, { kind: "action", subtype: "ai_step" }, {})).toBe("ai step");
  });

  it("delivery/chat: 'chat'", () => {
    const s = step({ id: "d", role: "delivery" });
    expect(deriveCardSubtitle(s, { kind: "delivery", subtype: "chat" }, {})).toBe("chat");
  });

  it("delivery/webhook: 'webhook'", () => {
    const s = step({ id: "d", role: "delivery" });
    expect(deriveCardSubtitle(s, { kind: "delivery", subtype: "webhook" }, {})).toBe("webhook");
  });

  it("falls back to the block's own subtype when nothing else matches", () => {
    const s = step({ id: "x", role: "action" });
    expect(deriveCardSubtitle(s, { kind: "mystery", subtype: "flavor" }, {})).toBe("flavor");
  });

  it("falls back to an empty string when the block itself is missing (disabled/unfetched)", () => {
    const s = step({ id: "x", role: "action" });
    expect(deriveCardSubtitle(s, undefined, {})).toBe("");
  });
});

describe("hasNoBranches", () => {
  it("true when there are zero condition steps", () => {
    const steps = [step({ id: "t", role: "trigger" }), step({ id: "a", role: "action" })];
    expect(hasNoBranches(steps)).toBe(true);
  });

  it("false when at least one condition step exists", () => {
    const steps = [step({ id: "t", role: "trigger" }), step({ id: "c", role: "condition" })];
    expect(hasNoBranches(steps)).toBe(false);
  });
});

describe("resolvePathTone", () => {
  it("resolves the accent (#d9b878) tone to the handoff's accent tokens", () => {
    const tone = resolvePathTone("#d9b878");
    expect(tone.text).toBe("var(--color-composer-accent-text)");
    expect(tone.border).toBe("var(--color-composer-accent-border)");
    // Accent: swatch and text are the SAME hex per the handoff.
    expect(tone.swatch).toBe("var(--color-composer-accent)");
  });

  it("resolves the path-blue (#5f8fa8) tone to the handoff's blue tokens", () => {
    const tone = resolvePathTone("#5f8fa8");
    expect(tone.text).toBe("var(--color-composer-path-blue-text)");
    expect(tone.border).toBe("var(--color-composer-path-blue-border)");
    // Swatch (#5f8fa8) and text
    // (#7fa8bd) are DIFFERENT hexes for the blue path per the handoff
    // ("all clear: swatch #5f8fa8, text #7fa8bd").
    expect(tone.swatch).toBe("var(--color-composer-path-blue)");
    expect(tone.swatch).not.toBe(tone.text);
  });

  it("is case-insensitive", () => {
    expect(resolvePathTone("#D9B878").text).toBe("var(--color-composer-accent-text)");
  });

  it("falls back to the raw color (no wash) for an unrecognised palette color", () => {
    const tone = resolvePathTone("#ff00ff");
    expect(tone.text).toBe("#ff00ff");
    expect(tone.swatch).toBe("#ff00ff");
    expect(tone.pillBackground).toBe("transparent");
  });
});

// ---------------------------------------------------------------------------
// computeNextPosition
// ---------------------------------------------------------------------------

describe("computeNextPosition", () => {
  it("returns 0 for an empty column", () => {
    expect(computeNextPosition([], "do")).toBe(0);
  });

  it("returns max(position)+1 within the target column, ignoring other columns", () => {
    const steps = [
      step({ id: "a1", role: "action", position: 0 }),
      step({ id: "a2", role: "action", position: 3 }),
      step({ id: "t1", role: "trigger", position: 99 }), // different column — must not leak in
    ];
    expect(computeNextPosition(steps, "do")).toBe(4);
  });
});

// ---------------------------------------------------------------------------
// computeInsertionEdge (insertion edge)
// ---------------------------------------------------------------------------

describe("computeInsertionEdge", () => {
  it("a trigger always gets no edge, regardless of selection or existing steps", () => {
    const steps = [step({ id: "t0", role: "trigger", position: 0 })];
    expect(
      computeInsertionEdge({ role: "trigger", column: "when", steps, selectedStepId: "t0" })
    ).toBeNull();
  });

  it("anchors to the selected card when one is selected and it still exists in the draft", () => {
    const steps = [
      step({ id: "t0", role: "trigger", position: 0 }),
      step({ id: "a0", role: "action", position: 0 }),
    ];
    const edge = computeInsertionEdge({
      role: "delivery",
      column: "send",
      steps,
      selectedStepId: "a0",
    });
    expect(edge).toEqual({ from_step_id: "a0" });
  });

  it("ignores a selectedStepId that no longer exists in the draft, falling back to tail-per-column", () => {
    const steps = [step({ id: "t0", role: "trigger", position: 0 })];
    const edge = computeInsertionEdge({
      role: "action",
      column: "do",
      steps,
      selectedStepId: "gone",
    });
    expect(edge).toEqual({ from_step_id: "t0" });
  });

  it("with no selection, anchors to the LAST card (by position) of the nearest earlier non-empty column", () => {
    const steps = [
      step({ id: "t0", role: "trigger", position: 0 }),
      step({ id: "c0", role: "condition", position: 0 }),
      step({ id: "c1", role: "condition", position: 1 }), // higher position — the tail
    ];
    const edge = computeInsertionEdge({
      role: "action",
      column: "do",
      steps,
      selectedStepId: null,
    });
    expect(edge).toEqual({ from_step_id: "c1" });
  });

  it("skips an empty intervening column and reaches further back", () => {
    // CHECK is empty; DO gets its edge from the WHEN column's tail trigger.
    const steps = [
      step({ id: "t0", role: "trigger", position: 0 }),
      step({ id: "t1", role: "trigger", position: 1 }),
    ];
    const edge = computeInsertionEdge({
      role: "action",
      column: "do",
      steps,
      selectedStepId: null,
    });
    expect(edge).toEqual({ from_step_id: "t1" });
  });

  it("reaches all the way back to WHEN (the trigger) when every intervening column is empty", () => {
    const steps = [
      step({ id: "t0", role: "trigger", position: 1 }), // the tail — highest position in WHEN
      step({ id: "t1", role: "trigger", position: 0 }),
    ];
    // Inserting straight into SEND with nothing in CHECK/DO — the same
    // tail-per-column rule that handles CHECK/DO also handles WHEN, since
    // only triggers ever live there (see the function's docstring).
    const edge = computeInsertionEdge({
      role: "delivery",
      column: "send",
      steps,
      selectedStepId: null,
    });
    expect(edge).toEqual({ from_step_id: "t0" });
  });

  it("returns null when there is nothing at all to anchor to (a genuinely empty graph)", () => {
    const edge = computeInsertionEdge({
      role: "action",
      column: "do",
      steps: [],
      selectedStepId: null,
    });
    expect(edge).toBeNull();
  });

  it("never rewires an existing edge — it only ever reports one NEW anchor", () => {
    // A pre-existing edge elsewhere in the graph is irrelevant to the
    // computation (the function doesn't even take `edges` as input) —
    // asserted here by simply confirming the anchor is unaffected by
    // which steps already have downstream connections.
    const steps = [
      step({ id: "t0", role: "trigger", position: 0 }),
      step({ id: "a0", role: "action", position: 0 }),
    ];
    const edge = computeInsertionEdge({
      role: "delivery",
      column: "send",
      steps,
      selectedStepId: null,
    });
    expect(edge).toEqual({ from_step_id: "a0" });
  });

  // -------------------------------------------------------------------------
  // for_each BODY steps are never a valid anchor — in EITHER the selection branch or the tail search.
  // -------------------------------------------------------------------------

  it("a selected card that is a for_each BODY step is NOT used as the anchor — falls back to the tail rule", () => {
    const steps = [
      step({ id: "t0", role: "trigger", position: 0 }),
      step({ id: "loop", role: "for_each", position: 0 }),
      step({ id: "body1", role: "action", position: 0, container_step_id: "loop" }),
    ];
    const edge = computeInsertionEdge({
      role: "action",
      column: "do",
      steps,
      selectedStepId: "body1",
    });
    // body1 is excluded — falls back to the tail rule: DO's own column is
    // skipped (the new step's own column), CHECK's tail is the loop itself
    // (a for_each container is a perfectly valid anchor — only ITS body is
    // excluded).
    expect(edge).toEqual({ from_step_id: "loop" });
  });

  it("skips a column whose only cards are for_each BODY steps in the tail search, continuing to the earlier column", () => {
    const steps = [
      step({ id: "t0", role: "trigger", position: 0 }),
      step({ id: "loop", role: "for_each", position: 0 }),
      step({ id: "body1", role: "action", position: 0, container_step_id: "loop" }),
      step({ id: "body2", role: "action", position: 1, container_step_id: "loop" }),
    ];
    // Inserting into SEND: DO's only cards (body1/body2) are both
    // contained — treated as empty, so the search continues to CHECK,
    // where the loop container itself (not contained) is a valid anchor.
    const edge = computeInsertionEdge({
      role: "delivery",
      column: "send",
      steps,
      selectedStepId: null,
    });
    expect(edge).toEqual({ from_step_id: "loop" });
  });

  it("a non-body candidate in the same column as an excluded body step is still found by the tail rule", () => {
    const steps = [
      step({ id: "t0", role: "trigger", position: 0 }),
      step({ id: "loop", role: "for_each", position: 0 }),
      step({ id: "body1", role: "action", position: 0, container_step_id: "loop" }),
      // A top-level (non-contained) DO step, positioned AFTER the body step
      // — the tail rule must pick this one, not the excluded body1, despite
      // body1's higher raw position within the unfiltered DO column list.
      step({ id: "a1", role: "action", position: 1 }),
    ];
    const edge = computeInsertionEdge({
      role: "delivery",
      column: "send",
      steps,
      selectedStepId: null,
    });
    expect(edge).toEqual({ from_step_id: "a1" });
  });
});

// ---------------------------------------------------------------------------
// seedConditionPaths (default outcome paths)
// ---------------------------------------------------------------------------

describe("seedConditionPaths", () => {
  it("seeds exactly two paths — when=true key/name 'yes', when=false key/name 'no'", () => {
    const paths = seedConditionPaths("cond-1");
    expect(paths).toHaveLength(2);

    const yes = paths.find((p) => p.when === "true");
    const no = paths.find((p) => p.when === "false");
    expect(yes).toMatchObject({
      condition_step_id: "cond-1",
      outcome_key: "yes",
      name: "yes",
      color: AUTOMATION_PATH_COLOR_PALETTE[0],
    });
    expect(no).toMatchObject({
      condition_step_id: "cond-1",
      outcome_key: "no",
      name: "no",
      color: AUTOMATION_PATH_COLOR_PALETTE[1],
    });
  });

  it("mints distinct ids each call (client-generated, round-trippable through a save)", () => {
    const [a, b] = seedConditionPaths("cond-1");
    expect(a.id).not.toBe(b.id);
    expect(a.id).toBeTruthy();
    expect(b.id).toBeTruthy();
  });

  it("colors match backend/constants.py's AUTOMATION_PATH_COLOR_PALETTE order (accent then path-blue)", () => {
    expect(AUTOMATION_PATH_COLOR_PALETTE).toEqual(["#d9b878", "#5f8fa8"]);
  });
});

// ---------------------------------------------------------------------------
// isPickerBlockWriteBlocked (extended to the picker)
// ---------------------------------------------------------------------------

describe("isPickerBlockWriteBlocked (picker rows)", () => {
  const baseBlock = {
    id: "b1",
    kind: "action",
    subtype: "ai_step",
    display_name: "Some Block",
    description: null,
    parameter_schema: {},
    max_autonomy: "read_only",
  } as unknown as AutomationBlockOut;

  it("is false for a real AutomationBlockOut whose blocked_write_tools is empty/absent", () => {
    expect(isPickerBlockWriteBlocked(baseBlock)).toBe(false);
    expect(
      isPickerBlockWriteBlocked({ ...baseBlock, blocked_write_tools: [] } as AutomationBlockOut)
    ).toBe(false);
  });

  it("wires through the real blocked_write_tools field from AutomationBlockOut", () => {
    const blocked = {
      ...baseBlock,
      blocked_write_tools: [{ server: "ledger", tool: "update", via: "skill", persona_name: null }],
    } as unknown as AutomationBlockOut;
    expect(isPickerBlockWriteBlocked(blocked)).toBe(true);
  });

  it("a write tool that carries an approval state is selectable, not blocked", () => {
    const writes = (approval: string | null) =>
      ({
        ...baseBlock,
        blocked_write_tools: [
          { server: "ledger", tool: "update", via: "skill", persona_name: null, approval },
        ],
      }) as unknown as AutomationBlockOut;
    // Writes allowed: the catalogue marks the tool "needs_approval" - pick it, approve per step.
    expect(isPickerBlockWriteBlocked(writes("needs_approval"))).toBe(false);
    expect(isPickerBlockWriteNeedsApproval(writes("needs_approval"))).toBe(true);
    // Writes switched off: no approval state, still blocked.
    expect(isPickerBlockWriteBlocked(writes(null))).toBe(true);
    expect(isPickerBlockWriteNeedsApproval(writes(null))).toBe(false);
  });

  it("treats anything other than a non-empty array as not blocked", () => {
    const weird = {
      ...baseBlock,
      blocked_write_tools: "true",
    } as unknown as AutomationBlockOut;
    expect(isPickerBlockWriteBlocked(weird)).toBe(false);
  });
});

// ---------------------------------------------------------------------------
// formatGraphIssueMessage (the v1 422 panel's step_id -> card title mapping)
// ---------------------------------------------------------------------------

describe("formatGraphIssueMessage", () => {
  const steps = [step({ id: "s1", role: "condition", block_id: "block-1" })];
  const blockById = new Map<string, AutomationBlockOut>([
    [
      "block-1",
      {
        id: "block-1",
        kind: "condition",
        subtype: "expression",
        display_name: "Check overdue",
        description: null,
        parameter_schema: {},
        max_autonomy: null,
      } as unknown as AutomationBlockOut,
    ],
  ]);

  it("prefixes the message with the offending step's card title when step_id resolves", () => {
    const msg = formatGraphIssueMessage(
      { message: "A condition step must set params.left_ref.", step_id: "s1" },
      steps,
      blockById
    );
    expect(msg).toBe("Check overdue: A condition step must set params.left_ref.");
  });

  it("falls back to the role when the step's block isn't in blockById", () => {
    const msg = formatGraphIssueMessage({ message: "boom", step_id: "s1" }, steps, new Map());
    expect(msg).toBe("condition step: boom");
  });

  it("returns the bare message for a graph-wide issue (no step_id)", () => {
    const msg = formatGraphIssueMessage(
      { message: "no trigger step", step_id: null },
      steps,
      blockById
    );
    expect(msg).toBe("no trigger step");
  });

  it("returns the bare message when step_id names a step not in the draft", () => {
    const msg = formatGraphIssueMessage(
      { message: "stale reference", step_id: "does-not-exist" },
      steps,
      blockById
    );
    expect(msg).toBe("stale reference");
  });
});

// ---------------------------------------------------------------------------
// stepRoleLabel
// ---------------------------------------------------------------------------

describe("stepRoleLabel", () => {
  it("uppercases and turns underscores into spaces", () => {
    expect(stepRoleLabel("trigger")).toBe("TRIGGER");
    expect(stepRoleLabel("condition")).toBe("CONDITION");
    expect(stepRoleLabel("for_each")).toBe("FOR EACH");
    expect(stepRoleLabel("action")).toBe("ACTION");
    expect(stepRoleLabel("delivery")).toBe("DELIVERY");
  });
});

// ---------------------------------------------------------------------------
// the 422 code -> field mapping table
// ---------------------------------------------------------------------------

describe("mapGraphIssueCodeToField", () => {
  it("maps every table entry to its field", () => {
    for (const [code, field] of Object.entries(GRAPH_ISSUE_CODE_FIELD)) {
      expect(mapGraphIssueCodeToField(code)).toBe(field);
    }
  });

  it("returns null for a code with no field mapping (stays panel-level)", () => {
    expect(mapGraphIssueCodeToField("step_not_reachable")).toBeNull();
    expect(mapGraphIssueCodeToField("cycle_detected")).toBeNull();
    expect(mapGraphIssueCodeToField("unknown-code-not-in-the-table")).toBeNull();
  });
});

// ---------------------------------------------------------------------------
// output_key slugify-as-you-type + reserved-name rejection
// ---------------------------------------------------------------------------

describe("slugifyOutputKey", () => {
  it.each([
    ["already valid", "already_valid"],
    ["Already Valid", "Already_Valid"],
    ["my output", "my_output"],
    ["my-output", "my_output"],
    ["my   output", "my_output"],
    ["my--output", "my_output"],
    ["what?!", "what"],
    ["100% done", "100_done"],
    ["", ""],
    ["   ", "_"],
    ["café", "caf"],
  ])("slugifies %s -> %s", (input, expected) => {
    expect(slugifyOutputKey(input)).toBe(expected);
  });

  it("never produces a character outside [A-Za-z0-9_]", () => {
    const result = slugifyOutputKey("!!!@@@###$$$%%%^^^&&&***()) trigger-each 123");
    expect(result).toMatch(/^[A-Za-z0-9_]*$/);
  });
});

describe("outputKeyError", () => {
  it("an empty key is always valid (means: no output key)", () => {
    expect(outputKeyError("")).toBeNull();
  });

  it("a well-formed, non-reserved key is valid", () => {
    expect(outputKeyError("overdue_invoices")).toBeNull();
    expect(outputKeyError("Step1")).toBeNull();
  });

  it.each(["trigger", "each"])("rejects the reserved root %s", (key) => {
    expect(outputKeyError(key)).toMatch(/reserved/);
    expect(outputKeyError(key)).toContain(`"${key}"`);
  });
});

// ---------------------------------------------------------------------------
// computeAvailableRoots (hint chips; TS mirror of
// backend/automations/variables.py::available_roots)
// ---------------------------------------------------------------------------

describe("computeAvailableRoots", () => {
  it("always includes trigger, available", () => {
    const roots = computeAvailableRoots({
      steps: [step({ id: "s1", role: "action" })],
      edges: [],
      targetStepId: "s1",
    });
    expect(roots).toEqual([{ token: "trigger", available: true }]);
  });

  it("an ancestor's output_key is available; a step that is NOT an ancestor is disabled", () => {
    const ancestor = step({ id: "a", role: "action", output_key: "ancestor_out" });
    const target = step({ id: "t", role: "action" });
    const unrelated = step({ id: "u", role: "action", output_key: "unrelated_out" });
    const roots = computeAvailableRoots({
      steps: [ancestor, target, unrelated],
      edges: [edge("a", "t")],
      targetStepId: "t",
    });
    expect(roots).toEqual([
      { token: "trigger", available: true },
      { token: "ancestor_out", available: true },
      { token: "unrelated_out", available: false },
    ]);
  });

  it("a downstream step's output_key (runs AFTER the target) is disabled — a forward reference", () => {
    const target = step({ id: "t", role: "action" });
    const downstream = step({ id: "d", role: "action", output_key: "later" });
    const roots = computeAvailableRoots({
      steps: [target, downstream],
      edges: [edge("t", "d")],
      targetStepId: "t",
    });
    expect(roots.find((r) => r.token === "later")).toEqual({ token: "later", available: false });
  });

  it("a TRANSITIVE (grandparent) ancestor is available", () => {
    const grandparent = step({ id: "g", role: "action", output_key: "gp_out" });
    const parent = step({ id: "p", role: "action" });
    const target = step({ id: "t", role: "action" });
    const roots = computeAvailableRoots({
      steps: [grandparent, parent, target],
      edges: [edge("g", "p"), edge("p", "t")],
      targetStepId: "t",
    });
    expect(roots.find((r) => r.token === "gp_out")).toEqual({ token: "gp_out", available: true });
  });

  it('"each" is absent entirely when there is no for_each step anywhere in the automation', () => {
    const roots = computeAvailableRoots({
      steps: [step({ id: "t", role: "action" })],
      edges: [],
      targetStepId: "t",
    });
    expect(roots.some((r) => r.token === "each")).toBe(false);
  });

  it('"each" is available only when the target is nested inside a for_each body', () => {
    const loop = step({ id: "loop", role: "for_each" });
    const inBody = step({ id: "body", role: "action", container_step_id: "loop" });
    const outsideBody = step({ id: "outside", role: "action" });

    const insideRoots = computeAvailableRoots({
      steps: [loop, inBody, outsideBody],
      edges: [],
      targetStepId: "body",
    });
    expect(insideRoots.find((r) => r.token === "each")).toEqual({ token: "each", available: true });

    const outsideRoots = computeAvailableRoots({
      steps: [loop, inBody, outsideBody],
      edges: [],
      targetStepId: "outside",
    });
    expect(outsideRoots.find((r) => r.token === "each")).toEqual({
      token: "each",
      available: false,
    });
  });

  it('"each" is available through a NESTED loop chain (grand-container)', () => {
    const outerLoop = step({ id: "outer", role: "for_each" });
    const innerLoop = step({ id: "inner", role: "for_each", container_step_id: "outer" });
    const deepBody = step({ id: "deep", role: "action", container_step_id: "inner" });
    const roots = computeAvailableRoots({
      steps: [outerLoop, innerLoop, deepBody],
      edges: [],
      targetStepId: "deep",
    });
    expect(roots.find((r) => r.token === "each")).toEqual({ token: "each", available: true });
  });

  it("output_key list is sorted and excludes the target's own output_key", () => {
    const target = step({ id: "t", role: "action", output_key: "self_out" });
    const b = step({ id: "b", role: "action", output_key: "b_out" });
    const a = step({ id: "a", role: "action", output_key: "a_out" });
    const roots = computeAvailableRoots({
      steps: [target, a, b],
      edges: [],
      targetStepId: "t",
    });
    expect(roots.map((r) => r.token)).toEqual(["trigger", "a_out", "b_out"]);
  });

  it("an unknown targetStepId yields no ancestors — every real output_key is listed but disabled", () => {
    const roots = computeAvailableRoots({
      steps: [step({ id: "s1", role: "action", output_key: "x" })],
      edges: [],
      targetStepId: "does-not-exist",
    });
    expect(roots).toEqual([
      { token: "trigger", available: true },
      { token: "x", available: false },
    ]);
  });

  it("an unknown targetStepId with no other steps yields just {trigger}", () => {
    const roots = computeAvailableRoots({ steps: [], edges: [], targetStepId: "does-not-exist" });
    expect(roots).toEqual([{ token: "trigger", available: true }]);
  });
});

// ---------------------------------------------------------------------------
// insertTokenAtCursor
// ---------------------------------------------------------------------------

describe("insertTokenAtCursor", () => {
  it("inserts at a given cursor position", () => {
    const result = insertTokenAtCursor("ab", 1, 1, "trigger");
    expect(result.value).toBe("a{trigger}b");
    expect(result.cursor).toBe("a{trigger".length + 1);
  });

  it("replaces a selection when start != end", () => {
    const result = insertTokenAtCursor("hello world", 0, 5, "trigger");
    expect(result.value).toBe("{trigger} world");
  });

  it("appends at the end when selection is null/undefined (field never focused)", () => {
    expect(insertTokenAtCursor("abc", null, null, "trigger").value).toBe("abc{trigger}");
    expect(insertTokenAtCursor("abc", undefined, undefined, "trigger").value).toBe("abc{trigger}");
  });

  it("clamps an out-of-range selection into the value's bounds", () => {
    const result = insertTokenAtCursor("abc", 999, 999, "trigger");
    expect(result.value).toBe("abc{trigger}");
  });

  it("clamps a negative selection to 0", () => {
    const result = insertTokenAtCursor("abc", -5, -5, "trigger");
    expect(result.value).toBe("{trigger}abc");
  });
});

// ---------------------------------------------------------------------------
// fieldIsRenderedForStep (the "guard the declutter"
// single source of truth)
// ---------------------------------------------------------------------------

describe("fieldIsRenderedForStep", () => {
  it("output_key is rendered for EVERY role, including delivery (ROLES_WITHOUT_OUTPUT_KEY is now empty)", () => {
    for (const role of ["trigger", "condition", "for_each", "action", "delivery"]) {
      expect(fieldIsRenderedForStep("output_key", role, undefined)).toBe(true);
    }
  });

  it("condition renders exactly left_ref/operator/right (plus output_key)", () => {
    expect(fieldIsRenderedForStep("left_ref", "condition", undefined)).toBe(true);
    expect(fieldIsRenderedForStep("operator", "condition", undefined)).toBe(true);
    expect(fieldIsRenderedForStep("right", "condition", undefined)).toBe(true);
    expect(fieldIsRenderedForStep("list_ref", "condition", undefined)).toBe(false);
    expect(fieldIsRenderedForStep("focus", "condition", undefined)).toBe(false);
  });

  it("for_each renders exactly list_ref/item_cap (plus output_key)", () => {
    expect(fieldIsRenderedForStep("list_ref", "for_each", undefined)).toBe(true);
    expect(fieldIsRenderedForStep("item_cap", "for_each", undefined)).toBe(true);
    expect(fieldIsRenderedForStep("left_ref", "for_each", undefined)).toBe(false);
  });

  it("action/trigger/delivery fall through to the block's own schema properties", () => {
    const block = { parameter_schema: { type: "object", properties: { focus: {} } } };
    expect(fieldIsRenderedForStep("focus", "action", block)).toBe(true);
    expect(fieldIsRenderedForStep("other_field", "action", block)).toBe(false);
    // No block / no schema / no properties -> nothing renders (defensive).
    expect(fieldIsRenderedForStep("focus", "action", undefined)).toBe(false);
    expect(fieldIsRenderedForStep("focus", "action", { parameter_schema: {} })).toBe(false);
  });
});

// ---------------------------------------------------------------------------
// computeFanInEligibility (self/descendant/cross-body/body-vs-
// outside exclusion, mirroring the backend's asymmetric edge_crosses_
// loop_boundary rule)
// ---------------------------------------------------------------------------

describe("computeFanInEligibility", () => {
  it("excludes the target itself", () => {
    const elig = computeFanInEligibility([step({ id: "a", role: "action" })], [], "a");
    expect(elig.get("a")).toBe(false);
  });

  it("a top-level step is eligible for another top-level step", () => {
    const steps = [step({ id: "a", role: "action" }), step({ id: "b", role: "action" })];
    const elig = computeFanInEligibility(steps, [], "b");
    expect(elig.get("a")).toBe(true);
  });

  it("excludes a DESCENDANT of the target (would close a cycle)", () => {
    // a -> b -> c ; c is a descendant of a's downstream chain from b, and a
    // fan-in editor open on `a` must not offer `c` (a -> c would loop back
    // through b -> c -> ... no, more directly: b is downstream of a, so a
    // fan-in on `a` excludes `b` if `b` is reachable FROM `a`).
    const steps = [
      step({ id: "a", role: "action" }),
      step({ id: "b", role: "action" }),
      step({ id: "c", role: "action" }),
    ];
    const edges = [edge("a", "b"), edge("b", "c")];
    // Target = a. Descendants of a = {b, c}. Both must be excluded.
    const elig = computeFanInEligibility(steps, edges, "a");
    expect(elig.get("b")).toBe(false);
    expect(elig.get("c")).toBe(false);
  });

  it("a non-descendant sibling is still eligible even when the target has downstream steps", () => {
    const steps = [
      step({ id: "a", role: "action" }),
      step({ id: "b", role: "action" }),
      step({ id: "sibling", role: "action" }),
    ];
    const edges = [edge("a", "b")];
    const elig = computeFanInEligibility(steps, edges, "a");
    expect(elig.get("sibling")).toBe(true);
  });

  it("excludes a step inside a DIFFERENT loop body than the target", () => {
    const steps = [
      step({ id: "loop1", role: "for_each" }),
      step({ id: "loop2", role: "for_each" }),
      step({ id: "body1", role: "action", container_step_id: "loop1" }),
      step({ id: "body2", role: "action", container_step_id: "loop2" }),
    ];
    const elig = computeFanInEligibility(steps, [], "body2");
    expect(elig.get("body1")).toBe(false);
  });

  it("a step in the SAME loop body as the target is eligible", () => {
    const steps = [
      step({ id: "loop", role: "for_each" }),
      step({ id: "body1", role: "action", container_step_id: "loop" }),
      step({ id: "body2", role: "action", container_step_id: "loop" }),
    ];
    const elig = computeFanInEligibility(steps, [], "body2");
    expect(elig.get("body1")).toBe(true);
  });

  it("excludes a top-level step as a source for a body-member target (body-vs-outside)", () => {
    const steps = [
      step({ id: "loop", role: "for_each" }),
      step({ id: "body", role: "action", container_step_id: "loop" }),
      step({ id: "outside", role: "action" }),
    ];
    const elig = computeFanInEligibility(steps, [], "body");
    expect(elig.get("outside")).toBe(false);
  });

  it("excludes a body member as a source for a top-level target outside its loop", () => {
    const steps = [
      step({ id: "loop", role: "for_each" }),
      step({ id: "body", role: "action", container_step_id: "loop" }),
      step({ id: "outside", role: "action" }),
    ];
    const elig = computeFanInEligibility(steps, [], "outside");
    expect(elig.get("body")).toBe(false);
  });

  it("the LOOP node itself is eligible as a source for its own body member (the one tolerated cross-boundary edge)", () => {
    const steps = [
      step({ id: "loop", role: "for_each" }),
      step({ id: "body", role: "action", container_step_id: "loop" }),
    ];
    const elig = computeFanInEligibility(steps, [], "body");
    expect(elig.get("loop")).toBe(true);
  });

  it("an unknown targetStepId yields an empty map", () => {
    const elig = computeFanInEligibility([step({ id: "a", role: "action" })], [], "missing");
    expect(elig.size).toBe(0);
  });
});

// ---------------------------------------------------------------------------
// countContainedSteps (the loop-delete
// confirm's body count)
// ---------------------------------------------------------------------------

describe("countContainedSteps", () => {
  it("counts direct body members", () => {
    const steps = [
      step({ id: "loop", role: "for_each" }),
      step({ id: "b1", role: "action", container_step_id: "loop" }),
      step({ id: "b2", role: "action", container_step_id: "loop" }),
    ];
    expect(countContainedSteps(steps, "loop")).toBe(2);
  });

  it("counts NESTED members transitively (the full containment chain, not just direct members)", () => {
    const steps = [
      step({ id: "outer", role: "for_each" }),
      step({ id: "inner", role: "for_each", container_step_id: "outer" }),
      step({ id: "b1", role: "action", container_step_id: "inner" }),
      step({ id: "b2", role: "action", container_step_id: "inner" }),
    ];
    // "outer" directly contains only "inner" (1), but transitively contains
    // "inner", "b1", "b2" (3) — the confirm must report 3, not 1.
    expect(countContainedSteps(steps, "outer")).toBe(3);
    expect(countContainedSteps(steps, "inner")).toBe(2);
  });

  it("returns 0 for a loop with no body", () => {
    const steps = [step({ id: "loop", role: "for_each" })];
    expect(countContainedSteps(steps, "loop")).toBe(0);
  });
});

// ---------------------------------------------------------------------------
// computeDraftFlags (draft-validation flags, "flagged on the
// Board via the draft-validation state" — unreachable-step surfacing,
// mirroring the backend's _compute_reachable exactly, including for_each
// body inheritance)
// ---------------------------------------------------------------------------

describe("computeDraftFlags", () => {
  it("a trigger is never flagged unreachable", () => {
    const flags = computeDraftFlags({ steps: [step({ id: "t", role: "trigger" })], edges: [] });
    expect(flags.unreachableStepIds.has("t")).toBe(false);
  });

  it("a step reachable from a trigger is not flagged", () => {
    const steps = [step({ id: "t", role: "trigger" }), step({ id: "a", role: "action" })];
    const flags = computeDraftFlags({ steps, edges: [edge("t", "a")] });
    expect(flags.unreachableStepIds.has("a")).toBe(false);
  });

  it("a step with no inbound edge from any trigger is flagged unreachable", () => {
    const steps = [step({ id: "t", role: "trigger" }), step({ id: "orphan", role: "action" })];
    const flags = computeDraftFlags({ steps, edges: [] });
    expect(flags.unreachableStepIds.has("orphan")).toBe(true);
  });

  it("a for_each body step with no direct edge inherits its reachable loop's reachability", () => {
    const steps = [
      step({ id: "t", role: "trigger" }),
      step({ id: "loop", role: "for_each" }),
      step({ id: "body", role: "action", container_step_id: "loop" }),
    ];
    const flags = computeDraftFlags({ steps, edges: [edge("t", "loop")] });
    expect(flags.unreachableStepIds.has("body")).toBe(false);
  });

  it("a for_each body step does NOT inherit reachability from an UNREACHABLE loop", () => {
    const steps = [
      step({ id: "t", role: "trigger" }),
      step({ id: "loop", role: "for_each" }), // no edge from t -> loop
      step({ id: "body", role: "action", container_step_id: "loop" }),
    ];
    const flags = computeDraftFlags({ steps, edges: [] });
    expect(flags.unreachableStepIds.has("loop")).toBe(true);
    expect(flags.unreachableStepIds.has("body")).toBe(true);
  });

  it("removing a step's only inbound edge flags it (the last-edge-removal case)", () => {
    const steps = [
      step({ id: "t", role: "trigger" }),
      step({ id: "a", role: "action" }),
      step({ id: "b", role: "action" }),
    ];
    const withEdge = computeDraftFlags({ steps, edges: [edge("t", "a"), edge("a", "b")] });
    expect(withEdge.unreachableStepIds.has("b")).toBe(false);

    const withoutEdge = computeDraftFlags({ steps, edges: [edge("t", "a")] });
    expect(withoutEdge.unreachableStepIds.has("b")).toBe(true);
  });
});

// ---------------------------------------------------------------------------
// spliceStepDeletion (the matrix: plain preserves
// labels; condition collapses to plain edges; for_each cascades the body)
// ---------------------------------------------------------------------------

describe("spliceStepDeletion", () => {
  it("returns the draft unchanged when the step id doesn't exist", () => {
    const draft = { steps: [step({ id: "a", role: "action" })], edges: [], paths: [] };
    expect(spliceStepDeletion(draft, "missing")).toBe(draft);
  });

  it("plain step: joins upstream to downstream, PRESERVING the inbound edge's outcome_key", () => {
    const cond = step({ id: "c", role: "condition" });
    const middle = step({ id: "m", role: "action" });
    const tail = step({ id: "z", role: "action" });
    const draft = {
      steps: [cond, middle, tail],
      edges: [edge("c", "m", "yes"), edge("m", "z")],
      paths: [path("p1", "c", "yes", "yes", AUTOMATION_PATH_COLOR_PALETTE[0])],
    };
    const result = spliceStepDeletion(draft, "m");
    expect(result.steps.map((s) => s.id)).toEqual(["c", "z"]);
    expect(result.edges).toHaveLength(1);
    expect(result.edges[0]).toMatchObject({
      from_step_id: "c",
      to_step_id: "z",
      outcome_key: "yes",
    });
  });

  it("plain step with no upstream: downstream targets simply lose their inbound edge (an orphan, not auto-reassigned)", () => {
    const a = step({ id: "a", role: "action" });
    const b = step({ id: "b", role: "action" });
    const draft = { steps: [a, b], edges: [edge("a", "b")], paths: [] };
    const result = spliceStepDeletion(draft, "a");
    expect(result.steps.map((s) => s.id)).toEqual(["b"]);
    expect(result.edges).toEqual([]);
  });

  it("dedupes a spliced edge against one that already exists (never produces a duplicate_edge)", () => {
    const t = step({ id: "t", role: "trigger" });
    const middle = step({ id: "m", role: "action" });
    const z = step({ id: "z", role: "action" });
    const draft = {
      steps: [t, middle, z],
      edges: [edge("t", "m"), edge("m", "z"), edge("t", "z")], // t->z already exists
      paths: [],
    };
    const result = spliceStepDeletion(draft, "m");
    const tToZ = result.edges.filter((e) => e.from_step_id === "t" && e.to_step_id === "z");
    expect(tToZ).toHaveLength(1);
  });

  it("condition: paths die with it; upstream edges are re-joined to downstream targets, dropping the deleted condition's OWN yes/no labels", () => {
    // Upstream (t -> c) is PLAIN here, so the re-joined edges come out
    // plain too — not because the deletion special-cases "condition", but
    // because a plain edge's own label was already null (see the dedicated
    // splice-label test below for the case where upstream carries a REAL label).
    const t = step({ id: "t", role: "trigger" });
    const cond = step({ id: "c", role: "condition" });
    const yesTarget = step({ id: "y", role: "action" });
    const noTarget = step({ id: "n", role: "action" });
    const draft = {
      steps: [t, cond, yesTarget, noTarget],
      edges: [edge("t", "c"), edge("c", "y", "yes"), edge("c", "n", "no")],
      paths: [
        path("p1", "c", "yes", "yes", AUTOMATION_PATH_COLOR_PALETTE[0]),
        path("p2", "c", "no", "no", AUTOMATION_PATH_COLOR_PALETTE[1], "false"),
      ],
    };
    const result = spliceStepDeletion(draft, "c");
    expect(result.paths).toEqual([]);
    expect(result.steps.map((s) => s.id)).toEqual(["t", "y", "n"]);
    const newEdges = result.edges.filter((e) => e.from_step_id === "t");
    expect(newEdges).toHaveLength(2);
    for (const e of newEdges) {
      expect(e.outcome_key).toBeNull();
    }
    expect(newEdges.map((e) => e.to_step_id).sort()).toEqual(["n", "y"]);
  });

  // ---------------------------------------------------------------------
  // Deleting a condition must preserve an
  // UNRELATED UPSTREAM condition's own branch label through the splice.
  // The splice's collapse applies only to the deleted condition's OWN outgoing
  // labels; the reproduction: D->C[yes], D->Z[no], C->X[yes] (via C's own
  // "yes"->X wiring); deleting C must splice to D->X[yes], NOT plain —
  // otherwise X becomes reachable on D's "no" branch too, silently
  // widening D's gate.
  // ---------------------------------------------------------------------

  it("condition: an UNRELATED upstream condition's own branch label survives the splice", () => {
    const d = step({ id: "d", role: "condition" });
    const c = step({ id: "c", role: "condition" });
    const z = step({ id: "z", role: "action" });
    const x = step({ id: "x", role: "action" });
    const draft = {
      steps: [d, c, z, x],
      edges: [edge("d", "c", "yes"), edge("d", "z", "no"), edge("c", "x", "yes")],
      paths: [
        path("p-d-yes", "d", "yes", "yes", AUTOMATION_PATH_COLOR_PALETTE[0]),
        path("p-d-no", "d", "no", "no", AUTOMATION_PATH_COLOR_PALETTE[1], "false"),
        path("p-c-yes", "c", "yes", "yes", AUTOMATION_PATH_COLOR_PALETTE[0]),
      ],
    };
    const result = spliceStepDeletion(draft, "c");
    expect(result.steps.map((s) => s.id).sort()).toEqual(["d", "x", "z"]);
    const dToX = result.edges.filter((e) => e.from_step_id === "d" && e.to_step_id === "x");
    expect(dToX).toHaveLength(1);
    expect(dToX[0].outcome_key).toBe("yes"); // D's own label survives, NOT null
    // D's "no" branch (D->Z) is untouched.
    const dToZ = result.edges.find((e) => e.from_step_id === "d" && e.to_step_id === "z");
    expect(dToZ?.outcome_key).toBe("no");
  });

  it("for_each: removes the loop AND every body step together, dropping internal edges", () => {
    const t = step({ id: "t", role: "trigger" });
    const loop = step({ id: "loop", role: "for_each" });
    const b1 = step({ id: "b1", role: "action", container_step_id: "loop" });
    const b2 = step({ id: "b2", role: "action", container_step_id: "loop" });
    const after = step({ id: "after", role: "action" });
    const draft = {
      steps: [t, loop, b1, b2, after],
      edges: [edge("t", "loop"), edge("loop", "b1"), edge("b1", "b2"), edge("loop", "after")],
      paths: [],
    };
    const result = spliceStepDeletion(draft, "loop");
    expect(result.steps.map((s) => s.id).sort()).toEqual(["after", "t"]);
    // loop's external upstream (t) rejoins to loop's external downstream (after)
    const tToAfter = result.edges.filter((e) => e.from_step_id === "t" && e.to_step_id === "after");
    expect(tToAfter).toHaveLength(1);
    // no edge references any removed body/loop id
    for (const e of result.edges) {
      expect(["t", "after"]).toContain(e.from_step_id);
      expect(["t", "after"]).toContain(e.to_step_id);
    }
  });

  it("for_each: preserves the upstream edge's outcome_key through the cascade (same as a plain splice)", () => {
    const cond = step({ id: "c", role: "condition" });
    const loop = step({ id: "loop", role: "for_each" });
    const body = step({ id: "body", role: "action", container_step_id: "loop" });
    const draft = {
      steps: [cond, loop, body],
      edges: [edge("c", "loop", "yes"), edge("loop", "body")],
      paths: [path("p1", "c", "yes", "yes", AUTOMATION_PATH_COLOR_PALETTE[0])],
    };
    const result = spliceStepDeletion(draft, "loop");
    // No downstream target outside the body -> no new edge, but nothing crashes.
    expect(result.steps.map((s) => s.id)).toEqual(["c"]);
    expect(result.edges).toEqual([]);
  });

  // ---------------------------------------------------------------------
  // Defensive: a body member's edge BACK
  // into the loop node must not survive as a splice source once the body
  // member is itself being removed: T->F, F->B, B->F (boundary-invalid,
  // hardening only), F->After; deleting F must not produce B->After (B is
  // gone too — a dangling edge).
  // ---------------------------------------------------------------------

  it("for_each: an upstream edge sourced from a body member ALSO being removed is not used as a splice source", () => {
    const t = step({ id: "t", role: "trigger" });
    const loop = step({ id: "loop", role: "for_each" });
    const b = step({ id: "b", role: "action", container_step_id: "loop" });
    const after = step({ id: "after", role: "action" });
    const draft = {
      steps: [t, loop, b, after],
      edges: [edge("t", "loop"), edge("loop", "b"), edge("b", "loop"), edge("loop", "after")],
      paths: [],
    };
    const result = spliceStepDeletion(draft, "loop");
    expect(result.steps.map((s) => s.id).sort()).toEqual(["after", "t"]);
    // T->After survives (T is a legitimate upstream source); nothing
    // references the removed "b"/"loop" ids.
    expect(result.edges.some((e) => e.from_step_id === "t" && e.to_step_id === "after")).toBe(true);
    for (const e of result.edges) {
      expect(["t", "after"]).toContain(e.from_step_id);
      expect(["t", "after"]).toContain(e.to_step_id);
    }
  });
});

// ---------------------------------------------------------------------------
// computeBranchRows (grouping a condition's outgoing edges
// into yes/no/always)
// ---------------------------------------------------------------------------

describe("computeBranchRows", () => {
  it("groups edges by matching outcome_key against the yes/no paths; unmatched -> always", () => {
    const paths = [
      path("p1", "c", "yes", "yes", AUTOMATION_PATH_COLOR_PALETTE[0]),
      path("p2", "c", "no", "no", AUTOMATION_PATH_COLOR_PALETTE[1], "false"),
    ];
    const edges = [edge("c", "a", "yes"), edge("c", "b", "no"), edge("c", "z", null)];
    const rows = computeBranchRows("c", edges, paths);
    expect(rows.yes.map((e) => e.to_step_id)).toEqual(["a"]);
    expect(rows.no.map((e) => e.to_step_id)).toEqual(["b"]);
    expect(rows.always.map((e) => e.to_step_id)).toEqual(["z"]);
  });

  it("with no false path, every edge that isn't 'yes' falls to always", () => {
    const paths = [path("p1", "c", "yes", "yes", AUTOMATION_PATH_COLOR_PALETTE[0])];
    const edges = [edge("c", "a", "yes"), edge("c", "z", null)];
    const rows = computeBranchRows("c", edges, paths);
    expect(rows.yes.map((e) => e.to_step_id)).toEqual(["a"]);
    expect(rows.no).toEqual([]);
    expect(rows.always.map((e) => e.to_step_id)).toEqual(["z"]);
  });

  it("only edges FROM this condition are considered", () => {
    const paths = [path("p1", "c", "yes", "yes", AUTOMATION_PATH_COLOR_PALETTE[0])];
    const edges = [edge("c", "a", "yes"), edge("other", "b", "yes")];
    const rows = computeBranchRows("c", edges, paths);
    expect(rows.yes.map((e) => e.to_step_id)).toEqual(["a"]);
  });
});

// ---------------------------------------------------------------------------
// buildFalsePath (restoring the no branch)
// ---------------------------------------------------------------------------

describe("buildFalsePath", () => {
  it("builds a when='false' path named 'no', colored by position within the condition's own paths", () => {
    const existing = [path("p1", "c", "yes", "yes", AUTOMATION_PATH_COLOR_PALETTE[0])];
    const restored = buildFalsePath("c", existing);
    expect(restored.condition_step_id).toBe("c");
    expect(restored.when).toBe("false");
    expect(restored.outcome_key).toBe("no");
    expect(restored.name).toBe("no");
    expect(restored.color).toBe(AUTOMATION_PATH_COLOR_PALETTE[1]);
    expect(restored.id).toBeTruthy();
  });

  it("only counts paths belonging to THIS condition when choosing the palette index", () => {
    const existing = [
      path("p1", "other-condition", "yes", "yes", AUTOMATION_PATH_COLOR_PALETTE[0]),
      path("p1", "other-condition", "no", "no", AUTOMATION_PATH_COLOR_PALETTE[1], "false"),
    ];
    const restored = buildFalsePath("c", existing);
    // "c" has zero existing paths in this list -> index 0, not 2.
    expect(restored.color).toBe(AUTOMATION_PATH_COLOR_PALETTE[0]);
  });

  // ---------------------------------------------------------------------
  // Plausible: outcome_key "no" is free
  // text, not composer-exclusive; a collision must suffix rather than ship
  // a duplicate_path_outcome_key.
  // ---------------------------------------------------------------------

  it("suffixes outcome_key when 'no' is already taken on this condition", () => {
    const existing = [path("p1", "c", "no", "not actually the false branch", "#123456", "true")];
    const restored = buildFalsePath("c", existing);
    expect(restored.outcome_key).toBe("no_2");
    expect(restored.name).toBe("no");
    expect(restored.when).toBe("false");
  });

  it("suffixes past a taken 'no_2' too", () => {
    const existing = [
      path("p1", "c", "no", "x", "#123456", "true"),
      path("p2", "c", "no_2", "y", "#654321", "true"),
    ];
    const restored = buildFalsePath("c", existing);
    expect(restored.outcome_key).toBe("no_3");
  });
});

describe("computeFeedsInto", () => {
  function block(id: string, displayName: string): AutomationBlockOut {
    return {
      id,
      kind: "action",
      subtype: "ai_step",
      display_name: displayName,
      description: null,
      parameter_schema: {},
    } as AutomationBlockOut;
  }

  it("returns an empty list for a step with no outgoing edges", () => {
    const steps = [step({ id: "a", role: "action" })];
    expect(computeFeedsInto("a", steps, [], new Map())).toEqual([]);
  });

  it("lists every distinct downstream target, resolved to its block's display name", () => {
    const steps = [
      step({ id: "a", role: "action", block_id: "block-a" }),
      step({ id: "b", role: "delivery", block_id: "block-b" }),
      step({ id: "c", role: "delivery", block_id: "block-c" }),
    ];
    const edges = [edge("a", "b"), edge("a", "c")];
    const blockById = new Map([
      ["block-b", block("block-b", "Post to AP thread")],
      ["block-c", block("block-c", "Finance ops relay")],
    ]);
    const result = computeFeedsInto("a", steps, edges, blockById);
    expect(result).toEqual([
      { id: "b", title: "Post to AP thread" },
      { id: "c", title: "Finance ops relay" },
    ]);
  });

  it("ignores edges FROM other steps and edges INTO the step itself", () => {
    const steps = [
      step({ id: "a", role: "action" }),
      step({ id: "b", role: "delivery" }),
      step({ id: "c", role: "trigger" }),
    ];
    const edges = [edge("c", "a"), edge("b", "a")];
    expect(computeFeedsInto("a", steps, edges, new Map())).toEqual([]);
  });

  it("dedupes a target reached by more than one edge (e.g. two branch outcomes into the same step)", () => {
    const steps = [
      step({ id: "a", role: "condition" }),
      step({ id: "b", role: "delivery", block_id: "block-b" }),
    ];
    const edges = [edge("a", "b", "yes"), edge("a", "b", "no")];
    const blockById = new Map([["block-b", block("block-b", "Always notify")]]);
    expect(computeFeedsInto("a", steps, edges, blockById)).toEqual([
      { id: "b", title: "Always notify" },
    ]);
  });

  it("disambiguates two targets sharing the same block by output_key", () => {
    const steps = [
      step({ id: "a", role: "condition" }),
      step({ id: "b", role: "delivery", block_id: "block-b", output_key: "chat_result" }),
      step({ id: "c", role: "delivery", block_id: "block-b", output_key: "webhook_result" }),
    ];
    const edges = [edge("a", "b", "yes"), edge("a", "c", "no")];
    const blockById = new Map([["block-b", block("block-b", "Post to AP thread")]]);
    expect(computeFeedsInto("a", steps, edges, blockById)).toEqual([
      { id: "b", title: "Post to AP thread · chat_result" },
      { id: "c", title: "Post to AP thread · webhook_result" },
    ]);
  });

  it("falls back to the target's own role when neither colliding target has an output_key", () => {
    const steps = [
      step({ id: "a", role: "condition" }),
      step({ id: "b", role: "delivery", block_id: "block-b" }),
      step({ id: "c", role: "delivery", block_id: "block-b" }),
    ];
    const edges = [edge("a", "b", "yes"), edge("a", "c", "no")];
    const blockById = new Map([["block-b", block("block-b", "Post to AP thread")]]);
    expect(computeFeedsInto("a", steps, edges, blockById)).toEqual([
      { id: "b", title: "Post to AP thread · delivery" },
      { id: "c", title: "Post to AP thread · delivery" },
    ]);
  });

  it("falls back to '<role> step' when the target's block is missing from blockById", () => {
    const steps = [step({ id: "a", role: "action" }), step({ id: "b", role: "delivery" })];
    const edges = [edge("a", "b")];
    expect(computeFeedsInto("a", steps, edges, new Map())).toEqual([
      { id: "b", title: "delivery step" },
    ]);
  });

  it("skips an edge whose target isn't in draftSteps (defensive)", () => {
    const steps = [step({ id: "a", role: "action" })];
    const edges = [edge("a", "ghost")];
    expect(computeFeedsInto("a", steps, edges, new Map())).toEqual([]);
  });
});
