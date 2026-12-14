/**
 * Unit tests for the Canvas layout logic. Same
 * convention as `automationBoardLogic.test.ts` — plain data in, plain data
 * out, no React/DOM.
 */
import type { AutomationEdgeOut, AutomationPathOut, AutomationStepOut } from "@collhive/types";
import { describe, expect, it } from "vitest";
import { resolvePathTone } from "./automationBoardLogic";
import {
  CANVAS_BAND_MIN_WIDTHS,
  CANVAS_NODE_WIDTH,
  CANVAS_NODE_X_INSET,
  CANVAS_ZOOM_MAX,
  CANVAS_ZOOM_MIN,
  type CanvasLayoutResult,
  clampCanvasZoom,
  computeCanvasLayout,
  deriveCanvasEdgeColor,
  deriveCanvasKindLabel,
} from "./automationCanvasLayout";

function step(
  overrides: Partial<AutomationStepOut> & { id: string; role: string }
): AutomationStepOut {
  return {
    block_id: "block-x",
    position: 0,
    params: {},
    output_key: null,
    container_step_id: null,
    ...overrides,
  } as AutomationStepOut;
}

function bandOf(layout: CanvasLayoutResult, x: number) {
  const band = layout.bands.find((b) => x >= b.x && x < b.x + b.width);
  return band?.id ?? null;
}

// ---------------------------------------------------------------------------
// Overlap invariant — no two node/container
// rects may ever intersect, except a step's own legitimate containment
// inside its OWN (possibly ancestor) `for_each` container. Shared by every
// property-style test below.
// ---------------------------------------------------------------------------

function rectsOverlap(
  a: { x: number; y: number; w: number; h: number },
  b: { x: number; y: number; w: number; h: number }
): boolean {
  return a.x < b.x + b.w && a.x + a.w > b.x && a.y < b.y + b.h && a.y + a.h > b.y;
}

/** True iff `stepId` is `containerId` itself or is (transitively) contained by it — the one case rect containment is EXPECTED, not a bug. */
function belongsToContainer(
  steps: AutomationStepOut[],
  stepId: string,
  containerId: string
): boolean {
  const stepsById = new Map(steps.map((s) => [s.id, s]));
  let current: string | null = stepId;
  const visited = new Set<string>();
  while (current && !visited.has(current)) {
    if (current === containerId) return true;
    visited.add(current);
    current = stepsById.get(current)?.container_step_id ?? null;
  }
  return false;
}

function assertNoOverlaps(steps: AutomationStepOut[], layout: CanvasLayoutResult): void {
  const nodeEntries = [...layout.nodes.entries()];
  const containerEntries = [...layout.containers.entries()];

  for (let i = 0; i < nodeEntries.length; i++) {
    for (let j = i + 1; j < nodeEntries.length; j++) {
      const [idA, rectA] = nodeEntries[i];
      const [idB, rectB] = nodeEntries[j];
      if (rectsOverlap(rectA, rectB)) {
        throw new Error(`node ${idA} overlaps node ${idB}`);
      }
    }
  }
  for (let i = 0; i < containerEntries.length; i++) {
    for (let j = i + 1; j < containerEntries.length; j++) {
      const [idA, rectA] = containerEntries[i];
      const [idB, rectB] = containerEntries[j];
      if (rectsOverlap(rectA, rectB)) {
        throw new Error(`container ${idA} overlaps container ${idB}`);
      }
    }
  }
  for (const [nodeId, nodeRect] of nodeEntries) {
    for (const [containerId, containerRect] of containerEntries) {
      if (belongsToContainer(steps, nodeId, containerId)) continue; // expected containment
      if (rectsOverlap(nodeRect, containerRect)) {
        throw new Error(`node ${nodeId} overlaps unrelated container ${containerId}`);
      }
    }
  }
}

