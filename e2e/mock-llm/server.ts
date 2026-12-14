/**
 * A tiny, deterministic, OpenAI-compatible chat-completions mock server. It exists so a browser-level e2e spec can
 * drive a REAL assistant/chat turn through the REAL backend without paying
 * for a real LLM call: register this server as an `llm_provider` (the
 * `base_url` column already exists — see `backend/providers/registry.py`),
 * point whichever `system_config` model field the turn under test resolves
 * at a model on that provider, and the backend talks to "a provider"
 * exactly as it always does. The backend is UNMODIFIED.
 *
 * Root-level, not under `apps/admin/`, because it is explicitly SHARED —
 * `apps/admin`'s admin harness is the first consumer, and
 * `apps/web`'s chat-shell harness is the second. See
 * `docs/claude-roles/CLAUDE-CODER.md`'s e2e section for how a spec scripts it.
 *
 * Wire protocol, confirmed empirically against this repo's pinned
 * `pydantic-ai==1.107.5` / `openai==3.3.1` (not assumed from memory):
 *
 *   - `backend/providers/registry.py::_build_model` picks
 *     `pydantic_ai.models.openai.OpenAIChatModel` +
 *     `pydantic_ai.providers.openai.OpenAIProvider` for any provider whose
 *     lowercased `name` does not EXACTLY equal "anthropic", does not
 *     contain "google" as a SUBSTRING anywhere, and does not EXACTLY equal
 *     "gemini" (`name == "anthropic"`, then `"google" in name or name ==
 *     "gemini"`, in that order — "gemini" is an exact match, not a
 *     substring match, so e.g. "gemini-proxy" does NOT hit that branch) —
 *     i.e. any ordinary provider row speaks OpenAI-compatible chat
 *     completions. Name this server's provider something that avoids all
 *     three (the fixture uses `e2e-mock-llm`).
 *   - The openai SDK's `AsyncOpenAI(base_url=...)` POSTs to
 *     `{base_url}/chat/completions` — so `base_url` must end in a path
 *     segment before that (conventionally `/v1`); this server answers on
 *     `POST /v1/chat/completions` (and, defensively, bare
 *     `/chat/completions`, in case a caller registers a `base_url` with no
 *     `/v1` suffix).
 *   - pydantic-ai issues a TOOL CALL for every structured output (routing
 *     is a tool call; a subagent's/admin-agent's registered tools are
 *     function tools) — so a scripted response can be plain text OR a set
 *     of `tool_calls`; see `ScriptedResponse` below.
 *   - Two call shapes are exercised by backend code, both supported here:
 *     non-streaming (`agent.run` — `backend/admin_agent/agent.py`'s tool
 *     loop, `backend/agents/llm.py::run_agent_with_retry`, and the
 *     Supervisor's routing call) and streaming (`agent.run_stream` —
 *     `run_agent_streaming`, used by the Supervisor's `_answer_directly`/
 *     `_synthesise` for the final user-facing text). The openai SDK
 *     requests `stream_options: {include_usage: true}` on every streamed
 *     call, so this server always emits a final usage-only chunk
 *     (`choices: []`) before `data: [DONE]`.
 *   - Response bodies satisfy every REQUIRED field of the openai SDK's own
 *     response models (`openai.types.chat.chat_completion.ChatCompletion` /
 *     `.chat_completion_chunk.ChatCompletionChunk` and their nested types)
 *     — verified by constructing those pydantic models directly against
 *     this server's JSON shapes, not guessed from the OpenAI docs.
 *
 * Deterministic: every response is exactly what `.script()` queued, in
 * order; nothing here calls a real model. `.requests()` returns the full
 * decoded body of every request received, in order, so a spec can assert
 * what the backend actually sent (which tools it offered, the message
 * history, etc).
 */

import { randomUUID } from "node:crypto";
import http from "node:http";
import type { AddressInfo } from "node:net";

/** One tool call the mock should have the model "make". */
export interface ScriptedToolCall {
  /** Must match a tool name the backend actually registered/offered. */
  name: string;
  /** JSON-serializable arguments — this server stringifies them itself. */
  arguments: Record<string, unknown>;
}

/**
 * One scripted turn of the mock model. `.script([...])` queues these
 * FIFO; each `POST /v1/chat/completions` the backend makes consumes
 * exactly one, in order, whether the caller streamed or not.
 */
