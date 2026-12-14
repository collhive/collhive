/**
 * Tests for ConsultDivider (the consult_persona handoff's
 * mid-turn "consulting <Persona>…" chip). Pure presentational component (a
 * label/color mapping over `ConsultMarker.status` + `interrupted` + JSX), so
 * a direct render test is appropriate — same shape as RunDivider.test.tsx.
 */
import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import ConsultDivider from "./ConsultDivider";

describe("ConsultDivider", () => {
  it("renders the live 'consulting <Persona>…' label while status is started and not interrupted", () => {
    render(<ConsultDivider personaName="Finance" status="started" interrupted={false} />);
    const el = screen.getByTestId("consult-divider");
    expect(el).toHaveTextContent("consulting Finance…");
    expect(el).toHaveAttribute("data-status", "started");
  });

  it("renders a past-tense 'consulted <Persona>' label on success", () => {
    render(<ConsultDivider personaName="Finance" status="success" interrupted={false} />);
    const el = screen.getByTestId("consult-divider");
    expect(el).toHaveTextContent("consulted Finance");
    expect(el).toHaveAttribute("data-status", "success");
  });

  it("renders the interrupted label — and data-status='interrupted' — when the turn ended with status still 'started'", () => {
    render(<ConsultDivider personaName="Finance" status="started" interrupted={true} />);
    const el = screen.getByTestId("consult-divider");
    expect(el).toHaveTextContent("consulting Finance… interrupted");
    expect(el).toHaveAttribute("data-status", "interrupted");
  });

  it("interrupted takes precedence over a terminal status label if both are somehow set", () => {
    // Not reachable in practice (interrupted is only ever computed for a
    // still-"started" marker — see MessageBubble.tsx's `consultInterrupted`)
    // but the component itself is a total function of its props, so pin it.
    render(<ConsultDivider personaName="Finance" status="success" interrupted={true} />);
    expect(screen.getByTestId("consult-divider")).toHaveTextContent(
      "consulting Finance… interrupted"
    );
  });

  it.each([
    ["limit", "consult with Finance incomplete"],
    ["error", "consult with Finance incomplete"],
    ["rbac_denied", "consult with Finance denied"],
  ] as const)("renders the %s outcome label", (status, expected) => {
    render(<ConsultDivider personaName="Finance" status={status} interrupted={false} />);
    expect(screen.getByTestId("consult-divider")).toHaveTextContent(expected);
  });

  it("never renders a skill name — only the persona/group name it was given (the redaction rule)", () => {
    render(<ConsultDivider personaName="Finance" status="rbac_denied" interrupted={false} />);
    const text = screen.getByTestId("consult-divider").textContent ?? "";
    expect(text).not.toMatch(/skill/i);
  });
});