function shuffledCopies(items: AutomationStepOut[]): AutomationStepOut[][] {
  return [
    [...items].reverse(),
    [...items.slice(3), ...items.slice(0, 3)],
    (() => {
      const swapped = [...items];
      [swapped[0], swapped[swapped.length - 1]] = [swapped[swapped.length - 1], swapped[0]];
      return swapped;
    })(),
  ];
}

describe("computeCanvasLayout — band placement (rule 1)", () => {
  const steps: AutomationStepOut[] = [
    step({ id: "trigger", role: "trigger", position: 0 }),
    step({ id: "condition", role: "condition", position: 0 }),
    step({ id: "action", role: "action", position: 0 }),
    step({ id: "delivery", role: "delivery", position: 0 }),
  ];
  const edges: AutomationEdgeOut[] = [];

  it("places each step's node x inside its role's ghost band", () => {
    const layout = computeCanvasLayout(steps, edges);
    expect(bandOf(layout, layout.nodes.get("trigger")?.x as number)).toBe("when");
    expect(bandOf(layout, layout.nodes.get("condition")?.x as number)).toBe("check");
    expect(bandOf(layout, layout.nodes.get("action")?.x as number)).toBe("do");
    expect(bandOf(layout, layout.nodes.get("delivery")?.x as number)).toBe("send");
  });

  it("bands increase left to right in WHEN < CHECK < DO < SEND order", () => {
    const layout = computeCanvasLayout(steps, edges);
    const x = (id: string) => layout.nodes.get(id)?.x as number;
    expect(x("trigger")).toBeLessThan(x("condition"));
    expect(x("condition")).toBeLessThan(x("action"));
    expect(x("action")).toBeLessThan(x("delivery"));
  });

  it("skips a step whose role maps to no known column", () => {
    const layout = computeCanvasLayout(
      [...steps, step({ id: "mystery", role: "mystery", position: 0 })],
      edges
    );
    expect(layout.nodes.has("mystery")).toBe(false);
  });
});

describe("computeCanvasLayout — content-derived band geometry (pin)", () => {
  it("an empty band keeps the mock's own proportion as its floor", () => {
    const layout = computeCanvasLayout([step({ id: "trigger", role: "trigger", position: 0 })], []);
    const check = layout.bands.find((b) => b.id === "check");
    const send = layout.bands.find((b) => b.id === "send");
    expect(check?.width).toBe(CANVAS_BAND_MIN_WIDTHS.check);
    expect(send?.width).toBe(CANVAS_BAND_MIN_WIDTHS.send);
  });

  it("a band with a plain node widens to fit the node's content span + gutter when that exceeds the floor", () => {
    const layout = computeCanvasLayout([step({ id: "trigger", role: "trigger", position: 0 })], []);
    const when = layout.bands.find((b) => b.id === "when");
    expect(when?.width).toBeGreaterThanOrEqual(CANVAS_NODE_X_INSET + CANVAS_NODE_WIDTH);
  });

  it("a band hosting a for_each container widens further to fit the container's own padding", () => {
    const plain = computeCanvasLayout(
      [
        step({ id: "trigger", role: "trigger", position: 0 }),
        step({ id: "condition", role: "condition", position: 0 }),
      ],
      []
    );
    const withLoop = computeCanvasLayout(
      [
        step({ id: "trigger", role: "trigger", position: 0 }),
        step({ id: "loop", role: "for_each", position: 0 }),
      ],
      []
    );
    const plainCheck = plain.bands.find((b) => b.id === "check") as { width: number };
    const loopCheck = withLoop.bands.find((b) => b.id === "check") as { width: number };
    expect(loopCheck.width).toBeGreaterThan(plainCheck.width);
  });

  it("no node ever crosses out of its own band's x-range, on the design's own canonical loop shape", () => {
    // The exact shape the overlap was reproduced on: a
    // for_each (CHECK) with a 3-step body, alongside 4 DO actions.
    const steps: AutomationStepOut[] = [
      step({ id: "trigger", role: "trigger", position: 0 }),
      step({ id: "loop", role: "for_each", position: 0 }),
      step({ id: "body-0", role: "action", position: 0, container_step_id: "loop" }),
      step({ id: "body-1", role: "action", position: 1, container_step_id: "loop" }),
      step({ id: "body-2", role: "action", position: 2, container_step_id: "loop" }),
      step({ id: "do-0", role: "action", position: 0 }),
      step({ id: "do-1", role: "action", position: 1 }),
      step({ id: "do-2", role: "action", position: 2 }),
      step({ id: "do-3", role: "action", position: 3 }),
    ];
    const layout = computeCanvasLayout(steps, []);
    const checkBand = layout.bands.find((b) => b.id === "check") as { x: number; width: number };
    const doBand = layout.bands.find((b) => b.id === "do") as { x: number; width: number };
    const container = layout.containers.get("loop") as { x: number; w: number };
    expect(container.x).toBeGreaterThanOrEqual(checkBand.x);
    expect(container.x + container.w).toBeLessThanOrEqual(checkBand.x + checkBand.width);
    expect(container.x + container.w).toBeLessThanOrEqual(doBand.x);
    for (const id of ["do-0", "do-1", "do-2", "do-3"]) {
      const node = layout.nodes.get(id) as { x: number; w: number };
      expect(node.x).toBeGreaterThanOrEqual(doBand.x);
      expect(node.x + node.w).toBeLessThanOrEqual(doBand.x + doBand.width);
    }
    assertNoOverlaps(steps, layout);
  });
});

