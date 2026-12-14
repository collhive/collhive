/**
 * Tests for TracePanel — renders human-readable labels for trace events,
 * hides debug-only payload events, and never leaks the raw event_type slug
 * for a type with known metadata.
 */
import type { TraceEventFrame } from "@collhive/types";
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import TracePanel from "./TracePanel";

function event(overrides: Partial<TraceEventFrame> & { event_type: string }): TraceEventFrame {
  return {
    type: "trace_event",
    sequence: 0,
    actor: "supervisor",
    payload: {},
    ...overrides,
  };
}

describe("TracePanel — a provider refusal", () => {
  it("shows the model, status, code and category, never the raw slug", () => {
    render(
      <TracePanel
        events={[
          event({
            event_type: "llm_refused",
            sequence: 1,
            payload: {
              model: "gemini-3.8-flash",
              model_display_name: "Gemini Flash",
              status_code: 402,
              provider_code: "RESOURCE_EXHAUSTED",
              category: "billing",
              message: "Your prepayment credits are depleted.",
            },
          }),
        ]}
        done={false}
      />
    );
    expect(
      screen.getByText(
        "Gemini Flash refused: billing or credits problem (402 RESOURCE_EXHAUSTED) — Your prepayment credits are depleted."
      )
    ).toBeInTheDocument();
    expect(screen.queryByText("llm_refused")).not.toBeInTheDocument();
  });
});

describe("TracePanel — the models behind the answer", () => {
  it("names the model each step ran on", () => {
    render(
      <TracePanel
        events={[
          event({
            event_type: "llm_step_models",
            sequence: 1,
            payload: {
              purpose: "tool_loop",
              models: [
                {
                  display_name: "Claude Opus 4.7",
                  identifier: "claude-opus-4-7",
                  provider: "Anthropic",
                  role: "primary",
                  calls: 1,
                  retries: 0,
                  failed: true,
                },
                {
                  display_name: "Mistral Large",
                  identifier: "mistral-large-2411",
                  provider: "Mistral",
                  role: "backup",
                  backup_position: 1,
                  via_chain: "EU only",
                  calls: 1,
                  retries: 0,
                  failed: false,
                },
              ],
            },
          }),
        ]}
        done={false}
      />
    );
    expect(
      screen.getByText(
        "Answered by Claude Opus 4.7 (failed) → Mistral Large (backup 1, via chain EU only)"
      )
    ).toBeInTheDocument();
    expect(screen.queryByText("llm_step_models")).not.toBeInTheDocument();
  });

  it("names a switch by display name, not the provider identifier", () => {
    render(
      <TracePanel
        events={[
          event({
            event_type: "llm_fallback",
            sequence: 1,
            payload: {
              from_model: "claude-opus-4-7",
              from_model_display_name: "Claude Opus 4.7",
              to_model: "mistral-large-2411",
              to_model_display_name: "Mistral Large",
              to_backup_position: 1,
              status_code: 503,
              reason: "retry_exhausted",
            },
          }),
        ]}
        done={false}
      />
    );
    expect(
      screen.getByText("Switched from Claude Opus 4.7 to Mistral Large (backup 1)")
    ).toBeInTheDocument();
    expect(screen.queryByText(/mistral-large-2411/)).not.toBeInTheDocument();
  });

  it("labels a regenerated answer instead of showing its raw type", () => {
    render(
      <TracePanel
        events={[
          event({
            event_type: "llm_stream_regenerated",
            sequence: 1,
            payload: {
              reason: "connection_dropped",
              model: "backup",
              from_model: "claude-opus-4-7",
              to_model: "mistral-large-2411",
              to_model_display_name: "Mistral Large",
              status_code: null,
              error: "RemoteProtocolError",
            },
          }),
        ]}
        done={false}
      />
    );
    expect(
      screen.getByText("Regenerated on Mistral Large after a dropped connection")
    ).toBeInTheDocument();
    expect(screen.queryByText("llm_stream_regenerated")).not.toBeInTheDocument();
  });

  it("shows token counts only when the row carries them (a DEBUG turn)", () => {
    const models = [
      {
        display_name: "Claude Opus 4.7",
        identifier: "claude-opus-4-7",
        provider: null,
        role: "primary",
        calls: 1,
        retries: 0,
        failed: false,
      },
    ];
    render(
      <TracePanel
        events={[
          event({
            event_type: "llm_step_models",
            sequence: 1,
            payload: {
              purpose: "route",
              models,
              usage: [{ input_tokens: 900, output_tokens: 12, requests: 1 }],
            },
          }),
          event({
            event_type: "llm_step_models",
            sequence: 2,
            payload: { purpose: "policy_guard", models },
          }),
        ]}
        done={false}
      />
    );
    expect(
      screen.getByText("Routed by Claude Opus 4.7 (900 in / 12 out tokens)")
    ).toBeInTheDocument();
    expect(screen.getByText("Screened by Claude Opus 4.7 (guard)")).toBeInTheDocument();
  });
});

