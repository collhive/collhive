import type { TraceEventFrame } from "@collhive/types";
import { describe, expect, it } from "vitest";
import { mergeGrantedChecks } from "./traceGrants";

let seq = 0;
function ev(event_type: string, payload: Record<string, unknown>): TraceEventFrame {
  return {
    type: "trace_event",
    sequence: ++seq,
    actor: "subagent",
    event_type,
    payload,
  } as unknown as TraceEventFrame;
}
const toolSel = (persona: string, tool: string) =>
  ev("tool_selected", { persona_name: persona, mcp_server: "s", mcp_tool: tool });
const toolGrant = (persona: string, tool: string) =>
  ev("rbac_check", { persona_name: persona, mcp_tool: tool, granted: true });
const summary = (rows: ReturnType<typeof mergeGrantedChecks>) =>
  rows.map((r) => `${r.event.event_type}${r.accessGranted ? "+" : ""}`);

describe("mergeGrantedChecks", () => {
  it("merges a tool grant into the earlier tool_selected", () => {
    const rows = mergeGrantedChecks([toolSel("P", "a"), toolGrant("P", "a")]);
    expect(summary(rows)).toEqual(["tool_selected+"]);
  });

  it("merges a skill grant into the earlier skill_selected", () => {
    const rows = mergeGrantedChecks([
      ev("skill_selected", { skill_name: "Invoices" }),
      ev("rbac_check", { skill_name: "Invoices", granted: true }),
    ]);
    expect(summary(rows)).toEqual(["skill_selected+"]);
  });

  it("merges a persona grant into the LATER group_routed", () => {
    const rows = mergeGrantedChecks([
      ev("rbac_check", { persona_name: "Finance", granted: true }),
      ev("group_routed", { persona_name: "Finance", reason: "single_persona" }),
    ]);
    expect(summary(rows)).toEqual(["group_routed+"]);
  });

  it("pairs interleaved parallel calls by identity", () => {
    const a = toolSel("P", "a");
    const b = toolSel("P", "b");
    const rows = mergeGrantedChecks([a, b, toolGrant("P", "a"), toolGrant("P", "b")]);
    expect(summary(rows)).toEqual(["tool_selected+", "tool_selected+"]);
    const lone = mergeGrantedChecks([a, b, toolGrant("P", "a")]);
    expect(summary(lone)).toEqual(["tool_selected+", "tool_selected"]);
  });

  it("does not pair a grant with a tool of another persona", () => {
    const rows = mergeGrantedChecks([toolSel("P", "a"), toolGrant("Q", "a")]);
    expect(summary(rows)).toEqual(["tool_selected", "rbac_check"]);
  });

  it("pairs the same tool called twice one-to-one", () => {
    const rows = mergeGrantedChecks([
      toolSel("P", "a"),
      toolSel("P", "a"),
      toolGrant("P", "a"),
      toolGrant("P", "a"),
    ]);
    expect(summary(rows)).toEqual(["tool_selected+", "tool_selected+"]);
  });

  it("never merges a denied check, even next to a row it could match", () => {
    const rows = mergeGrantedChecks([
      ev("rbac_check", { persona_name: "Finance", granted: false }),
      ev("group_routed", { persona_name: "Finance", reason: "routed" }),
    ]);
    expect(summary(rows)).toEqual(["rbac_check", "group_routed"]);
    expect(rows[1].accessGranted).toBe(false);
  });

  it("carries the folded grant event on the row", () => {
    const g = toolGrant("P", "a");
    const rows = mergeGrantedChecks([toolSel("P", "a"), g]);
    expect(rows[0].grant).toBe(g);
  });

  it("keeps a denied check as its own row between two granted ones", () => {
    const denied = ev("rbac_check", { persona_name: "P", granted: false });
    const rows = mergeGrantedChecks([
      toolSel("P", "a"),
      toolGrant("P", "a"),
      denied,
      toolSel("P", "b"),
      toolGrant("P", "b"),
    ]);
    expect(summary(rows)).toEqual(["tool_selected+", "rbac_check", "tool_selected+"]);
    expect(rows[1].event).toBe(denied);
    expect(rows[1].accessGranted).toBe(false);
  });

  it("leaves an unpaired grant as a row", () => {
    expect(summary(mergeGrantedChecks([toolGrant("P", "a")]))).toEqual(["rbac_check"]);
  });

  it("leaves a grant whose name matches no row as a row", () => {
    const rows = mergeGrantedChecks([
      ev("skill_selected", { skill_name: "A" }),
      ev("rbac_check", { skill_name: "B", granted: true }),
    ]);
    expect(summary(rows)).toEqual(["skill_selected", "rbac_check"]);
  });

  it("does not mutate or drop unrelated events", () => {
    const events = [ev("tool_called", { tool: "x" })];
    expect(mergeGrantedChecks(events).map((r) => r.event)).toEqual(events);
  });
});