describe("computeCanvasLayout — overlap invariant (property-style)", () => {
  it("no two node/container rects intersect across a matrix of shapes, incl. shuffled input", () => {
    const fixtures: AutomationStepOut[][] = [
      // Canonical loop shape, same as above.
      [
        step({ id: "trigger", role: "trigger", position: 0 }),
        step({ id: "loop", role: "for_each", position: 0 }),
        step({ id: "body-0", role: "action", position: 0, container_step_id: "loop" }),
        step({ id: "body-1", role: "condition", position: 1, container_step_id: "loop" }),
        step({ id: "do-0", role: "action", position: 0 }),
        step({ id: "do-1", role: "action", position: 1 }),
        step({ id: "delivery", role: "delivery", position: 0 }),
      ],
      // Two side-by-side (stacked within the same CHECK band) loops.
      [
        step({ id: "trigger", role: "trigger", position: 0 }),
        step({ id: "loop-a", role: "for_each", position: 0 }),
        step({ id: "loop-a-body-0", role: "action", position: 0, container_step_id: "loop-a" }),
        step({ id: "loop-a-body-1", role: "action", position: 1, container_step_id: "loop-a" }),
        step({ id: "loop-b", role: "for_each", position: 1 }),
        step({ id: "loop-b-body-0", role: "delivery", position: 0, container_step_id: "loop-b" }),
        step({ id: "trailing-check", role: "condition", position: 2 }),
      ],
      // A long body (6 members) alongside a normal DO/SEND chain.
      [
        step({ id: "trigger", role: "trigger", position: 0 }),
        step({ id: "loop", role: "for_each", position: 0 }),
        ...Array.from({ length: 6 }, (_, i) =>
          step({ id: `body-${i}`, role: "action", position: i, container_step_id: "loop" })
        ),
        step({ id: "do-0", role: "action", position: 0 }),
        step({ id: "delivery-0", role: "delivery", position: 0 }),
        step({ id: "delivery-1", role: "delivery", position: 1 }),
      ],
    ];

    for (const fixture of fixtures) {
      const baseline = computeCanvasLayout(fixture, []);
      assertNoOverlaps(fixture, baseline);
      for (const permuted of shuffledCopies(fixture)) {
        const layout = computeCanvasLayout(permuted, []);
        assertNoOverlaps(fixture, layout);
      }
    }
  });
});

