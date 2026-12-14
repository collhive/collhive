import { formatCostUsd } from "@collhive/chat-core";
import type { AuditEventResponse } from "@collhive/types";

/** One labelled line of the Event Details panel. */
export interface DetailRow {
  label: string;
  value: string;
  /** Rendered in the monospace face (ids, tool names, JSON). */
  mono?: boolean;
  /** Rendered in the error colour. */
  error?: boolean;
}

export interface DetailSectionData {
  title: string;
  rows: DetailRow[];
}

const PHASE_LABELS: Record<string, string> = {
  routing: "Routing",
  model: "Model call",
  tool: "Tool call",
  answer: "Writing the answer",
  other: "Other",
};

const STATUS_LABELS: Record<string, string> = {
  success: "Success",
  error: "Error",
  rbac_denied: "Access denied",
  policy_blocked: "Blocked by chat policy",
  clarification_requested: "Asked for clarification",
  skill_unavailable: "Skill unavailable",
};

function present(value: string | null | undefined): value is string {
  return value !== null && value !== undefined && value !== "";
}

function isEmptyObject(value: object | null | undefined): boolean {
  return !value || Object.keys(value).length === 0;
}

function tokenSummary(usage: AuditEventResponse["token_usage"]): string | null {
  if (!usage) return null;
  const input = Number(usage.input_tokens ?? 0);
  const output = Number(usage.output_tokens ?? 0);
  if (!input && !output) return null;
  return `${input.toLocaleString()} in / ${output.toLocaleString()} out`;
}

function add(
  rows: DetailRow[],
  label: string,
  value: string | null | undefined,
  rest?: Partial<DetailRow>
) {
  if (present(value)) rows.push({ label, value, ...rest });
}

/**
 * The Event Details panel's sections: What, Outcome, Models and
 * cost, Links. A field that is null (or empty) is left out, and a section with
 * nothing to show is dropped, so an old row (written before the failure columns
 * existed) reads as plainly as a new one.
 */
export function detailSections(e: AuditEventResponse): DetailSectionData[] {
  const what: DetailRow[] = [];
  add(what, "Persona", e.skill_group);
  add(what, "Skill", e.skill_name);
  add(what, "Server", e.mcp_server);
  add(what, "Tool", e.mcp_tool, { mono: true });
  add(what, "Dispatched via", e.dispatch_via);
  if (!isEmptyObject(e.arguments)) {
    add(what, "Arguments", JSON.stringify(e.arguments, null, 2), { mono: true });
  }

  const outcome: DetailRow[] = [];
  add(outcome, "Status", STATUS_LABELS[e.status] ?? e.status);
  add(outcome, "Error code", e.error_code, { mono: true, error: true });
  add(
    outcome,
    "Failed during",
    e.error_phase ? (PHASE_LABELS[e.error_phase] ?? e.error_phase) : null
  );
  add(outcome, "Error type", e.error_type, { mono: true });
  add(outcome, "Summary", e.response_summary);
  if (e.latency_ms !== null && e.latency_ms !== undefined) {
    add(outcome, "Latency", `${e.latency_ms.toLocaleString()} ms`);
  }

  const models: DetailRow[] = [];
  add(models, "Routing model", e.supervisor_model_name);
  add(models, "Answer model", e.subagent_model_name);
  add(models, "Tokens", tokenSummary(e.token_usage));
  if (e.usage_cost) {
    add(
      models,
      "Cost",
      `≈ ${formatCostUsd(e.usage_cost.cost_usd)}${e.usage_cost.partial ? " (partial)" : ""}`
    );
  }

  const links: DetailRow[] = [];
  add(links, "Conversation", e.conversation_id, { mono: true });

  return [
    { title: "What", rows: what },
    { title: "Outcome", rows: outcome },
    { title: "Models and cost", rows: models },
    { title: "Links", rows: links },
  ].filter((s) => s.rows.length > 0);
}