describe("TracePanel", () => {
  it("labels a skipped backup with its model and the reason in words", () => {
    render(
      <TracePanel
        events={[
          event({
            event_type: "llm_fallback_skipped",
            sequence: 1,
            payload: { model: "Mistral Large", reason: "provider_disabled", via_chain: "EU" },
          }),
        ]}
        done={false}
      />
    );

    expect(
      screen.getByText("Skipped Mistral Large (via chain EU, provider disabled)")
    ).toBeInTheDocument();
    expect(screen.queryByText("llm_fallback_skipped")).not.toBeInTheDocument();
  });

  it("renders a human label for step_limit_reached, not the raw slug", () => {
    render(
      <TracePanel
        events={[
          event({
            event_type: "step_limit_reached",
            sequence: 1,
            actor: "supervisor",
            payload: { completed_calls: 5, cap: 5 },
          }),
        ]}
        done={false}
      />
    );

    expect(screen.getByText("Stopped after the 5-step limit")).toBeInTheDocument();
    expect(screen.queryByText("step_limit_reached")).not.toBeInTheDocument();
  });

  it("names the effective hard limit and the soft-limit pause's outcome", () => {
    render(
      <TracePanel
        events={[
          event({
            event_type: "tool_limit_paused",
            sequence: 1,
            actor: "subagent",
            payload: { calls_made: 4, soft_limit: 4, hard_limit: 10, outcome: "continue" },
          }),
          event({
            event_type: "step_limit_reached",
            sequence: 2,
            actor: "supervisor",
            payload: { completed_calls: 10, cap: 10 },
          }),
        ]}
        done={false}
      />
    );

    expect(
      screen.getByText("Paused after 4 tool calls — you chose to continue")
    ).toBeInTheDocument();
    expect(screen.getByText("Stopped after the 10-step limit")).toBeInTheDocument();
    expect(screen.queryByText("tool_limit_paused")).not.toBeInTheDocument();
  });

  it("words the ask_user question and its answer, with no raw event name", () => {
    render(
      <TracePanel
        events={[
          event({
            event_type: "user_choice",
            sequence: 1,
            actor: "supervisor",
            payload: {
              question: "Which contract?",
              options: [],
              multiple: false,
              allow_other: true,
              outcome: "answered",
              answer: ["Contract B"],
              other_text_chars: 0,
            },
          }),
        ]}
        done={false}
      />
    );
    expect(
      screen.getByText("Asked you: Which contract? — you chose Contract B")
    ).toBeInTheDocument();
    expect(screen.queryByText("user_choice")).not.toBeInTheDocument();
  });

  it("says when the employee stopped at the pause, or did not answer", () => {
    render(
      <TracePanel
        events={[
          event({
            event_type: "tool_limit_paused",
            sequence: 1,
            payload: { calls_made: 3, soft_limit: 3, hard_limit: 8, outcome: "stop" },
          }),
          event({
            event_type: "tool_limit_paused",
            sequence: 2,
            payload: { calls_made: 3, soft_limit: 3, hard_limit: 8, outcome: "timeout" },
          }),
        ]}
        done={false}
      />
    );

    expect(screen.getByText("Paused after 3 tool calls — you stopped here")).toBeInTheDocument();
    expect(screen.getByText("Paused after 3 tool calls — no answer, stopped")).toBeInTheDocument();
  });

  it("falls back to generic copy for step_limit_reached when the payload has no cap", () => {
    render(
      <TracePanel
        events={[event({ event_type: "step_limit_reached", sequence: 1, payload: {} })]}
        done={false}
      />
    );

    expect(screen.getByText("Stopped at the step limit")).toBeInTheDocument();
  });

  it("renders a human label for policy_blocked without leaking policy internals", () => {
    render(
      <TracePanel
        events={[
          event({
            event_type: "policy_blocked",
            sequence: 1,
            payload: { reason: "blacklisted topic: legal advice" },
          }),
        ]}
        done={false}
      />
    );

    expect(screen.getByText("Blocked by usage policy")).toBeInTheDocument();
    expect(screen.queryByText("policy_blocked")).not.toBeInTheDocument();
    // The raw guard reason must never reach the DOM.
    expect(screen.queryByText(/blacklisted topic/)).not.toBeInTheDocument();
  });

  it("renders direct_answer visibly with its human label", () => {
    render(
      <TracePanel
        events={[
          event({
            event_type: "direct_answer",
            sequence: 1,
            payload: { reason: "general knowledge question" },
          }),
        ]}
        done={false}
      />
    );

    expect(
      screen.getByText("Answered directly — no tools used (general knowledge question)")
    ).toBeInTheDocument();
    expect(screen.queryByText("direct_answer")).not.toBeInTheDocument();
  });

  it("keeps direct_answer out of HIDDEN_EVENTS — it counts toward the visible event total", () => {
    render(
      <TracePanel
        events={[event({ event_type: "direct_answer", sequence: 1, payload: { reason: "x" } })]}
        done={false}
      />
    );

    expect(screen.getByText("Trace · 1 event")).toBeInTheDocument();
  });

  it("keeps debug-only payload events hidden", () => {
    render(
      <TracePanel
        events={[
          event({
            event_type: "group_routed",
            sequence: 1,
            payload: { persona_id: "p-1", persona_name: "calendar", skill_id: "s-1" },
          }),
          event({
            event_type: "llm_request_payload",
            sequence: 2,
            payload: { system_prompt: "secret", message: "hi" },
          }),
          event({
            event_type: "llm_response_payload",
            sequence: 3,
            payload: { response: "secret-response" },
          }),
        ]}
        done={false}
      />
    );

    // Only the one non-hidden event counts.
    expect(screen.getByText("Trace · 1 event")).toBeInTheDocument();
    expect(screen.queryByText(/secret/)).not.toBeInTheDocument();
  });

  it("still renders known event types unaffected by this change", () => {
    render(
      <TracePanel
        events={[
          event({
            event_type: "group_routed",
            sequence: 1,
            payload: { persona_id: "p-1", persona_name: "calendar", skill_id: "s-1" },
          }),
          event({ event_type: "tool_called", sequence: 2, payload: { tool: "list_events" } }),
        ]}
        done={false}
      />
    );

    expect(screen.getByText("Routed to calendar")).toBeInTheDocument();
    expect(screen.getByText("Called: list_events")).toBeInTheDocument();
  });

  // A service's tool call is labelled with the tool, the service and the outcome.
  it("renders service_call with the tool, the service's name and the outcome, never an admin part", () => {
    render(
      <TracePanel
        events={[
          event({
            event_type: "service_call",
            sequence: 1,
            payload: {
              call_id: "c-1",
              service: "Files",
              tool: "search",
              outcome: "crash",
              duration_ms: 40,
              admin: { crash: { traceback: "SECRET TRACE" }, logs: ["SECRET LOG"] },
            },
          }),
        ]}
        done={false}
      />
    );

    expect(
      screen.getByText("Service call: search on Files — failed with an internal error")
    ).toBeInTheDocument();
    expect(screen.queryByText(/SECRET/)).not.toBeInTheDocument();
  });

  // A service's `context.log` lines exist only in a DEBUG turn's stream.
  it("shows a service's log lines under its row when the turn streamed them (DEBUG only)", () => {
    const { rerender } = render(
      <TracePanel
        events={[
          event({
            event_type: "service_call",
            sequence: 1,
            payload: {
              service: "Files",
              tool: "search",
              outcome: "ok",
              debug: { logs: ["opened the share", "found 2"], logs_dropped: 4 },
            },
          }),
        ]}
        done={false}
      />
    );
    const logs = screen.getByTestId("service-call-logs");
    expect(logs).toHaveTextContent("opened the share");
    expect(logs).toHaveTextContent("found 2");
    expect(logs).toHaveTextContent("... 4 more lines dropped");

    // No debug part (a user without the grant, or a reloaded conversation): nothing.
    rerender(
      <TracePanel
        events={[
          event({
            event_type: "service_call",
            sequence: 1,
            payload: { service: "Files", tool: "search", outcome: "ok" },
          }),
        ]}
        done={false}
      />
    );
    expect(screen.queryByTestId("service-call-logs")).not.toBeInTheDocument();
  });

  // -------------------------------------------------------------------
  // The persona-dispatch trace lines.
  // -------------------------------------------------------------------

  it("renders tool_selected with the tool and its server", () => {
    render(
      <TracePanel
        events={[
          event({
            event_type: "tool_selected",
            sequence: 1,
            payload: { persona_name: "Research", mcp_server: "github", mcp_tool: "search_code" },
          }),
        ]}
        done={false}
      />
    );
    expect(screen.getByText("Using tool: search_code (github)")).toBeInTheDocument();
  });

  // The repeat-call guard's trace line.
  it("renders tool_call_deduplicated per action, never the raw slug", () => {
    const base = { persona_name: "Analyst", mcp_server: "inventory", mcp_tool: "list_items" };
    render(
      <TracePanel
        events={[
          event({
            event_type: "tool_call_deduplicated",
            sequence: 1,
            payload: { ...base, repeat: 2, mutating: false, action: "replayed" },
          }),
          event({
            event_type: "tool_call_deduplicated",
            sequence: 2,
            payload: { ...base, repeat: 3, mutating: false, action: "ended_loop" },
          }),
          event({
            event_type: "tool_call_deduplicated",
            sequence: 3,
            payload: {
              ...base,
              mcp_tool: "create_order",
              repeat: 2,
              mutating: true,
              action: "refused",
            },
          }),
        ]}
        done={false}
      />
    );
    expect(
      screen.getByText("Repeated call — reused the earlier result: list_items")
    ).toBeInTheDocument();
    expect(
      screen.getByText("Repeated call — answering from the results so far: list_items")
    ).toBeInTheDocument();
    expect(screen.getByText("Repeated write not run again: create_order")).toBeInTheDocument();
    expect(screen.queryByText("tool_call_deduplicated")).not.toBeInTheDocument();
  });

  it("says how the answering persona was chosen", () => {
    render(
      <TracePanel
        events={[
          event({
            event_type: "group_routed",
            sequence: 1,
            payload: { persona_id: "p-1", persona_name: "Solo", reason: "single_persona" },
          }),
          event({
            event_type: "group_routed",
            sequence: 2,
            payload: { persona_id: "p-2", persona_name: "Picked", reason: "routed" },
          }),
          event({
            event_type: "group_routed",
            sequence: 3,
            payload: {
              persona_id: "p-3",
              persona_name: "Invoker",
              reason: "skill_invoked",
              skill_id: "s-1",
            },
          }),
        ]}
        done={false}
      />
    );
    expect(screen.getByText("Answering as Solo")).toBeInTheDocument();
    expect(screen.getByText("Routed to Picked")).toBeInTheDocument();
    expect(screen.getByText("Skill invoked — answering as Invoker")).toBeInTheDocument();
  });

  // -------------------------------------------------------------------
  // persona_consulted (the consult_persona handoff's trace
  // line). Previously fell through to the raw event_type slug — these pin
  // the new case arm.
  // -------------------------------------------------------------------

  it("renders the exact success trace line", () => {
    render(
      <TracePanel
        events={[
          event({
            event_type: "persona_consulted",
            sequence: 1,
            payload: {
              target_persona_id: "p-1",
              target_persona_name: "Finance",
              target_skill_id: "s-1",
              status: "success",
              tool_calls: 2,
            },
          }),
        ]}
        done={false}
      />
    );

    expect(
      screen.getByText("consult_persona → Finance · rbac ok · 2 tool calls · your grants apply")
    ).toBeInTheDocument();
    expect(screen.queryByText("persona_consulted")).not.toBeInTheDocument();
  });

  it("singularizes 'tool call' when tool_calls is 1", () => {
    render(
      <TracePanel
        events={[
          event({
            event_type: "persona_consulted",
            sequence: 1,
            payload: {
              target_persona_id: "p-1",
              target_persona_name: "Finance",
              target_skill_id: "s-1",
              status: "success",
              tool_calls: 1,
            },
          }),
        ]}
        done={false}
      />
    );

    expect(
      screen.getByText("consult_persona → Finance · rbac ok · 1 tool call · your grants apply")
    ).toBeInTheDocument();
  });

  it("renders a denied consult with just 'rbac denied' and the persona name — never a skill name", () => {
    render(
      <TracePanel
        events={[
          event({
            event_type: "persona_consulted",
            sequence: 1,
            payload: {
              target_persona_id: "p-1",
              target_persona_name: "Finance",
              target_skill_id: "s-1",
              status: "rbac_denied",
              tool_calls: 0,
            },
          }),
        ]}
        done={false}
      />
    );

    const label = screen.getByText("consult_persona → Finance · rbac denied");
    expect(label).toBeInTheDocument();
    // The payload itself never carries a skill name (the redaction rule)
    // — pin that here too, not just the rendered text, since the payload is
    // the thing an actual denied consult ever produces.
    expect(label.textContent).not.toMatch(/skill/i);
    expect(label).toHaveStyle({ color: "var(--color-error)" });
  });

  it("renders the in-progress ('started') line", () => {
    render(
      <TracePanel
        events={[
          event({
            event_type: "persona_consulted",
            sequence: 1,
            payload: {
              target_persona_id: "p-1",
              target_persona_name: "Finance",
              target_skill_id: "s-1",
              status: "started",
              tool_calls: 0,
            },
          }),
        ]}
        done={false}
      />
    );

    expect(screen.getByText("consult_persona → Finance · in progress")).toBeInTheDocument();
  });

  it.each([
    ["limit", "consult_persona → Finance · budget reached"],
    ["error", "consult_persona → Finance · error"],
  ] as const)("renders the %s outcome line in the error color", (status, expected) => {
    render(
      <TracePanel
        events={[
          event({
            event_type: "persona_consulted",
            sequence: 1,
            payload: {
              target_persona_id: "p-1",
              target_persona_name: "Finance",
              target_skill_id: "s-1",
              status,
              tool_calls: 0,
            },
          }),
        ]}
        done={false}
      />
    );

    const label = screen.getByText(expected);
    expect(label).toBeInTheDocument();
    expect(label).toHaveStyle({ color: "var(--color-error)" });
  });

  it("renders a successful consult's label in the neutral (not error) color", () => {
    render(
      <TracePanel
        events={[
          event({
            event_type: "persona_consulted",
            sequence: 1,
            payload: {
              target_persona_id: "p-1",
              target_persona_name: "Finance",
              target_skill_id: "s-1",
              status: "success",
              tool_calls: 2,
            },
          }),
        ]}
        done={false}
      />
    );

    const label = screen.getByText(
      "consult_persona → Finance · rbac ok · 2 tool calls · your grants apply"
    );
    expect(label).toHaveStyle({ color: "var(--color-text-secondary)" });
  });

  // -------------------------------------------------------------------
  // Routed / rbac payloads name a PERSONA.
  // -------------------------------------------------------------------

  it("renders a routed (group_routed) event from its persona_name", () => {
    render(
      <TracePanel
        events={[
          event({
            event_type: "group_routed",
            sequence: 1,
            payload: {
              persona_id: "p-1",
              persona_name: "Sales Ops",
              persona_icon_url: null,
              skill_id: "s-1",
            },
          }),
        ]}
        done={false}
      />
    );
    expect(screen.getByText("Routed to Sales Ops")).toBeInTheDocument();
  });

  it("renders rbac_denied with the persona name, never the skill name", () => {
    render(
      <TracePanel
        events={[
          event({
            event_type: "rbac_denied",
            sequence: 1,
            payload: { persona_name: "Finance", skill_name: "secret-skill" },
          }),
        ]}
        done={false}
      />
    );
    expect(screen.getByText("Not authorised to use Finance for this action")).toBeInTheDocument();
    expect(screen.queryByText(/secret-skill/)).not.toBeInTheDocument();
  });

  it("says 'Blocked by your security profile' for a profile denial, naming no skill", () => {
    render(
      <TracePanel
        events={[
          event({
            event_type: "rbac_denied",
            sequence: 1,
            payload: { persona_name: "Finance", reason: "security_profile" },
          }),
        ]}
        done={false}
      />
    );
    expect(screen.getByText("Blocked by your security profile")).toBeInTheDocument();
  });

  it("falls back to 'this persona' when an rbac_denied payload has no persona_name", () => {
    render(
      <TracePanel
        events={[event({ event_type: "rbac_denied", sequence: 1, payload: {} })]}
        done={false}
      />
    );
    expect(
      screen.getByText("Not authorised to use this persona for this action")
    ).toBeInTheDocument();
  });

  it("renders a denied rbac_check with the persona name only", () => {
    render(
      <TracePanel
        events={[
          event({
            event_type: "rbac_check",
            sequence: 1,
            payload: { persona_name: "Finance", skill_name: "secret-skill", granted: false },
          }),
        ]}
        done={false}
      />
    );
    expect(screen.getByText("Access denied: Finance")).toBeInTheDocument();
  });
});