describe("computeCanvasLayout — vertical order within a band (rule 2)", () => {
  it("stacks same-band steps top to bottom by position, regardless of steps[] array order", () => {
    const inOrder: AutomationStepOut[] = [
      step({ id: "do-0", role: "action", position: 0 }),
      step({ id: "do-1", role: "action", position: 1 }),
      step({ id: "do-2", role: "action", position: 2 }),
    ];
    const shuffled = [inOrder[2], inOrder[0], inOrder[1]];

    for (const list of [inOrder, shuffled]) {
      const layout = computeCanvasLayout(list, []);
      const y0 = layout.nodes.get("do-0")?.y as number;
      const y1 = layout.nodes.get("do-1")?.y as number;
      const y2 = layout.nodes.get("do-2")?.y as number;
      expect(y0).toBeLessThan(y1);
      expect(y1).toBeLessThan(y2);
    }
  });
});

describe("computeCanvasLayout — equal-position tiebreak by id", () => {
  it("breaks a top-level position tie by id, regardless of steps[] array order", () => {
    // Reachable through the app's own logic: `computeNextPosition` numbers
    // per BOARD COLUMN — a condition and a for_each both map to CHECK, so
    // the first of each can both land at position 0.
    const a = step({ id: "aaa-cond", role: "condition", position: 0 });
    const b = step({ id: "zzz-loop", role: "for_each", position: 0 });
    const ordered = [a, b];
    const reversed = [b, a];

    const layoutA = computeCanvasLayout(ordered, []);
    const layoutB = computeCanvasLayout(reversed, []);
    // "aaa-cond" sorts before "zzz-loop" by id — same result regardless of
    // input order.
    expect(layoutA.nodes.get("aaa-cond")?.y).toBe(layoutB.nodes.get("aaa-cond")?.y);
    expect(layoutA.nodes.get("zzz-loop")?.y).toBe(layoutB.nodes.get("zzz-loop")?.y);
    expect(layoutA.nodes.get("aaa-cond")?.y as number).toBeLessThan(
      layoutA.nodes.get("zzz-loop")?.y as number
    );
  });

  it("breaks a loop-body position tie by id, regardless of steps[] array order", () => {
    const loop = step({ id: "loop", role: "for_each", position: 0 });
    const bodyA = step({
      id: "aaa-action",
      role: "action",
      position: 0,
      container_step_id: "loop",
    });
    const bodyB = step({
      id: "zzz-delivery",
      role: "delivery",
      position: 0,
      container_step_id: "loop",
    });
    const ordered = [loop, bodyA, bodyB];
    const reversed = [loop, bodyB, bodyA];

    const layoutA = computeCanvasLayout(ordered, []);
    const layoutB = computeCanvasLayout(reversed, []);
    expect(layoutA.nodes.get("aaa-action")).toEqual(layoutB.nodes.get("aaa-action"));
    expect(layoutA.nodes.get("zzz-delivery")).toEqual(layoutB.nodes.get("zzz-delivery"));
    expect(layoutA.nodes.get("aaa-action")?.y as number).toBeLessThan(
      layoutA.nodes.get("zzz-delivery")?.y as number
    );
  });
});

