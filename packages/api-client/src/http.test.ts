/**
 * Tests for the makeHttp helper — URL building, query params, auth headers,
 * version header, 204 handling, 4xx error propagation, and onUnauthorized callback.
 */
import { beforeEach, describe, expect, it, vi } from "vitest";
import { makeHttp } from "./http";
import type { ClientConfig } from "./types";
import { ApiError } from "./types";

function jsonResponse(data: unknown, status = 200): Response {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function makeConfig(overrides: Partial<ClientConfig> = {}): ClientConfig {
  return {
    baseUrl: "http://localhost:8000",
    getToken: () => null,
    ...overrides,
  };
}

describe("makeHttp — URL & query string building", () => {
  let fetchMock: ReturnType<typeof vi.fn>;

  beforeEach(() => {
    fetchMock = vi.fn().mockResolvedValue(jsonResponse({ ok: true }));
  });

  it("constructs the correct URL from baseUrl + path", async () => {
    const request = makeHttp(makeConfig({ transport: { fetch: fetchMock }, getToken: () => null }));
    await request("GET", "/api/tenant/config", { noAuth: true });
    expect(fetchMock).toHaveBeenCalledOnce();
    const [url] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("http://localhost:8000/api/tenant/config");
  });

  it("strips a trailing slash from baseUrl", async () => {
    const request = makeHttp(
      makeConfig({ baseUrl: "http://localhost:8000/", transport: { fetch: fetchMock } })
    );
    await request("GET", "/api/me", { noAuth: true });
    const [url] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("http://localhost:8000/api/me");
  });

  it("appends query parameters", async () => {
    const request = makeHttp(makeConfig({ transport: { fetch: fetchMock }, getToken: () => null }));
    await request("GET", "/api/conversations", {
      query: { limit: 50, pinned: true, search: "hello" },
      noAuth: true,
    });
    const [url] = fetchMock.mock.calls[0] as [string, RequestInit];
    const parsed = new URL(url);
    expect(parsed.searchParams.get("limit")).toBe("50");
    expect(parsed.searchParams.get("pinned")).toBe("true");
    expect(parsed.searchParams.get("search")).toBe("hello");
  });

  it("omits null/undefined query values", async () => {
    const request = makeHttp(makeConfig({ transport: { fetch: fetchMock }, getToken: () => null }));
    await request("GET", "/api/something", {
      query: { present: "yes", absent: null, alsoAbsent: undefined },
      noAuth: true,
    });
    const [url] = fetchMock.mock.calls[0] as [string, RequestInit];
    const parsed = new URL(url);
    expect(parsed.searchParams.get("present")).toBe("yes");
    expect(parsed.searchParams.has("absent")).toBe(false);
    expect(parsed.searchParams.has("alsoAbsent")).toBe(false);
  });
});

describe("makeHttp — auth headers", () => {
  let fetchMock: ReturnType<typeof vi.fn>;

  beforeEach(() => {
    fetchMock = vi.fn().mockResolvedValue(jsonResponse({ ok: true }));
  });

  it("sets Authorization header when a token is present", async () => {
    const request = makeHttp(
      makeConfig({ transport: { fetch: fetchMock }, getToken: () => "my-token" })
    );
    await request("GET", "/api/me");
    const [, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect((init.headers as Record<string, string>).Authorization).toBe("Bearer my-token");
  });

  it("sets X-CollHive-Csrf when no token but getCsrfToken returns a value", async () => {
    const request = makeHttp(
      makeConfig({
        transport: { fetch: fetchMock },
        getToken: () => null,
        getCsrfToken: () => "csrf-abc",
      })
    );
    await request("GET", "/api/me");
    const [, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect((init.headers as Record<string, string>)["X-CollHive-Csrf"]).toBe("csrf-abc");
    expect((init.headers as Record<string, string>).Authorization).toBeUndefined();
  });

  it("sets no auth header when noAuth option is passed", async () => {
    const request = makeHttp(
      makeConfig({ transport: { fetch: fetchMock }, getToken: () => "my-token" })
    );
    await request("GET", "/api/tenant/config", { noAuth: true });
    const [, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect((init.headers as Record<string, string>).Authorization).toBeUndefined();
  });

  it("sets X-CollHive-App-Version when appVersion is configured", async () => {
    const request = makeHttp(
      makeConfig({
        transport: { fetch: fetchMock },
        getToken: () => null,
        appVersion: "1.2.3",
      })
    );
    await request("GET", "/api/me", { noAuth: true });
    const [, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect((init.headers as Record<string, string>)["X-CollHive-App-Version"]).toBe("1.2.3");
  });
});

describe("makeHttp — response handling", () => {
  let fetchMock: ReturnType<typeof vi.fn>;

  beforeEach(() => {
    fetchMock = vi.fn();
  });

  it("returns parsed JSON on a 200 response", async () => {
    fetchMock.mockResolvedValue(jsonResponse({ id: "abc", name: "CollHive" }));
    const request = makeHttp(makeConfig({ transport: { fetch: fetchMock }, getToken: () => null }));
    const result = await request<{ id: string; name: string }>("GET", "/api/me", {
      noAuth: true,
    });
    expect(result).toEqual({ id: "abc", name: "CollHive" });
  });

  it("returns undefined for a 204 No Content response", async () => {
    fetchMock.mockResolvedValue(new Response(null, { status: 204 }));
    const request = makeHttp(makeConfig({ transport: { fetch: fetchMock }, getToken: () => null }));
    const result = await request("DELETE", "/api/conversations/xyz", { noAuth: true });
    expect(result).toBeUndefined();
  });

  it("throws ApiError on a 404 response", async () => {
    fetchMock.mockResolvedValue(
      new Response(JSON.stringify({ detail: "Not found" }), {
        status: 404,
        statusText: "Not Found",
      })
    );
    const request = makeHttp(makeConfig({ transport: { fetch: fetchMock }, getToken: () => null }));
    await expect(request("GET", "/api/missing", { noAuth: true })).rejects.toBeInstanceOf(ApiError);
  });

  it("ApiError carries the status code and detail", async () => {
    fetchMock.mockResolvedValue(
      new Response(JSON.stringify({ detail: "Skill not found" }), {
        status: 404,
        statusText: "Not Found",
      })
    );
    const request = makeHttp(makeConfig({ transport: { fetch: fetchMock }, getToken: () => null }));
    try {
      await request("GET", "/api/skills/bad", { noAuth: true });
      expect.fail("should have thrown");
    } catch (err) {
      expect(err).toBeInstanceOf(ApiError);
      const apiErr = err as ApiError;
      expect(apiErr.status).toBe(404);
      expect(apiErr.detail).toBe("Skill not found");
    }
  });

  it("calls onUnauthorized when a 401 is received with credentials sent", async () => {
    fetchMock.mockResolvedValue(new Response(null, { status: 401, statusText: "Unauthorized" }));
    const onUnauthorized = vi.fn();
    const request = makeHttp(
      makeConfig({
        transport: { fetch: fetchMock },
        getToken: () => "my-token",
        onUnauthorized,
      })
    );
    await expect(request("GET", "/api/me")).rejects.toBeInstanceOf(ApiError);
    expect(onUnauthorized).toHaveBeenCalledOnce();
  });

  it("does NOT call onUnauthorized on a 401 when no credentials were sent", async () => {
    fetchMock.mockResolvedValue(new Response(null, { status: 401, statusText: "Unauthorized" }));
    const onUnauthorized = vi.fn();
    const request = makeHttp(
      makeConfig({
        transport: { fetch: fetchMock },
        getToken: () => null,
        onUnauthorized,
      })
    );
    // noAuth=true means no credentials sent → onUnauthorized must NOT fire
    await expect(request("GET", "/api/me", { noAuth: true })).rejects.toBeInstanceOf(ApiError);
    expect(onUnauthorized).not.toHaveBeenCalled();
  });

  // The load-bearing case: a NORMAL
  // (non-noAuth) admin request whose token simply hasn't loaded yet —
  // AdminShell (apps/admin/app/admin/_components/AdminShell.tsx) renders
  // `children` before `useAuth()`'s `ready` flips, so a granted page's own
  // mount-effect fetch can genuinely reach here with `getToken() → null`
  // and no `noAuth` option at all (unlike the case directly above, which
  // never even reaches the getToken()/getCsrfToken() branch because
  // `options.noAuth` short-circuits it first). Without this guard, that
  // ordinary "auth hasn't loaded yet" 401 would call `onUnauthorized` —
  // which on the real client clears the token and redirects to
  // /admin/login — turning a harmless startup race into a spurious
  // sign-out. Mutation-proven: deleting the `sentCredentials` check (i.e.
  // firing `onUnauthorized` on every 401 unconditionally) turns this red.
  it("does NOT call onUnauthorized on a 401 when getToken() returns null and no CSRF token is configured (no explicit noAuth)", async () => {
    fetchMock.mockResolvedValue(new Response(null, { status: 401, statusText: "Unauthorized" }));
    const onUnauthorized = vi.fn();
    const request = makeHttp(
      makeConfig({
        transport: { fetch: fetchMock },
        getToken: () => null,
        onUnauthorized,
      })
    );
    await expect(request("GET", "/api/me")).rejects.toBeInstanceOf(ApiError);
    // Confirm the request really was sent with no Authorization header —
    // this is what "no credentials sent" means, not merely an assumption.
    const [, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect((init.headers as Record<string, string>).Authorization).toBeUndefined();
    expect(onUnauthorized).not.toHaveBeenCalled();
  });
});

describe("makeHttp — waitForAuth ordering", () => {
  let fetchMock: ReturnType<typeof vi.fn>;

  beforeEach(() => {
    fetchMock = vi.fn().mockResolvedValue(jsonResponse({ ok: true }));
  });

  // The whole point of `waitForAuth` is readiness ONLY — the caller (e.g.
  // apps/admin's useClient()) is expected to supply a `getToken` that reads a
  // ref updated independently of, and possibly AFTER, whatever moment
  // `waitForAuth` itself resolves. If `makeHttp` ever captured the token
  // BEFORE awaiting `waitForAuth` (or captured it once and reused it),
  // a token set between request-start and waitForAuth-resolution would be
  // missed. Pinned here directly against `http.ts`, independent of any
  // apps/web-side test.
  it("calls getToken() only after waitForAuth() resolves, and uses whatever it returns at that moment", async () => {
    const calls: string[] = [];
    let tokenAtCallTime: string | null = null;

    const request = makeHttp(
      makeConfig({
        transport: { fetch: fetchMock },
        getToken: () => {
          calls.push("getToken");
          return tokenAtCallTime;
        },
        waitForAuth: async () => {
          calls.push("waitForAuth:start");
          // Simulate a token becoming available WHILE waitForAuth is
          // in flight — getToken() must not have been read yet.
          tokenAtCallTime = "resolved-after-wait";
          calls.push("waitForAuth:end");
        },
      })
    );

    await request("GET", "/api/me");

    expect(calls).toEqual(["waitForAuth:start", "waitForAuth:end", "getToken"]);
    const [, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect((init.headers as Record<string, string>).Authorization).toBe(
      "Bearer resolved-after-wait"
    );
  });

  it("does not call getToken() before waitForAuth() has been awaited", async () => {
    let waitForAuthResolved = false;
    let getTokenCalledBeforeResolve = false;

    const request = makeHttp(
      makeConfig({
        transport: { fetch: fetchMock },
        getToken: () => {
          if (!waitForAuthResolved) getTokenCalledBeforeResolve = true;
          return "tok";
        },
        waitForAuth: () =>
          new Promise<void>((resolve) => {
            setTimeout(() => {
              waitForAuthResolved = true;
              resolve();
            }, 0);
          }),
      })
    );

    await request("GET", "/api/me");
    expect(getTokenCalledBeforeResolve).toBe(false);
  });
});

describe("makeHttp — request body", () => {
  let fetchMock: ReturnType<typeof vi.fn>;

  beforeEach(() => {
    fetchMock = vi.fn().mockResolvedValue(jsonResponse({ created: true }, 201));
  });

  it("serialises body as JSON and sets Content-Type", async () => {
    const request = makeHttp(makeConfig({ transport: { fetch: fetchMock }, getToken: () => null }));
    await request("POST", "/api/conversations", {
      body: { title: "My Chat" },
      noAuth: true,
    });
    const [, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect((init.headers as Record<string, string>)["Content-Type"]).toBe("application/json");
    expect(JSON.parse(init.body as string)).toEqual({ title: "My Chat" });
  });
});