describe("TracePanel — retries and the over-cap switch", () => {
  it("shows a retry's facts and the rate-limit headers", () => {
    render(
      <TracePanel
        events={[
          event({
            event_type: "llm_retrying",
            sequence: 1,
            actor: "subagent",
            payload: {
              model_name: "gpt-5",
              model_display_name: "GPT-5",
              status_code: 429,
              error_kind: null,
              attempt: 2,
              max_attempts: 3,
              wait_ms: 17_000,
              retry_after_ms: 17_000,
              wait_source: "retry_after",
              rate_limit: {
                retry_after: "17",
                remaining: { "x-ratelimit-remaining-requests": "0" },
                reset: { "x-ratelimit-reset-requests": "12s" },
              },
            },
          }),
        ]}
      />
    );
    expect(
      screen.getByText(
        "Retrying GPT-5 (rate limited, 429) — attempt 2 of 3, waiting 17 s (Retry-After) · remaining 0 requests, resets in 12 s"
      )
    ).toBeTruthy();
  });

  it("says a switch was over the model's Retry-After limit", () => {
    render(
      <TracePanel
        events={[
          event({
            event_type: "llm_fallback",
            sequence: 2,
            actor: "subagent",
            payload: {
              from_model: "gemini-2.5-pro",
              from_model_display_name: "Gemini 2.5 Pro",
              to_model: "mistral-large-2411",
              to_model_display_name: "Mistral Large",
              to_backup_position: 1,
              status_code: 429,
              reason: "retry_after_exceeds_cap",
              requested_wait_ms: 7_200_000,
              via_chain: null,
            },
          }),
        ]}
      />
    );
    expect(
      screen.getByText(
        "Provider asked to wait 2 h — over Gemini 2.5 Pro's limit; switched to Mistral Large (backup 1)"
      )
    ).toBeTruthy();
  });
});