describe("computeCanvasLayout — determinism / shuffle-invariance", () => {
  it("produces byte-identical rects for every step regardless of steps[] order", () => {
    const steps: AutomationStepOut[] = [
      step({ id: "trigger", role: "trigger", position: 0 }),
      step({ id: "condition", role: "condition", position: 0 }),
      step({ id: "action-0", role: "action", position: 0 }),
      step({ id: "action-1", role: "action", position: 1 }),
      step({ id: "delivery-0", role: "delivery", position: 0 }),
      step({ id: "delivery-1", role: "delivery", position: 1 }),
      step({ id: "loop", role: "for_each", position: 1 }),
      step({ id: "loop-body-0", role: "action", position: 0, container_step_id: "loop" }),
      step({ id: "loop-body-1", role: "condition", position: 1, container_step_id: "loop" }),
    ];
    const edges: AutomationEdgeOut[] = [
      { id: "e0", from_step_id: "trigger", to_step_id: "condition", outcome_key: null },
    ];

    const baseline = computeCanvasLayout(steps, edges);
    for (const permuted of shuffledCopies(steps)) {
      const layout = computeCanvasLayout(permuted, edges);
      expect(layout.width).toBe(baseline.width);
      expect(layout.height).toBe(baseline.height);
      for (const s of steps) {
        expect(layout.nodes.get(s.id)).toEqual(baseline.nodes.get(s.id));
      }
      expect(layout.containers.get("loop")).toEqual(baseline.containers.get("loop"));
    }
  });

  it("is unaffected by the edges array's own order or content (accepted for signature parity only)", () => {
    const steps: AutomationStepOut[] = [
      step({ id: "trigger", role: "trigger", position: 0 }),
      step({ id: "action", role: "action", position: 0 }),
    ];
    const layoutA = computeCanvasLayout(steps, []);
    const layoutB = computeCanvasLayout(steps, [
      { id: "e0", from_step_id: "trigger", to_step_id: "action", outcome_key: null },
      { id: "e1", from_step_id: "action", to_step_id: "trigger", outcome_key: "bogus" },
    ]);
    expect(layoutB.nodes.get("trigger")).toEqual(layoutA.nodes.get("trigger"));
    expect(layoutB.nodes.get("action")).toEqual(layoutA.nodes.get("action"));
  });
});

describe("computeCanvasLayout — loop clustering (rule 3)", () => {
  const loopSteps: AutomationStepOut[] = [
    step({ id: "trigger", role: "trigger", position: 0 }),
    step({ id: "loop", role: "for_each", position: 0 }),
    step({ id: "body-0", role: "action", position: 0, container_step_id: "loop" }),
    // A condition step INSIDE the body — the explicit case this phase's
    // test matrix calls out, since it's the one place a body member's own
    // role (check) differs from the roles typically clustered (action).
    step({ id: "body-1", role: "condition", position: 1, container_step_id: "loop" }),
  ];

  it("stacks body members directly beneath the container, at the SAME x as the container's own node — not their own role's band", () => {
    const layout = computeCanvasLayout(loopSteps, []);
    const loopX = layout.nodes.get("loop")?.x as number;
    const loopY = layout.nodes.get("loop")?.y as number;
    const body0 = layout.nodes.get("body-0") as { x: number; y: number };
    const body1 = layout.nodes.get("body-1") as { x: number; y: number };

    // body-1 is a CONDITION (its own natural band is CHECK) but the
    // container ("loop") sits in CHECK too here, so a naive band-only
    // placement could accidentally coincide — assert the REAL rule (same x
    // as the container, ordered below it) rather than merely "in CHECK".
    expect(body0.x).toBe(loopX);
    expect(body1.x).toBe(loopX);
    expect(body0.y).toBeGreaterThan(loopY);
    expect(body1.y).toBeGreaterThan(body0.y);
  });

  it("clusters an action-role body member at the container's x, not its own natural DO-band x", () => {
    // for_each itself always maps to CHECK (`deriveBoardColumn`), so the
    // container's own x is the CHECK band's — the meaningful assertion is
    // that body-0 (role=action, natural band DO) does NOT end up at the
    // top-level DO band's x, since a naive band-only placement would put it
    // there instead of clustering it with its container.
    const withTopLevelDo: AutomationStepOut[] = [
      ...loopSteps,
      step({ id: "top-level-do", role: "action", position: 0 }),
    ];
    const layout = computeCanvasLayout(withTopLevelDo, []);
    const topLevelDoX = layout.nodes.get("top-level-do")?.x as number;
    const body0X = layout.nodes.get("body-0")?.x as number;
    const loopX = layout.nodes.get("loop")?.x as number;
    expect(body0X).toBe(loopX);
    expect(body0X).not.toBe(topLevelDoX);
  });

  it("computes a container outline rect that encloses the container's own node and every body member", () => {
    const layout = computeCanvasLayout(loopSteps, []);
    const container = layout.containers.get("loop") as {
      x: number;
      y: number;
      w: number;
      h: number;
    };
    const loopNode = layout.nodes.get("loop") as { x: number; y: number; w: number; h: number };
    const body0 = layout.nodes.get("body-0") as { x: number; y: number; w: number; h: number };
    const body1 = layout.nodes.get("body-1") as { x: number; y: number; w: number; h: number };

    for (const rect of [loopNode, body0, body1]) {
      expect(rect.x).toBeGreaterThanOrEqual(container.x);
      expect(rect.x + rect.w).toBeLessThanOrEqual(container.x + container.w);
      expect(rect.y).toBeGreaterThanOrEqual(container.y);
      expect(rect.y + rect.h).toBeLessThanOrEqual(container.y + container.h);
    }
  });

  it("gives a for_each with no body members a small, well-formed container", () => {
    const layout = computeCanvasLayout(
      [
        step({ id: "trigger", role: "trigger", position: 0 }),
        step({ id: "loop", role: "for_each", position: 0 }),
      ],
      []
    );
    const container = layout.containers.get("loop") as {
      x: number;
      y: number;
      w: number;
      h: number;
    };
    expect(container.w).toBeGreaterThan(0);
    expect(container.h).toBeGreaterThan(0);
  });

  it("pushes a later top-level step in the same band below a loop's whole clustered body", () => {
    const withTrailingCheck: AutomationStepOut[] = [
      ...loopSteps,
      step({ id: "trailing-check", role: "condition", position: 1 }),
    ];
    const layout = computeCanvasLayout(withTrailingCheck, []);
    const body1Bottom =
      (layout.nodes.get("body-1") as { y: number; h: number }).y +
      (layout.nodes.get("body-1") as { y: number; h: number }).h;
    const trailingY = layout.nodes.get("trailing-check")?.y as number;
    expect(trailingY).toBeGreaterThan(body1Bottom);
  });
});

