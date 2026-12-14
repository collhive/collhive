/**
 * Sociable tests for useClient() — verifies the 401→onUnauthorized→clearToken+redirect wiring.
 *
 * The "unit" under test is the cluster: useClient → createClient → makeHttp → onUnauthorized →
 * clearToken (real AuthProvider) + router.push (next/navigation seam).
 *
 * External seams mocked (and ONLY these):
 *   - fetch               — the outbound HTTP network boundary
 *   - next/navigation     — Next.js router is a browser-navigation seam unavailable in jsdom
 *
 * Everything else runs real:
 *   - useClient (the hook under test)
 *   - AuthProvider / clearToken  (real React context + localStorage)
 *   - createClient / makeHttp    (real api-client internals)
 *
 * Behaviour pinned by these tests:
 *   1. 401 with a token present → token cleared from localStorage AND router.push("/admin/login")
 *      called. The method rejects with ApiError(401).
 *   2. 401 with NO token (logged-out visitor) → onUnauthorized does NOT fire (sentCredentials=false
 *      guard in makeHttp). No redirect, no localStorage change, method still rejects 401.
 *      (This documents why the route guard is necessary — the 401 guard alone is insufficient.)
 *   3. Successful 200 request with a token → resolves normally, no redirect, token preserved.
 *   4. After a 401 clears the token, a subsequent call goes out without an Authorization header,
 *      confirming clearToken took effect through the real AuthProvider state.
 *
 * Note on fetch interception:
 *   packages/api-client/src/http.ts captures `globalThis.fetch.bind(globalThis)` at module-load
 *   time into `defaultTransport`. In ES modules all static imports are resolved before module-body
 *   code runs, so a plain `vi.spyOn` or `vi.stubGlobal` placed after the import statements cannot
 *   intercept the already-bound copy. The solution is `vi.hoisted()` — vitest physically hoists
 *   the call above ALL import statements (similar to `vi.mock` hoisting), so `fetchStub` is the
 *   global fetch at the moment http.ts binds it. A single long-lived stub lets each test configure
 *   its own `mockResolvedValue`/`mockReset` without re-importing the module.
 */

import { ApiError } from "@collhive/api-client";
import { act, renderHook } from "@testing-library/react";
import type { ReactNode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AuthProvider, useAuth } from "./auth";
import { useClient } from "./client";

// ── Hoist a fetch stub before any imports resolve ─────────────────────────────
// vi.hoisted runs its callback before module evaluation — before any import
// statement resolves. By calling vi.stubGlobal inside the hoisted callback we
// guarantee globalThis.fetch is our stub at the moment http.ts executes its
// top-level `const defaultTransport = { fetch: globalThis.fetch.bind(globalThis) }`.
// The returned stub lets each test configure mockResolvedValue/mockReset.
const fetchStub = vi.hoisted(() => {
  const stub = vi.fn();
  vi.stubGlobal("fetch", stub);
  return stub;
});

// ── Mock next/navigation ──────────────────────────────────────────────────────
const mockPush = vi.fn();
vi.mock("next/navigation", () => ({
  useRouter: vi.fn(() => ({ push: mockPush })),
}));

// ── Set NEXT_PUBLIC_API_URL so makeHttp builds a parseable absolute URL ───────
// In the browser Next.js injects this at build time. In vitest (Node/jsdom) we
// need a fully-qualified URL so fetch doesn't get a bare path like "/api/…".
process.env.NEXT_PUBLIC_API_URL = "http://localhost:8000";

// ── Helpers ───────────────────────────────────────────────────────────────────

function jsonResponse(data: unknown, status = 200): Response {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json" },
    statusText: status === 401 ? "Unauthorized" : "OK",
  });
}

/**
 * Render both useAuth and useClient in a single hook inside the real AuthProvider.
 * Returns live refs to both so tests can interact with auth state and call client methods.
 */
function renderClientHook() {
  return renderHook(
    () => ({
      auth: useAuth(),
      client: useClient(),
    }),
    {
      wrapper: ({ children }: { children: ReactNode }) => <AuthProvider>{children}</AuthProvider>,
    }
  );
}

// ── Tests ─────────────────────────────────────────────────────────────────────

