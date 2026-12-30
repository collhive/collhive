/**
 * Improve my prompt: the employee call and the Studio Assistant's twin POST the draft to their
 * own routes and return the body as is; a refusal reaches the caller as an ApiError.
 *
 * External seam mocked: fetch. Everything else is real.
 */
import { describe, expect, it, vi } from "vitest";
import { ApiError, createClient } from "./index";

const RESULT = {
  blocked: false,
  message: null,
  changes: [{ text: "Said why" }],
  rewrite: "Better",
};

function setup(response: () => Response) {
  const fetchMock = vi.fn(async () => response());
  const client = createClient({
    baseUrl: "http://localhost:8000",
    getToken: () => "tok",
    transport: { fetch: fetchMock },
  });
  const call = () => {
    const [url, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit];
    return { url, method: String(init.method).toUpperCase(), body: JSON.parse(String(init.body)) };
  };
  return { client, call };
}

describe("prompt improvement client", () => {
  it("posts the employee's draft, personas and files to /api/prompt-improvement", async () => {
    const { client, call } = setup(() => new Response(JSON.stringify(RESULT), { status: 200 }));
    const body = { draft: "hi", persona_ids: ["p1"], files: [{ name: "a.txt", size: 3 }] };
    expect(await client.improvePrompt(body)).toEqual(RESULT);
    expect(call()).toEqual({
      url: "http://localhost:8000/api/prompt-improvement",
      method: "POST",
      body,
    });
  });

  it("posts the admin's draft and page to /api/admin/agent/prompt-improvement", async () => {
    const { client, call } = setup(() => new Response(JSON.stringify(RESULT), { status: 200 }));
    const body = { draft: "hi", page: "/admin/models", files: [] };
    expect(await client.admin.improveAdminPrompt(body)).toEqual(RESULT);
    expect(call()).toEqual({
      url: "http://localhost:8000/api/admin/agent/prompt-improvement",
      method: "POST",
      body,
    });
  });

  it("raises an ApiError carrying the refusal's detail", async () => {
    const { client } = setup(
      () =>
        new Response(JSON.stringify({ detail: { code: "prompt_improvement_off" } }), {
          status: 409,
        })
    );
    await expect(client.improvePrompt({ draft: "x", files: [] })).rejects.toBeInstanceOf(ApiError);
  });
});