describe("computeCanvasLayout — dangling container_step_id", () => {
  it("renders a step with a container_step_id pointing at a NON-EXISTENT step as top-level, matching the Board's fallback", () => {
    const steps: AutomationStepOut[] = [
      step({ id: "trigger", role: "trigger", position: 0 }),
      step({ id: "orphan", role: "action", position: 0, container_step_id: "no-such-step" }),
    ];
    const layout = computeCanvasLayout(steps, []);
    expect(layout.nodes.has("orphan")).toBe(true);
    const orphan = layout.nodes.get("orphan") as { x: number };
    const doBand = layout.bands.find((b) => b.id === "do") as { x: number; width: number };
    expect(orphan.x).toBeGreaterThanOrEqual(doBand.x);
    expect(orphan.x).toBeLessThan(doBand.x + doBand.width);
  });

  it("renders a step whose container_step_id points at a NON-for_each step as top-level too", () => {
    const steps: AutomationStepOut[] = [
      step({ id: "trigger", role: "trigger", position: 0 }),
      step({ id: "action-not-a-loop", role: "action", position: 0 }),
      step({
        id: "orphan",
        role: "delivery",
        position: 0,
        container_step_id: "action-not-a-loop",
      }),
    ];
    const layout = computeCanvasLayout(steps, []);
    expect(layout.nodes.has("orphan")).toBe(true);
    const orphan = layout.nodes.get("orphan") as { x: number };
    const sendBand = layout.bands.find((b) => b.id === "send") as { x: number; width: number };
    expect(orphan.x).toBeGreaterThanOrEqual(sendBand.x);
  });
});