describe("TracePanel — a tool result cut before the model saw it", () => {
  it("notes the sent and full sizes on the tool_result row", () => {
    render(
      <TracePanel
        events={[
          event({
            event_type: "tool_result",
            sequence: 1,
            payload: {
              result: { stdout: "the full result stays in the row" },
              model_cut: { call: "c1", sent_chars: 16384, full_chars: 1056768 },
            },
          }),
        ]}
        done={false}
      />
    );
    expect(
      screen.getByText("Tool result received — sent to the model cut to 16.0 KB of 1032.0 KB")
    ).toBeInTheDocument();
  });

  it("keeps the plain line for a result sent whole", () => {
    render(
      <TracePanel
        events={[event({ event_type: "tool_result", sequence: 1, payload: { result: "ok" } })]}
        done={false}
      />
    );
    expect(screen.getByText("Tool result received")).toBeInTheDocument();
  });

  it("notes a cut consulted answer on the persona_consulted row", () => {
    render(
      <TracePanel
        events={[
          event({
            event_type: "persona_consulted",
            sequence: 1,
            payload: {
              target_persona_id: "p1",
              target_persona_name: "Finance",
              status: "success",
              tool_calls: 0,
              model_cut: { call: "c2", sent_chars: 4096, full_chars: 78000 },
            },
          }),
        ]}
        done={false}
      />
    );
    expect(
      screen.getByText(
        "consult_persona → Finance · rbac ok · 0 tool calls · your grants apply · answer sent to the model cut to 4.0 KB of 76.2 KB"
      )
    ).toBeInTheDocument();
  });
});