export type ScriptedResponse =
  | {
      type: "text";
      content: string;
      /**
       * Streamed only: send `content` as deltas of this many characters
       * (a persona's answer streams as it is written).
       * Omitted: one delta, as before.
       */
      chunkSize?: number;
      /**
       * Streamed only: wait this long between deltas, so a spec can watch
       * the answer arrive in pieces. Omitted: no wait.
       */
      chunkDelayMs?: number;
      /**
       * Streamed only: wait this long before sending anything, so a spec can
       * watch what the turn shows while the model is still thinking. Omitted: no wait.
       */
      startDelayMs?: number;
      /**
       * The reply's `finish_reason`: `"length"` is a model cut
       * off by its output limit after writing `content`. Omitted: `"stop"`.
       */
      finishReason?: "stop" | "length";
    }
  | { type: "tool_calls"; calls: ScriptedToolCall[] }
  /**
   * The provider answers with an HTTP error: a model that fails
   * after tool calls. Use a 4xx (e.g. 400): a 5xx is retried by the backend
   * with waits. Streamed or not, the reply is the JSON error body before any
   * stream starts.
   */
  | { type: "error"; status: number; message?: string };

/** The full decoded body of one `/v1/chat/completions` request. */
export interface CapturedRequest {
  model: unknown;
  messages: unknown[];
  tools: unknown[] | undefined;
  tool_choice: unknown;
  stream: boolean;
  raw: Record<string, unknown>;
}

export interface MockLlmServer {
  /** `http://127.0.0.1:<port>/v1` — register this as an `llm_provider.base_url`. */
  readonly url: string;
  /** Replace the response queue. Consumed FIFO, one per request. */
  script(responses: ScriptedResponse[]): void;
  /** Every request received so far, in order. */
  requests(): CapturedRequest[];
  /** Clears both the queue and the request log. */
  reset(): void;
  /** Stops the HTTP server. */
  close(): Promise<void>;
}

function readJsonBody(req: http.IncomingMessage): Promise<Record<string, unknown>> {
  return new Promise((resolve, reject) => {
    const chunks: Buffer[] = [];
    req.on("data", (c: Buffer) => chunks.push(c));
    req.on("end", () => {
      const raw = Buffer.concat(chunks).toString("utf-8");
      if (!raw) {
        resolve({});
        return;
      }
      try {
        resolve(JSON.parse(raw) as Record<string, unknown>);
      } catch (err) {
        reject(err);
      }
    });
    req.on("error", reject);
  });
}

function sendJson(res: http.ServerResponse, status: number, body: unknown): void {
  const payload = JSON.stringify(body);
  res.writeHead(status, {
    "Content-Type": "application/json",
    "Content-Length": Buffer.byteLength(payload),
  });
  res.end(payload);
}

/** A chat.completion tool_call entry (non-streaming). */
function buildToolCall(call: ScriptedToolCall) {
  return {
    id: `call_${randomUUID().replace(/-/g, "")}`,
    type: "function" as const,
    function: {
      name: call.name,
      arguments: JSON.stringify(call.arguments),
    },
  };
}

function buildNonStreamingCompletion(
  scripted: Exclude<ScriptedResponse, { type: "error" }>,
  model: string
) {
  const id = `chatcmpl-mock-${randomUUID()}`;
  const created = Math.floor(Date.now() / 1000);
  const usage = { prompt_tokens: 1, completion_tokens: 1, total_tokens: 2 };

  if (scripted.type === "text") {
    return {
      id,
      object: "chat.completion",
      created,
      model,
      choices: [
        {
          index: 0,
          message: { role: "assistant", content: scripted.content },
          finish_reason: scripted.finishReason ?? "stop",
        },
      ],
      usage,
    };
  }

  return {
    id,
    object: "chat.completion",
    created,
    model,
    choices: [
      {
        index: 0,
        message: {
          role: "assistant",
          content: null,
          tool_calls: scripted.calls.map(buildToolCall),
        },
        finish_reason: "tool_calls",
      },
    ],
    usage,
  };
}

/** One `data: {...}\n\n` SSE frame. */
function sseFrame(res: http.ServerResponse, chunk: unknown): void {
  res.write(`data: ${JSON.stringify(chunk)}\n\n`);
}

function baseChunk(
  id: string,
  created: number,
  model: string,
  delta: unknown,
  finish: string | null
) {
  return {
    id,
    object: "chat.completion.chunk",
    created,
    model,
    choices: [{ index: 0, delta, finish_reason: finish }],
  };
}