describe("deriveCanvasKindLabel", () => {
  it("matches the handoff's five example kind labels", () => {
    expect(deriveCanvasKindLabel({ role: "trigger" }, { subtype: "scheduled" })).toBe("SCHEDULE");
    expect(deriveCanvasKindLabel({ role: "trigger" }, { subtype: "webhook" })).toBe("WEBHOOK");
    expect(deriveCanvasKindLabel({ role: "condition" }, { subtype: "expression" })).toBe("CHECK");
    expect(deriveCanvasKindLabel({ role: "action" }, { subtype: "ai_step" }, "overdue")).toBe(
      "AI STEP · OVERDUE"
    );
    expect(deriveCanvasKindLabel({ role: "delivery" }, { subtype: "chat" })).toBe(
      "DELIVERY · CHAT"
    );
  });

  it("falls back sensibly when there's no path/subtype context", () => {
    expect(deriveCanvasKindLabel({ role: "action" }, { subtype: "ai_step" }, null)).toBe("AI STEP");
    expect(deriveCanvasKindLabel({ role: "delivery" }, undefined)).toBe("DELIVERY");
    expect(deriveCanvasKindLabel({ role: "trigger" }, { subtype: "unknown" })).toBe("TRIGGER");
    expect(deriveCanvasKindLabel({ role: "for_each" }, undefined)).toBe("LOOP");
  });
});

describe("deriveCanvasEdgeColor — same computePathMembership as the Board", () => {
  const overduePath: AutomationPathOut = {
    id: "path-overdue",
    condition_step_id: "cond",
    outcome_key: "yes",
    name: "overdue",
    color: "#d9b878",
    when: "true",
  };

  it("colors an edge by its TARGET step's resolved path", () => {
    const membership = new Map<string, AutomationPathOut | null>([["target", overduePath]]);
    const color = deriveCanvasEdgeColor({ to_step_id: "target" }, membership);
    expect(color).toBe(resolvePathTone(overduePath.color).swatch);
  });

  it("falls back to the neutral border-strong token when the target has no single-path membership", () => {
    const membership = new Map<string, AutomationPathOut | null>([["target", null]]);
    expect(deriveCanvasEdgeColor({ to_step_id: "target" }, membership)).toBe(
      "var(--color-composer-border-strong)"
    );
    // Not present in the map at all — same fallback.
    expect(deriveCanvasEdgeColor({ to_step_id: "missing" }, new Map())).toBe(
      "var(--color-composer-border-strong)"
    );
  });
});

describe("clampCanvasZoom", () => {
  it("clamps to the [CANVAS_ZOOM_MIN, CANVAS_ZOOM_MAX] range", () => {
    expect(clampCanvasZoom(10)).toBe(CANVAS_ZOOM_MIN);
    expect(clampCanvasZoom(500)).toBe(CANVAS_ZOOM_MAX);
    expect(clampCanvasZoom(CANVAS_ZOOM_MIN)).toBe(CANVAS_ZOOM_MIN);
    expect(clampCanvasZoom(CANVAS_ZOOM_MAX)).toBe(CANVAS_ZOOM_MAX);
  });

  it("snaps to the 10% grid — the bounds are themselves on-grid", () => {
    expect(CANVAS_ZOOM_MIN % 10).toBe(0);
    expect(CANVAS_ZOOM_MAX % 10).toBe(0);
    expect(clampCanvasZoom(87)).toBe(90);
    expect(clampCanvasZoom(84)).toBe(80);
  });

  it("100% is reachable from the floor by repeated +10 steps, and the floor is reachable from 100% by repeated -10 steps", () => {
    let z = CANVAS_ZOOM_MIN;
    const upLadder = [z];
    while (z < 100) {
      z = clampCanvasZoom(z + 10);
      upLadder.push(z);
    }
    expect(upLadder[upLadder.length - 1]).toBe(100);

    z = 100;
    const downLadder = [z];
    while (z > CANVAS_ZOOM_MIN) {
      z = clampCanvasZoom(z - 10);
      downLadder.push(z);
    }
    expect(downLadder[downLadder.length - 1]).toBe(CANVAS_ZOOM_MIN);
  });
});
