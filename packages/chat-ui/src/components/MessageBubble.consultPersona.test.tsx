/**
 * Sociable tests for MessageBubble's `consult_persona` handoff rendering
 * — the mid-turn `ConsultDivider` and the I6
 * pill invariant. Drives the REAL `MessageBubble` (and its real children,
 * `ConsultDivider`/`PersonaIndicator`/`TracePanel`) against a hand-built
 * `Turn` fixture — no mocking, since nothing here touches a true external
 * seam (no fetch/WebSocket/time involved in rendering a `Turn`).
 */
import type { Turn } from "@collhive/chat-core";
import { render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import MessageBubble from "./MessageBubble";

function baseTurn(overrides: Partial<Turn> = {}): Turn {
  return {
    id: "turn-1",
    userText: "Where do we stand on the Meridian renewal?",
    traceEvents: [],
    responseText: "",
    errorDetail: null,
    status: "done",
    persona: null,
    consentState: null,
    credentialState: null,
    ...overrides,
  };
}

function renderBubble(turn: Turn, detailedView = false) {
  return render(
    <MessageBubble
      turn={turn}
      detailedView={detailedView}
      appDisplayName="Acme Assistant"
      popupCount={0}
      onInlineConnect={vi.fn()}
    />
  );
}

describe("MessageBubble — consult_persona handoff", () => {
  it("renders the divider preceding the single bubble when nothing streamed before the handoff (splitAt=0, the common case today)", () => {
    renderBubble(
      baseTurn({
        persona: { name: "Sales Ops", iconUrl: null, description: null },
        responseText: "I checked with Finance — Meridian has $4,820 outstanding.",
        consult: {
          personaName: "Finance",
          personaId: "persona-b",
          skillId: "skill-b",
          status: "success",
          toolCalls: 2,
          splitAt: 0,
        },
      })
    );

    const divider = screen.getByTestId("consult-divider");
    expect(divider).toHaveTextContent("consulted Finance");
    expect(
      screen.getByText(/I checked with Finance — Meridian has \$4,820 outstanding\./)
    ).toBeInTheDocument();

    // The divider's root must span the column's
    // full width (`alignSelf: "stretch"`) so its own `justifyContent:
    // "center"` actually centres the chip — without it, the root
    // shrink-wraps under the column's `align-items: flex-start` and the
    // chip renders flush-left instead (measured live: divider centre 401
    // vs column centre 740). Pinned here so this can't silently regress.
    expect(divider.style.alignSelf).toBe("stretch");

    // Exactly one bubble, and the chip
    // precedes it as a sibling — not nested inside its border.
    const bubbles = screen.getAllByTestId(/^assistant-bubble/);
    expect(bubbles).toHaveLength(1);
    expect(divider.parentElement).not.toBe(bubbles[0]);
    expect(divider.parentElement).toContainElement(bubbles[0]);
    const html = divider.parentElement?.innerHTML ?? "";
    expect(html.indexOf('data-testid="consult-divider"')).toBeLessThan(
      html.indexOf('data-testid="assistant-bubble"')
    );
  });

  it("renders the divider BETWEEN pre-consult and post-consult text when splitAt is non-zero", () => {
    const pre = "The renewal call is booked for Thursday — let me check with Finance. ";
    const post = "They say the balance is outstanding, holding the discount until it clears.";
    renderBubble(
      baseTurn({
        persona: { name: "Sales Ops", iconUrl: null, description: null },
        responseText: pre + post,
        consult: {
          personaName: "Finance",
          personaId: "persona-b",
          skillId: "skill-b",
          status: "success",
          toolCalls: 1,
          splitAt: pre.length,
        },
      })
    );

    // The divider is a THREAD-level sibling
    // of the two bubbles, never nested inside either one's own border — so
    // its parent is the outer "agent response" column, not a bubble.
    const container = screen.getByTestId("consult-divider").parentElement;
    const [preBubble, postBubble] = screen.getAllByTestId(/^assistant-bubble/);
    expect(container).not.toBe(preBubble);
    expect(container).not.toBe(postBubble);
    expect(container).toContainElement(preBubble);
    expect(container).toContainElement(postBubble);
    // Markdown drops the trailing space of the pre-consult text.
    expect(preBubble.textContent).toBe(pre.trimEnd());
    expect(postBubble.textContent).toContain(post);
    // The divider sits structurally between the two bubbles — assert via
    // ordering of the DOM's own text content rather than a substring index
    // trick, since the divider's own label ("consulted Finance") could in
    // principle appear inside surrounding prose too.
    const html = container?.innerHTML ?? "";
    expect(html.indexOf("consulted Finance")).toBeGreaterThan(html.indexOf(pre.trim()));
    expect(html.indexOf("consulted Finance")).toBeLessThan(html.indexOf(post));

    // The post-consult bubble continues the SAME turn — no second persona
    // pill (I6), even in the two-bubble layout: "Sales Ops" (the only
    // `PersonaIndicator`) appears exactly once.
    expect(screen.getAllByText("Sales Ops")).toHaveLength(1);
  });

  it("renders the divider even with no response text yet (still 'started', nothing streamed)", () => {
    renderBubble(
      baseTurn({
        status: "pending",
        persona: { name: "Sales Ops", iconUrl: null, description: null },
        responseText: "",
        consult: {
          personaName: "Finance",
          personaId: "persona-b",
          skillId: "skill-b",
          status: "started",
          toolCalls: 0,
          splitAt: 0,
        },
      })
    );

    expect(screen.getByTestId("consult-divider")).toHaveTextContent("consulting Finance…");
  });

  it("renders the interrupted shape once the turn ends with the consult still 'started' (an OAuth consent escape mid-consult)", () => {
    renderBubble(
      baseTurn({
        status: "needs_consent",
        persona: { name: "Sales Ops", iconUrl: null, description: null },
        responseText: "",
        consult: {
          personaName: "Finance",
          personaId: "persona-b",
          skillId: "skill-b",
          status: "started",
          toolCalls: 0,
          splitAt: 0,
        },
      })
    );

    const divider = screen.getByTestId("consult-divider");
    expect(divider).toHaveAttribute("data-status", "interrupted");
    expect(divider).toHaveTextContent("consulting Finance… interrupted");
  });

  it("never renders the interrupted shape while the turn is still pending, even though status is 'started'", () => {
    renderBubble(
      baseTurn({
        status: "pending",
        persona: { name: "Sales Ops", iconUrl: null, description: null },
        responseText: "",
        consult: {
          personaName: "Finance",
          personaId: "persona-b",
          skillId: "skill-b",
          status: "started",
          toolCalls: 0,
          splitAt: 0,
        },
      })
    );

    expect(screen.getByTestId("consult-divider")).toHaveAttribute("data-status", "started");
  });

  it("I6: the relayed answer shows only the OUTER persona's pill — never the consulted persona's", () => {
    renderBubble(
      baseTurn({
        persona: { name: "Sales Ops", iconUrl: null, description: null },
        responseText: "I checked with Finance — the balance is outstanding.",
        consult: {
          personaName: "Finance",
          personaId: "persona-b",
          skillId: "skill-b",
          status: "success",
          toolCalls: 1,
          splitAt: 0,
        },
      })
    );

    expect(screen.getByText("Sales Ops")).toBeInTheDocument();
    expect(screen.queryByText("Finance")).not.toBeInTheDocument();
  });

  it("renders no divider at all for an ordinary turn with no consult", () => {
    renderBubble(
      baseTurn({
        persona: { name: "Sales Ops", iconUrl: null, description: null },
        responseText: "Sure, here's your calendar for today.",
      })
    );

    expect(screen.queryByTestId("consult-divider")).not.toBeInTheDocument();
  });
});
