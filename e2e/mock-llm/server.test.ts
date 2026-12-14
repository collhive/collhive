import assert from "node:assert/strict";
import { after, before, describe, test } from "node:test";
import { type MockLlmServer, startMockLlmServer } from "./server.ts";

/**
 * Pins `server.ts`'s STREAMING (`stream: true`) response shape directly,
 * independent of the browser e2e harness — see `docs/claude-roles/CLAUDE-CODER.md`'s "Mock
 * LLM provider" section. The streaming path (`streamCompletion`, used by
 * the Supervisor's `_answer_directly`/`_synthesise` via pydantic-ai's
 * `agent.run_stream`) was checked by hand against the real
 * openai SDK's response models, but nothing exercised it end to end —
 * this closes that gap.
 *
 * `node --test`, no new npm dependency (this file is root-level infra —
 * see `server.ts`'s own module docstring for why it's root-level). Parses
 * the raw SSE frames itself rather than trusting a client library: splits
 * on blank-line-delimited `data: ...` frames, reassembles the indexed
 * `delta.content` / `delta.tool_calls[].function.arguments` fragments the
 * way a real SSE client accumulates them, and asserts the terminal shape
 * (a trailing `choices: []` usage-only chunk, then literal `data:
 * [DONE]`).
 */

interface SseChunk {
  choices: Array<{
    index: number;
    delta: Record<string, unknown>;
    finish_reason: string | null;
  }>;
  usage?: { prompt_tokens: number; completion_tokens: number; total_tokens: number };
}

async function collectSse(res: Response): Promise<{ chunks: SseChunk[]; sawDone: boolean }> {
  const body = await res.text();
  const chunks: SseChunk[] = [];
  let sawDone = false;
  for (const frame of body.split("\n\n")) {
    const line = frame.trim();
    if (!line.startsWith("data: ")) continue;
    const payload = line.slice("data: ".length);
    if (payload === "[DONE]") {
      sawDone = true;
      continue;
    }
    chunks.push(JSON.parse(payload) as SseChunk);
  }
  return { chunks, sawDone };
}

function postStreaming(baseUrl: string, body: Record<string, unknown>): Promise<Response> {
  return fetch(`${baseUrl}/chat/completions`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ stream: true, stream_options: { include_usage: true }, ...body }),
  });
}

