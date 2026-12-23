import { describe, expect, it } from "vitest";
import {
  describeRequestPurpose,
  describeRequestSizes,
  describeRequestTitle,
  finalAnswerCallSequence,
  formatRequestContext,
  parseRequestPayload,
} from "./requestContext";

const PAYLOAD = {
  agent_purpose: "tool_loop",
  actor: "subagent",
  model_name: "claude-x-1",
  model_display_name: "Claude X",
  provider: "Anthropic",
  role: "primary",
  call_index: 2,
  final_answer: true,
  system_prompt: "You are the finance persona.",
  tools: [
    {
      name: "lookup",
      description: "Look a city up.",
      parameters_json_schema: { type: "object", properties: { city: { type: "string" } } },
    },
    { name: "ping", description: "", parameters_json_schema: { type: "object", properties: {} } },
  ],
  output_tools: [],
  history: [
    { kind: "user", content: "earlier question" },
    { kind: "assistant", content: "earlier answer" },
  ],
  message: "what is in Oslo?",
  after_message: [
    { kind: "tool_call", tool_name: "lookup", args: { city: "Oslo" } },
    { kind: "retry_feedback", tool_name: "lookup", feedback: "not in the directory" },
    { kind: "tool_return", tool_name: "lookup", content: "Rome: found", chars: 900 },
  ],
  sizes: {
    characters: 1200,
    estimated_tokens: 300,
    context_window: 1000,
    answer_reserve: 100,
    room_tokens: 600,
  },
};

describe("parseRequestPayload", () => {
  it("reads a payload into labelled sections", () => {
    const view = parseRequestPayload(PAYLOAD);
    expect(view).not.toBeNull();
    expect(view?.purpose).toBe("Persona run");
    expect(view?.model).toBe("Claude X");
    expect(view?.identifier).toBe("claude-x-1");
    expect(view?.systemPrompt).toBe("You are the finance persona.");
    expect(view?.tools.map((t) => t.name)).toEqual(["lookup", "ping"]);
    // A tool without parameters has no schema to disclose.
    expect(view?.tools[0].schema).toContain('"city"');
    expect(view?.tools[1].schema).toBe("");
    expect(view?.history.map((e) => e.label)).toEqual(["Employee", "Model"]);
    expect(view?.afterMessage.map((e) => e.label)).toEqual([
      "Model called lookup",
      "Retry feedback for lookup",
      "Result of lookup",
    ]);
    expect(view?.afterMessage[0].text).toBe('{\n  "city": "Oslo"\n}');
    expect(view?.afterMessage[2].text).toContain("[cut; 900 characters in full]");
  });

  it("says so when there is no system prompt, never shows it as empty", () => {
    const none = parseRequestPayload({
      ...PAYLOAD,
      system_prompt: null,
      system_prompt_missing: "none",
    });
    expect(none?.systemPrompt).toBeNull();
    expect(none?.systemPromptMissing).toBe("No system prompt was sent.");
    const unreadable = parseRequestPayload({
      ...PAYLOAD,
      system_prompt: null,
      system_prompt_missing: "unreadable",
    });
    expect(unreadable?.systemPromptMissing).toBe("The system prompt could not be read.");
  });

  it("labels a backup call and survives a bare payload", () => {
    const backup = parseRequestPayload({ ...PAYLOAD, role: "backup", backup_position: 2 });
    expect(backup?.role).toBe("Backup 2");
    const bare = parseRequestPayload({});
    expect(bare?.model).toBe("unknown model");
    expect(bare?.tools).toEqual([]);
    expect(parseRequestPayload(null)).toBeNull();
    expect(parseRequestPayload("text")).toBeNull();
  });
});

describe("parseRequestPayload caching", () => {
  it("reads a payload object once", () => {
    const payload = { ...PAYLOAD };
    expect(parseRequestPayload(payload)).toBe(parseRequestPayload(payload));
  });
});

describe("finalAnswerCallSequence", () => {
  it("picks the newest request of a purpose that can write the answer", () => {
    const events = [
      { event_type: "llm_request_payload", sequence: 1, payload: { final_answer: false } },
      { event_type: "llm_request_payload", sequence: 4, payload: { final_answer: true } },
      { event_type: "llm_response_payload", sequence: 5, payload: { final_answer: true } },
      { event_type: "llm_request_payload", sequence: 7, payload: { final_answer: true } },
    ];
    expect(finalAnswerCallSequence(events)).toBe(7);
    expect(finalAnswerCallSequence(events.slice(0, 1))).toBeNull();
  });
});

describe("text forms", () => {
  it("names purposes, titles and sizes", () => {
    expect(describeRequestPurpose("route")).toBe("Routing");
    expect(describeRequestPurpose("wrapper_discovery")).toBe("Wrapper discovery");
    expect(describeRequestPurpose(undefined)).toBe("Model call");
    const view = parseRequestPayload(PAYLOAD);
    if (!view) throw new Error("no view");
    expect(describeRequestTitle(view, true)).toBe(
      "Persona run · Claude X · call 2 · wrote the answer"
    );
    expect(
      describeRequestSizes(
        view.sizes ?? {
          characters: 0,
          estimatedTokens: 0,
          contextWindow: null,
          answerReserve: null,
          roomTokens: null,
        }
      )
    ).toBe(
      "1,200 characters sent, about 300 tokens; context window 1,000 tokens, about 600 tokens of room left"
    );
    expect(
      describeRequestSizes({
        characters: 4,
        estimatedTokens: 1,
        contextWindow: null,
        answerReserve: null,
        roomTokens: null,
      })
    ).toContain("not recorded");
  });

  it("copies the whole block as readable text", () => {
    const view = parseRequestPayload(PAYLOAD);
    if (!view) throw new Error("no view");
    const text = formatRequestContext(view, true);
    for (const heading of [
      "## Model",
      "## System prompt",
      "## Tools (2)",
      "## History",
      "## This message",
      "## Sizes",
    ]) {
      expect(text).toContain(heading);
    }
    expect(text).toContain("You are the finance persona.");
    expect(text).toContain("- lookup: Look a city up.");
    expect(text).toContain('"city"');
    expect(text).toContain("[Model called lookup]");
    expect(text).toContain("[Result of lookup]");
    expect(text).toContain("This call wrote the final answer.");
    expect(text).not.toContain('{"agent_purpose"');
  });

  it("copies a missing system prompt as such", () => {
    const view = parseRequestPayload({
      ...PAYLOAD,
      system_prompt: null,
      system_prompt_missing: "none",
    });
    if (!view) throw new Error("no view");
    expect(formatRequestContext(view, false)).toContain(
      "## System prompt\nNo system prompt was sent."
    );
  });
});
