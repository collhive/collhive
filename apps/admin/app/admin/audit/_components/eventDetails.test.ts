import type { AuditEventResponse } from "@collhive/types";
import { describe, expect, it } from "vitest";
import { detailSections } from "./eventDetails";

function eventWithCost(cost_usd: string, partial = false): AuditEventResponse {
  return {
    id: "e",
    timestamp: "2026-11-25T00:00:00Z",
    user_id: "u",
    user_role: "user",
    skill_group: null,
    skill_name: null,
    supervisor_model_id: null,
    subagent_model_id: null,
    mcp_server: null,
    mcp_tool: null,
    arguments: null,
    response_summary: null,
    latency_ms: null,
    status: "success",
    usage_cost: { cost_usd, partial },
  };
}

function costLine(e: AuditEventResponse): string | undefined {
  return detailSections(e)
    .flatMap((s) => s.rows)
    .find((r) => r.label === "Cost")?.value;
}

describe("Event Details cost — the portal's one cost formatter", () => {
  it("reads like the Stats table and the Users page", () => {
    expect(costLine(eventWithCost("0.00120000"))).toBe("≈ $0.001");
    expect(costLine(eventWithCost("0.01200000", true))).toBe("≈ $0.012 (partial)");
  });

  it("a real but tiny cost never reads $0", () => {
    expect(costLine(eventWithCost("0.00000040"))).toBe("≈ < $0.001");
  });
});