describe("mock-llm server — streaming", () => {
  let server: MockLlmServer;

  before(async () => {
    server = await startMockLlmServer();
  });

  after(async () => {
    await server.close();
  });

  test("text: indexed delta.content chunks, terminated by a usage-only chunk then [DONE]", async () => {
    server.script([{ type: "text", content: "hello from the mock" }]);

    const res = await postStreaming(server.url, {
      model: "e2e-mock-model",
      messages: [{ role: "user", content: "hi" }],
    });
    assert.equal(res.status, 200);
    assert.equal(res.headers.get("content-type"), "text/event-stream");

    const { chunks, sawDone } = await collectSse(res);
    assert.ok(sawDone, "expected a literal [DONE] frame terminating the stream");

    // Reassemble the way a real SSE client would: concatenate every
    // chunk's delta.content in order.
    const content = chunks
      .map((c) => c.choices[0]?.delta.content)
      .filter((v): v is string => typeof v === "string")
      .join("");
    assert.equal(content, "hello from the mock");

    assert.ok(
      chunks.some((c) => c.choices[0]?.finish_reason === "stop"),
      "expected a chunk with finish_reason: stop"
    );

    // Trailing usage-only chunk — `stream_options.include_usage` means
    // `choices: []`, not an omitted `usage` field.
    const usageChunk = chunks.at(-1);
    assert.ok(usageChunk);
    assert.deepEqual(usageChunk.choices, []);
    assert.equal(typeof usageChunk.usage?.total_tokens, "number");
  });

  test("text with finishReason length: the stream ends with finish_reason length", async () => {
    server.script([{ type: "text", content: "cut o", finishReason: "length" }]);

    const res = await postStreaming(server.url, {
      model: "e2e-mock-model",
      messages: [{ role: "user", content: "hi" }],
    });
    const { chunks } = await collectSse(res);
    const reasons = chunks.map((c) => c.choices[0]?.finish_reason).filter((v) => v);
    assert.deepEqual(reasons, ["length"]);
  });

  test("text with finishReason length, not streamed: the completion's finish_reason is length", async () => {
    server.script([{ type: "text", content: "cut o", finishReason: "length" }]);

    const res = await fetch(`${server.url}/chat/completions`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        model: "e2e-mock-model",
        messages: [{ role: "user", content: "hi" }],
      }),
    });
    const body = (await res.json()) as {
      choices: { finish_reason: string; message: { content: string } }[];
    };
    assert.equal(body.choices[0].finish_reason, "length");
    assert.equal(body.choices[0].message.content, "cut o");
  });

  test("text with chunkSize: one delta per chunk, reassembling to the content", async () => {
    server.script([{ type: "text", content: "abcdefghij", chunkSize: 4 }]);

    const res = await postStreaming(server.url, {
      model: "e2e-mock-model",
      messages: [{ role: "user", content: "hi" }],
    });
    const { chunks } = await collectSse(res);
    const deltas = chunks
      .map((c) => c.choices[0]?.delta.content)
      .filter((v): v is string => typeof v === "string" && v.length > 0);
    assert.deepEqual(deltas, ["abcd", "efgh", "ij"]);
  });

  test("text with chunkDelayMs: deltas are spaced out in time", async () => {
    server.script([{ type: "text", content: "abcdefghij", chunkSize: 4, chunkDelayMs: 60 }]);

    const started = Date.now();
    const res = await postStreaming(server.url, {
      model: "e2e-mock-model",
      messages: [{ role: "user", content: "hi" }],
    });
    const { chunks } = await collectSse(res);
    const content = chunks
      .map((c) => c.choices[0]?.delta.content)
      .filter((v): v is string => typeof v === "string")
      .join("");
    assert.equal(content, "abcdefghij");
    assert.ok(Date.now() - started >= 120, "two 60 ms waits between three deltas");
  });

  test("text with startDelayMs: nothing is sent before the wait", async () => {
    server.script([{ type: "text", content: "abc", startDelayMs: 150 }]);

    const started = Date.now();
    const res = await postStreaming(server.url, {
      model: "e2e-mock-model",
      messages: [{ role: "user", content: "hi" }],
    });
    // The response head only arrives after the wait.
    assert.ok(Date.now() - started >= 150, "the head waited for startDelayMs");
    const { chunks } = await collectSse(res);
    const content = chunks
      .map((c) => c.choices[0]?.delta.content)
      .filter((v): v is string => typeof v === "string")
      .join("");
    assert.equal(content, "abc");
  });

  test("tool call: indexed delta.tool_calls fragments reassemble to the scripted call", async () => {
    server.script([
      { type: "tool_calls", calls: [{ name: "do_the_thing", arguments: { foo: "bar", n: 3 } }] },
    ]);

    const res = await postStreaming(server.url, {
      model: "e2e-mock-model",
      messages: [{ role: "user", content: "call the tool" }],
    });
    assert.equal(res.status, 200);

    const { chunks, sawDone } = await collectSse(res);
    assert.ok(sawDone);

    // The first tool_calls chunk announces the shell (id/index/name); a
    // later chunk streams `function.arguments` for the same index — a real
    // client accumulates both keyed by `index`.
    let name: string | undefined;
    let argsJson = "";
    for (const chunk of chunks) {
      const toolCalls = chunk.choices[0]?.delta.tool_calls as
        | Array<{ index: number; function?: { name?: string; arguments?: string } }>
        | undefined;
      if (!toolCalls) continue;
      for (const tc of toolCalls) {
        assert.equal(tc.index, 0, "this server only ever scripts a single tool call at index 0");
        if (tc.function?.name) name = tc.function.name;
        if (tc.function?.arguments) argsJson += tc.function.arguments;
      }
    }
    assert.equal(name, "do_the_thing");
    assert.deepEqual(JSON.parse(argsJson), { foo: "bar", n: 3 });

    assert.ok(
      chunks.some((c) => c.choices[0]?.finish_reason === "tool_calls"),
      "expected a chunk with finish_reason: tool_calls"
    );
  });

  test("an exhausted response queue is a loud 500, not a hang", async () => {
    server.script([]); // nothing queued

    const res = await postStreaming(server.url, {
      model: "e2e-mock-model",
      messages: [{ role: "user", content: "hi" }],
    });
    assert.equal(res.status, 500);
    const body = (await res.json()) as { error?: { type?: string } };
    assert.equal(body.error?.type, "mock_llm_error");
  });

  test("a scripted error replies with that HTTP status and body, streamed or not", async () => {
    for (const stream of [true, false]) {
      server.script([{ type: "error", status: 400, message: "provider rejected it" }]);
      const res = await postStreaming(server.url, {
        model: "e2e-mock-model",
        stream,
        messages: [{ role: "user", content: "hi" }],
      });
      assert.equal(res.status, 400);
      const body = (await res.json()) as { error?: { type?: string; message?: string } };
      assert.equal(body.error?.type, "mock_llm_error");
      assert.equal(body.error?.message, "provider rejected it");
    }
  });
});