describe("useClient — 401 with a token (sentCredentials=true)", () => {
  beforeEach(() => {
    localStorage.clear();
    mockPush.mockClear();
    fetchStub.mockReset();
  });

  it("clears the token from localStorage and redirects to /admin/login on 401", async () => {
    // Arrange: store a real token so the hook picks it up.
    localStorage.setItem("collhive_token", "valid-session-token");
    fetchStub.mockResolvedValue(jsonResponse({ detail: "Expired" }, 401));

    const { result } = renderClientHook();
    // Wait for the AuthProvider useEffect to hydrate from localStorage.
    await act(async () => {});

    // Pre-condition: token is loaded into state.
    expect(result.current.auth.token).toBe("valid-session-token");

    // Act: trigger a real admin API call that returns 401.
    let caught: unknown;
    await act(async () => {
      try {
        await result.current.client.admin.listMcpServers();
      } catch (e) {
        caught = e;
      }
    });

    // Method rejects with ApiError.
    expect(caught).toBeInstanceOf(ApiError);
    expect((caught as ApiError).status).toBe(401);

    // Assert: real onUnauthorized wiring fired.
    expect(mockPush).toHaveBeenCalledWith("/admin/login");
    expect(mockPush).toHaveBeenCalledOnce();

    // Assert: clearToken was called through the real AuthProvider — both localStorage
    // and the React state should be null.
    expect(localStorage.getItem("collhive_token")).toBeNull();
    expect(result.current.auth.token).toBeNull();
  });

  it("rejects with ApiError(401) even while firing onUnauthorized", async () => {
    localStorage.setItem("collhive_token", "valid-session-token");
    fetchStub.mockResolvedValue(new Response(null, { status: 401, statusText: "Unauthorized" }));

    const { result } = renderClientHook();
    await act(async () => {});

    let caught: unknown;
    await act(async () => {
      try {
        await result.current.client.admin.listMcpServers();
      } catch (e) {
        caught = e;
      }
    });

    expect(caught).toBeInstanceOf(ApiError);
    expect((caught as ApiError).status).toBe(401);
    // onUnauthorized still fired.
    expect(mockPush).toHaveBeenCalledWith("/admin/login");
  });
});

describe("useClient — 401 with NO token (sentCredentials=false)", () => {
  beforeEach(() => {
    localStorage.clear();
    mockPush.mockClear();
    fetchStub.mockReset();
  });

  it("does NOT redirect or clear token on 401 when no credentials were sent", async () => {
    // No token in localStorage → makeHttp sends no Authorization header → sentCredentials=false.
    fetchStub.mockResolvedValue(new Response(null, { status: 401, statusText: "Unauthorized" }));

    const { result } = renderClientHook();
    await act(async () => {});

    // Pre-condition: no token.
    expect(result.current.auth.token).toBeNull();

    let caught: unknown;
    await act(async () => {
      try {
        // listMcpServers sends no noAuth flag — it will try to include a token.
        // Since getToken() returns null here, sentCredentials stays false and
        // onUnauthorized must NOT fire.
        await result.current.client.admin.listMcpServers();
      } catch (e) {
        caught = e;
      }
    });

    // Method still rejects 401.
    expect(caught).toBeInstanceOf(ApiError);
    expect((caught as ApiError).status).toBe(401);

    // But onUnauthorized must NOT have fired (sentCredentials=false guard in makeHttp).
    expect(mockPush).not.toHaveBeenCalled();
    // Token is still null — nothing changed.
    expect(localStorage.getItem("collhive_token")).toBeNull();
  });
});

describe("useClient — successful 200 request", () => {
  beforeEach(() => {
    localStorage.clear();
    mockPush.mockClear();
    fetchStub.mockReset();
  });

  it("resolves normally on 200, preserves token, does not redirect", async () => {
    localStorage.setItem("collhive_token", "good-token");
    const servers = [{ id: "s1", name: "My Server" }];
    fetchStub.mockResolvedValue(jsonResponse(servers, 200));

    const { result } = renderClientHook();
    await act(async () => {});

    let resolved: unknown;
    await act(async () => {
      resolved = await result.current.client.admin.listMcpServers();
    });

    expect(resolved).toEqual(servers);
    expect(mockPush).not.toHaveBeenCalled();
    // Token untouched.
    expect(result.current.auth.token).toBe("good-token");
    expect(localStorage.getItem("collhive_token")).toBe("good-token");
  });
});

describe("useClient — idempotent: token cleared before next request", () => {
  beforeEach(() => {
    localStorage.clear();
    mockPush.mockClear();
    fetchStub.mockReset();
  });

  it("sends no Authorization header on subsequent call after 401 clears the token", async () => {
    localStorage.setItem("collhive_token", "expiring-token");

    // First fetch: 401 (expires the token).
    // Second fetch: 200 (subsequent call after state settles).
    fetchStub
      .mockResolvedValueOnce(new Response(null, { status: 401, statusText: "Unauthorized" }))
      .mockResolvedValueOnce(jsonResponse([], 200));

    const { result } = renderClientHook();
    await act(async () => {});

    // First call — 401, fires onUnauthorized → clears token.
    await act(async () => {
      try {
        await result.current.client.admin.listMcpServers();
      } catch {
        // expected 401
      }
    });

    // Token must now be null through the real AuthProvider.
    expect(result.current.auth.token).toBeNull();
    mockPush.mockClear();

    // Second call — the client object itself is unchanged (stable across
    // token changes), but `getToken()` reads the token
    // through a ref updated on every render, so it now returns null. It
    // should have NO Authorization header.
    await act(async () => {
      try {
        await result.current.client.admin.listMcpServers();
      } catch {
        // guard against unexpected errors
      }
    });

    // The second fetch call should not carry an Authorization header.
    const secondCallInit = fetchStub.mock.calls[1]?.[1] as RequestInit | undefined;
    const secondHeaders = (secondCallInit?.headers ?? {}) as Record<string, string>;
    expect(secondHeaders.Authorization).toBeUndefined();

    // onUnauthorized was NOT called a second time (no credentials sent = no redirect).
    expect(mockPush).not.toHaveBeenCalled();
  });
});