describe("TracePanel — a granted access check merged into its row", () => {
  const events = [
    event({
      event_type: "tool_selected",
      sequence: 1,
      payload: { persona_name: "Finance", mcp_server: "erp", mcp_tool: "list_invoices" },
    }),
    event({
      event_type: "rbac_check",
      sequence: 2,
      payload: { persona_name: "Finance", mcp_tool: "list_invoices", granted: true },
    }),
    event({
      event_type: "rbac_check",
      sequence: 3,
      payload: { persona_name: "Finance", granted: false },
    }),
  ];

  it("draws no row of its own; the call row carries a check named 'Access granted'", () => {
    render(<TracePanel events={events} done={true} />);
    // done collapses the panel; open it.
    return userEvent.click(screen.getByText(/view full trace/)).then(() => {
      expect(screen.queryByText(/^Access granted:/)).not.toBeInTheDocument();
      const row = screen.getByText("Using tool: list_invoices (erp)").parentElement as HTMLElement;
      expect(within(row).getByText(/^Access granted,/)).toBeInTheDocument();
    });
  });

  it("keeps a denied check as its own row, with no check mark", async () => {
    render(<TracePanel events={events} done={true} />);
    await userEvent.click(screen.getByText(/view full trace/));
    const denied = screen.getByText("Access denied: Finance").parentElement as HTMLElement;
    expect(within(denied).queryByText(/^Access granted,/)).not.toBeInTheDocument();
    expect(screen.getAllByText(/^Access granted,/)).toHaveLength(1);
  });

  it("counts the rendered rows in the header", () => {
    render(<TracePanel events={events} done={true} />);
    expect(screen.getByText("Trace · 2 events")).toBeInTheDocument();
  });

  it("still copies every event, the granted check included", async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.assign(navigator, { clipboard: { writeText } });
    render(<TracePanel events={events} done={true} />);
    await userEvent.click(screen.getByRole("button", { name: "Copy full trace" }));
    const copied = JSON.parse(writeText.mock.calls[0][0]) as TraceEventFrame[];
    expect(copied).toHaveLength(3);
    expect(copied[1].payload).toMatchObject({ granted: true });
  });

  it("renders an unpaired grant exactly as before", () => {
    render(
      <TracePanel
        events={[
          event({
            event_type: "rbac_check",
            sequence: 1,
            payload: { skill_name: "Invoices", granted: true },
          }),
        ]}
        done={false}
      />
    );
    expect(screen.getByText("Access granted: Invoices")).toBeInTheDocument();
  });

  it("does not mark a row next to a denied check for the same persona", async () => {
    render(
      <TracePanel
        events={[
          event({
            event_type: "rbac_check",
            sequence: 1,
            payload: { persona_name: "Finance", granted: false },
          }),
          event({
            event_type: "group_routed",
            sequence: 2,
            payload: { persona_name: "Finance", reason: "routed" },
          }),
        ]}
        done={false}
      />
    );
    expect(screen.getByText("Access denied: Finance")).toBeInTheDocument();
    const row = screen.getByText("Routed to Finance").parentElement as HTMLElement;
    expect(within(row).queryByText(/^Access granted,/)).not.toBeInTheDocument();
  });

  it("copies the folded grant with the row's event", async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.assign(navigator, { clipboard: { writeText } });
    render(<TracePanel events={events} done={true} />);
    await userEvent.click(screen.getByText(/view full trace/));
    const row = screen.getByText("Using tool: list_invoices (erp)").parentElement as HTMLElement;
    await userEvent.click(within(row).getByRole("button", { name: "Copy event" }));
    const copied = JSON.parse(writeText.mock.calls[0][0]) as TraceEventFrame[];
    expect(copied.map((e) => e.event_type)).toEqual(["tool_selected", "rbac_check"]);
  });
});