async function streamCompletion(
  res: http.ServerResponse,
  scripted: Exclude<ScriptedResponse, { type: "error" }>,
  model: string
): Promise<void> {
  if (scripted.type === "text" && scripted.startDelayMs) {
    await new Promise((resolve) => setTimeout(resolve, scripted.startDelayMs));
  }
  res.writeHead(200, {
    "Content-Type": "text/event-stream",
    "Cache-Control": "no-cache",
    Connection: "keep-alive",
  });

  const id = `chatcmpl-mock-${randomUUID()}`;
  const created = Math.floor(Date.now() / 1000);

  if (scripted.type === "text") {
    sseFrame(res, baseChunk(id, created, model, { role: "assistant", content: "" }, null));
    const size =
      scripted.chunkSize && scripted.chunkSize > 0 ? scripted.chunkSize : scripted.content.length;
    for (let i = 0; i < scripted.content.length; i += size) {
      if (i > 0 && scripted.chunkDelayMs) {
        await new Promise((resolve) => setTimeout(resolve, scripted.chunkDelayMs));
      }
      sseFrame(
        res,
        baseChunk(id, created, model, { content: scripted.content.slice(i, i + size) }, null)
      );
    }
    sseFrame(res, baseChunk(id, created, model, {}, scripted.finishReason ?? "stop"));
  } else {
    const toolCalls = scripted.calls.map((call, index) => ({
      index,
      id: `call_${randomUUID().replace(/-/g, "")}`,
      type: "function" as const,
      function: { name: call.name, arguments: "" },
    }));
    sseFrame(
      res,
      baseChunk(id, created, model, { role: "assistant", tool_calls: toolCalls }, null)
    );
    scripted.calls.forEach((call, index) => {
      sseFrame(
        res,
        baseChunk(
          id,
          created,
          model,
          { tool_calls: [{ index, function: { arguments: JSON.stringify(call.arguments) } }] },
          null
        )
      );
    });
    sseFrame(res, baseChunk(id, created, model, {}, "tool_calls"));
  }

  // Trailer usage-only chunk — `stream_options: {include_usage: true}` is
  // sent on every streamed request by pydantic-ai's OpenAI adapter, and the
  // openai SDK's own ChatCompletionChunk model treats `choices` as
  // required, so this is `choices: []`, not an omitted field.
  res.write(
    `data: ${JSON.stringify({
      id,
      object: "chat.completion.chunk",
      created,
      model,
      choices: [],
      usage: { prompt_tokens: 1, completion_tokens: 1, total_tokens: 2 },
    })}\n\n`
  );
  res.write("data: [DONE]\n\n");
  res.end();
}

export async function startMockLlmServer(port = 0): Promise<MockLlmServer> {
  let queue: ScriptedResponse[] = [];
  const received: CapturedRequest[] = [];

  const server = http.createServer((req, res) => {
    void (async () => {
      const url = req.url ?? "";

      if (req.method === "POST" && url.startsWith("/__script")) {
        const body = await readJsonBody(req);
        const responses = body.responses;
        if (!Array.isArray(responses)) {
          sendJson(res, 400, { error: "body.responses must be an array" });
          return;
        }
        queue = responses as ScriptedResponse[];
        sendJson(res, 200, { queued: queue.length });
        return;
      }

      if (req.method === "GET" && url.startsWith("/__requests")) {
        sendJson(res, 200, received);
        return;
      }

      if (req.method === "POST" && url.startsWith("/__reset")) {
        queue = [];
        received.length = 0;
        sendJson(res, 200, { ok: true });
        return;
      }

      if (
        req.method === "POST" &&
        (url === "/v1/chat/completions" || url === "/chat/completions")
      ) {
        const body = await readJsonBody(req);
        const model = typeof body.model === "string" ? body.model : "mock-model";
        received.push({
          model: body.model,
          messages: Array.isArray(body.messages) ? body.messages : [],
          tools: Array.isArray(body.tools) ? body.tools : undefined,
          tool_choice: body.tool_choice,
          stream: body.stream === true,
          raw: body,
        });

        const scripted = queue.shift();
        if (!scripted) {
          sendJson(res, 500, {
            error: {
              message:
                "mock-llm: no scripted response queued for this request — call .script([...]) " +
                "with enough entries for every turn/retry this test drives.",
              type: "mock_llm_error",
            },
          });
          return;
        }

        if (scripted.type === "error") {
          sendJson(res, scripted.status, {
            error: {
              message: scripted.message ?? "mock-llm: scripted provider error",
              type: "mock_llm_error",
              code: null,
            },
          });
          return;
        }

        if (body.stream === true) {
          await streamCompletion(res, scripted, model);
        } else {
          sendJson(res, 200, buildNonStreamingCompletion(scripted, model));
        }
        return;
      }

      sendJson(res, 404, { error: `mock-llm: no route for ${req.method} ${url}` });
    })().catch((err: unknown) => {
      try {
        sendJson(res, 500, { error: String(err) });
      } catch {
        res.end();
      }
    });
  });

  await new Promise<void>((resolve) => {
    server.listen(port, "127.0.0.1", resolve);
  });
  const addr = server.address() as AddressInfo;
  const url = `http://127.0.0.1:${addr.port}/v1`;

  return {
    url,
    script(responses: ScriptedResponse[]) {
      queue = [...responses];
    },
    requests() {
      return received;
    },
    reset() {
      queue = [];
      received.length = 0;
    },
    close() {
      return new Promise((resolve, reject) => {
        server.close((err) => (err ? reject(err) : resolve()));
      });
    },
  };
}