describe("TracePanel — the history a call was sent", () => {
  const payload = {
    call: "persona_run",
    messages_sent: 38,
    messages_available: 120,
    estimated_tokens: 14_200,
    room_tokens: 180_000,
    ratio: 4,
    ratio_source: "default",
    model: "Claude Sonnet",
    model_identifier: "claude-sonnet",
    trimmed: false,
  };

  it("reads the messages, size, model and room, never the raw slug", () => {
    render(
      <TracePanel
        events={[event({ event_type: "history_fit", sequence: 1, payload })]}
        done={false}
      />
    );
    expect(
      screen.getByText("History: 38 of 120 messages (≈14k tokens) · Claude Sonnet · room 180k")
    ).toBeInTheDocument();
    expect(screen.queryByText("history_fit")).not.toBeInTheDocument();
  });

  it("says when it was trimmed to fit, and when the model has no window recorded", () => {
    render(
      <TracePanel
        events={[
          event({ event_type: "history_fit", sequence: 1, payload: { ...payload, trimmed: true } }),
          event({
            event_type: "history_fit",
            sequence: 2,
            payload: { ...payload, call: "routing", room_tokens: null },
          }),
        ]}
        done={false}
      />
    );
    expect(screen.getByText(/room 180k · trimmed to fit$/)).toBeInTheDocument();
    expect(
      screen.getByText(/History \(routing\).*no window recorded, cap only$/)
    ).toBeInTheDocument();
  });
});

describe("TracePanel - the rolling summary rows", () => {
  it("reads what was folded and how big the summary is, never a raw event name", () => {
    render(
      <TracePanel
        events={[
          event({
            event_type: "conversation_summarised",
            sequence: 1,
            payload: {
              call: "persona_run",
              scope: "conversation",
              from_sequence: 1,
              through_sequence: 40,
              messages_summarised: 40,
              batches: 1,
              input_tokens_estimate: 10_400,
              summary_tokens_before: 0,
              summary_tokens_after: 900,
              first: true,
              reactive: false,
              model: "Claude Haiku",
            },
          }),
          event({
            event_type: "conversation_summary_failed",
            sequence: 2,
            payload: {
              call: "persona_run",
              scope: "conversation",
              reason: "model_error",
              from_sequence: 1,
              through_sequence: 9,
              reactive: false,
            },
          }),
        ]}
        done={false}
      />
    );
    expect(
      screen.getByText(
        "Summarised 40 older messages (≈10k tokens) into a ≈900-token summary · Claude Haiku"
      )
    ).toBeInTheDocument();
    expect(
      screen.getByText("Summary not updated: the model failed - older messages were left out")
    ).toBeInTheDocument();
    expect(screen.queryByText("conversation_summarised")).not.toBeInTheDocument();
  });
});

describe("TracePanel - a compacted tool result", () => {
  it("reads the tool and its size, never a raw event name or any result text", () => {
    render(
      <TracePanel
        events={[
          event({
            event_type: "tool_result_compacted",
            sequence: 1,
            payload: {
              tool: "inspect.py",
              tool_call_id: "call_1",
              call: "c1",
              full_chars: 12288,
              sent_chars: 12288,
              stub_chars: 90,
              estimated_tokens: 9000,
              threshold_tokens: 8400,
            },
          }),
        ]}
        done={false}
      />
    );
    expect(
      screen.getByText("Compacted the output of `inspect.py` (12.0 KB, already read)")
    ).toBeInTheDocument();
    expect(screen.queryByText("tool_result_compacted")).not.toBeInTheDocument();
  });
});

describe("TracePanel - a tool call's arguments", () => {
  const calledArgs = { url: "https://rdap.org/domain/example.com", max_chars: 2000 };

  function called(args: Record<string, unknown>, extra: Record<string, unknown> = {}) {
    return event({
      event_type: "tool_called",
      sequence: 1,
      actor: "subagent",
      payload: { tool: "fetch_page", arguments: args, ...extra },
    });
  }

  it("draws the arguments, the write flag and the no-card note on the row", () => {
    render(
      <TracePanel
        events={[called(calledArgs, { mutating: true, ask_skipped: "workspace" })]}
        done={false}
      />
    );
    expect(
      screen.getByText(
        "Called: fetch_page · url=https://rdap.org/domain/example.com max_chars=2000 · write · no card (workspace)"
      )
    ).toBeInTheDocument();
  });

  it("leaves a call with no arguments exactly as it was, with no disclosure", () => {
    render(<TracePanel events={[called({})]} done={false} />);
    expect(screen.getByText("Called: fetch_page")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Show arguments" })).not.toBeInTheDocument();
  });

  it("falls back to the plain label on malformed arguments", () => {
    render(
      <TracePanel
        events={[
          event({
            event_type: "tool_called",
            sequence: 1,
            payload: { tool: "fetch_page", arguments: "nope" },
          }),
        ]}
        done={false}
      />
    );
    expect(screen.getByText("Called: fetch_page")).toBeInTheDocument();
  });

  it("opens and closes the full pretty arguments with an aria-expanded button", async () => {
    render(<TracePanel events={[called({ ...calledArgs, api_key: "sekret" })]} done={false} />);
    const button = screen.getByRole("button", { name: "Show arguments" });
    expect(button).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByTestId("tool-call-arguments")).not.toBeInTheDocument();

    await userEvent.click(button);
    const open = screen.getByRole("button", { name: "Hide arguments" });
    expect(open).toHaveAttribute("aria-expanded", "true");
    const block = screen.getByTestId("tool-call-arguments");
    expect(block.textContent).toBe(
      '{\n  "url": "https://rdap.org/domain/example.com",\n  "max_chars": 2000,\n  "api_key": "••••"\n}'
    );
    expect(block.textContent).not.toContain("sekret");

    await userEvent.click(open);
    expect(screen.queryByTestId("tool-call-arguments")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Show arguments" })).toHaveAttribute(
      "aria-expanded",
      "false"
    );
  });

  it("is keyboard reachable", async () => {
    render(<TracePanel events={[called(calledArgs)]} done={false} />);
    await userEvent.tab(); // the trace toggle
    await userEvent.tab(); // Copy full trace
    await userEvent.tab();
    expect(screen.getByRole("button", { name: "Show arguments" })).toHaveFocus();
    await userEvent.keyboard("{Enter}");
    expect(screen.getByTestId("tool-call-arguments")).toBeInTheDocument();
  });

  it("draws a tool_confirm row's arguments and disclosure too", async () => {
    render(
      <TracePanel
        events={[
          event({
            event_type: "tool_confirm",
            sequence: 1,
            payload: { tool: "transfer", outcome: "approved", arguments: { amount: 5, to: "bob" } },
          }),
        ]}
        done={false}
      />
    );
    expect(screen.getByText("Tool approved: transfer · amount=5 to=bob")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Show arguments" }));
    expect(screen.getByTestId("tool-call-arguments").textContent).toBe(
      '{\n  "amount": 5,\n  "to": "bob"\n}'
    );
  });

  it("does not give a deduplicated call arguments it does not have", () => {
    render(
      <TracePanel
        events={[
          event({
            event_type: "tool_call_deduplicated",
            sequence: 1,
            payload: { mcp_tool: "fetch_page", action: "reused", arguments: { a: 1 } },
          }),
        ]}
        done={false}
      />
    );
    expect(screen.queryByRole("button", { name: "Show arguments" })).not.toBeInTheDocument();
  });

  it("Copy event still copies the payload as recorded, secrets included", async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.assign(navigator, { clipboard: { writeText } });
    const ev = called({ api_key: "sekret", url: "u" }, { mutating: true });
    render(<TracePanel events={[ev]} done={false} />);
    await userEvent.click(screen.getByRole("button", { name: "Copy event" }));
    expect(writeText).toHaveBeenCalledWith(JSON.stringify(ev, null, 2));
  });
});

describe("TracePanel — each row's own date and time", () => {
  // A local-time constructor keeps the expected text timezone-independent.
  const TS = new Date(2026, 10, 12, 14, 7, 32).toISOString();
  const TOOL = { persona_name: "P", mcp_server: "erp", mcp_tool: "get_x" };
  const TEXT = "12 Nov 2026, 14:07:32";

  function iconOf(label: string): HTMLElement {
    const row = screen.getByText(label).parentElement as HTMLElement;
    return row.querySelector("svg")?.parentElement as HTMLElement;
  }

  it("titles the icon (only) with the row's date and time and exposes it as hidden text", () => {
    render(
      <TracePanel
        events={[event({ event_type: "tool_selected", sequence: 1, payload: TOOL, ts: TS })]}
        done={false}
      />
    );
    const icon = iconOf("Using tool: get_x (erp)");
    expect(icon).toHaveAttribute("title", TEXT);
    expect(within(icon).getByText(`${TEXT},`, { exact: false })).toBeInTheDocument();
    // The row itself carries no title of its own.
    expect(icon.parentElement).not.toHaveAttribute("title");
  });

  it("renders nothing at all for a row without a timestamp", () => {
    render(
      <TracePanel
        events={[event({ event_type: "tool_selected", sequence: 1, payload: TOOL })]}
        done={false}
      />
    );
    const icon = iconOf("Using tool: get_x (erp)");
    expect(icon).not.toHaveAttribute("title");
    expect(icon.querySelector("span")).toBeNull();
  });

  it("keeps the arrival order whatever the timestamps say", () => {
    const later = new Date(2026, 10, 12, 14, 9, 0).toISOString();
    render(
      <TracePanel
        events={[
          event({
            event_type: "tool_selected",
            sequence: 1,
            payload: { ...TOOL, mcp_tool: "first" },
            ts: later,
          }),
          event({
            event_type: "tool_selected",
            sequence: 2,
            payload: { ...TOOL, mcp_tool: "second" },
            ts: TS,
          }),
        ]}
        done={false}
      />
    );
    const labels = screen.getAllByText(/^Using tool:/).map((n) => n.textContent);
    expect(labels).toEqual(["Using tool: first (erp)", "Using tool: second (erp)"]);
  });

  it("Copy full trace and Copy event now include ts", async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.assign(navigator, { clipboard: { writeText } });
    render(
      <TracePanel
        events={[event({ event_type: "tool_selected", sequence: 1, payload: TOOL, ts: TS })]}
        done={false}
      />
    );
    await userEvent.click(screen.getByRole("button", { name: "Copy full trace" }));
    expect(JSON.parse(writeText.mock.calls[0][0])[0].ts).toBe(TS);
    const row = screen.getByText("Using tool: get_x (erp)").parentElement as HTMLElement;
    await userEvent.click(within(row).getByRole("button", { name: "Copy event" }));
    expect(JSON.parse(writeText.mock.calls[1][0]).ts).toBe(TS);
  });
});
