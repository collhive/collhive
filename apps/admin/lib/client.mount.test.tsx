/**
 * Pins: a page's mount-effect fetch
 * — the standard shape used across every admin page (a `useCallback`
 * depending on `client`, driven by a `useEffect` depending on that
 * callback; see AutomationsPageInner.tsx, providers/page.tsx,
 * models/page.tsx, PersonasPageInner.tsx,
 * McpServersPageInner.tsx, branding/page.tsx, SystemPageInner.tsx) — must fire
 * EXACTLY ONCE per mount, and that one request must be authenticated.
 * Before this fix it fired TWICE on a hard load: once unauthenticated
 * (401, logged) while `token` was still `null` on the first commit, and
 * once more after `useClient()`'s `useMemo` recreated the client object
 * the instant `token` resolved from localStorage — see lib/client.ts's own
 * header comment for the full mechanism.
 *
 * Also pins: a NEW `useClient()` consumer
 * mounted AFTER sign-in already happened (the shape of navigating to a
 * fresh admin page once the visitor is signed in) must send the REAL,
 * current token — not a stale, once-captured boot value. A client
 * object that is stable across a single hook instance's own re-renders
 * says nothing about a SECOND, later-mounted instance, and a
 * per-hook-instance `bootTokenAppliedRef` would break this case by clobbering the real
 * token back to whatever `waitForAuth()` had captured at APP BOOT, the
 * first time that later instance's own `waitForAuth()` call resolved.
 *
 * External seam mocked: fetch (via vi.hoisted — see lib/client.test.tsx's
 * header for why vi.hoisted is required to intercept http.ts's
 * module-load-time-bound defaultTransport).
 *
 * Everything else — AuthProvider (real localStorage bootstrap), useClient,
 * createClient/makeHttp — runs real.
 */
import { act, render } from "@testing-library/react";
import { useCallback, useEffect, useState } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AuthProvider, useAuth } from "./auth";
import { useClient } from "./client";

// ── Hoist a fetch stub before any imports resolve (see lib/client.test.tsx) ──
const fetchStub = vi.hoisted(() => {
  const stub = vi.fn();
  vi.stubGlobal("fetch", stub);
  return stub;
});

// ── Mock next/navigation ──────────────────────────────────────────────────
vi.mock("next/navigation", () => ({
  useRouter: vi.fn(() => ({ push: vi.fn() })),
}));

process.env.NEXT_PUBLIC_API_URL = "http://localhost:8000";

function jsonResponse(data: unknown, status = 200): Response {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function MountFetchConsumer({ onEffectRun }: { onEffectRun: () => void }) {
  const client = useClient();

  // The exact shape every admin page uses: a load() keyed on `client`,
  // driven by a mount effect keyed on `load`.
  const load = useCallback(async () => {
    await client.admin.listMcpServers().catch(() => {});
  }, [client]);

  useEffect(() => {
    onEffectRun();
    load();
  }, [load, onEffectRun]);

  return null;
}

describe("useClient — a page's mount-effect fetch fires once, authenticated", () => {
  beforeEach(() => {
    localStorage.clear();
    fetchStub.mockReset();
    fetchStub.mockResolvedValue(jsonResponse([]));
  });

  it("issues exactly one request, and it carries the token", async () => {
    localStorage.setItem("collhive_token", "dev-token");
    let effectRuns = 0;

    await act(async () => {
      render(
        <AuthProvider>
          <MountFetchConsumer
            onEffectRun={() => {
              effectRuns += 1;
            }}
          />
        </AuthProvider>
      );
    });
    // Flush any trailing microtasks from the deferred (waitForAuth-gated) fetch.
    await act(async () => {});

    expect(effectRuns).toBe(1);
    expect(fetchStub).toHaveBeenCalledTimes(1);

    const [, init] = fetchStub.mock.calls[0] as [string, RequestInit];
    const headers = init.headers as Record<string, string>;
    expect(headers.Authorization).toBe("Bearer dev-token");
  });
});

// Toggles a SECOND, later-mounted useClient() consumer into the tree once
// told to — simulating a client-side navigation to a fresh admin page that
// happens after sign-in, inside the SAME AuthProvider (which never remounts
// across a Next.js client navigation).
function SignInThenMountConsumer({
  onSignedIn,
  onEffectRun,
}: {
  onSignedIn: (signIn: () => void) => void;
  onEffectRun: () => void;
}) {
  const { setToken } = useAuth();
  const [showConsumer, setShowConsumer] = useState(false);

  useEffect(() => {
    onSignedIn(() => {
      setToken("dev-token");
      setShowConsumer(true);
    });
  }, [setToken, onSignedIn]);

  return showConsumer ? <MountFetchConsumer onEffectRun={onEffectRun} /> : null;
}

describe("useClient — a consumer mounted AFTER sign-in sends the real token", () => {
  beforeEach(() => {
    localStorage.clear();
    fetchStub.mockReset();
    fetchStub.mockResolvedValue(jsonResponse([]));
  });

  it("a NEW useClient() consumer that mounts after sign-in carries the real token, not the stale boot value", async () => {
    let signIn: (() => void) | undefined;
    let effectRuns = 0;

    // Boot logged-out (no stored token) — mirrors AdminShell rendering
    // `children` before `ready` flips.
    await act(async () => {
      render(
        <AuthProvider>
          <SignInThenMountConsumer
            onSignedIn={(fn) => {
              signIn = fn;
            }}
            onEffectRun={() => {
              effectRuns += 1;
            }}
          />
        </AuthProvider>
      );
    });
    await act(async () => {});

    // No consumer mounted yet — nothing should have fetched.
    expect(fetchStub).not.toHaveBeenCalled();

    // Sign in (mirrors clicking "Sign in as dev admin"), which ALSO mounts
    // the useClient() consumer for the first time — after the token is
    // already set, exactly like navigating to a fresh page post-sign-in.
    await act(async () => {
      signIn?.();
    });
    await act(async () => {});

    expect(effectRuns).toBe(1);
    expect(fetchStub).toHaveBeenCalledTimes(1);

    const [, init] = fetchStub.mock.calls[0] as [string, RequestInit];
    const headers = init.headers as Record<string, string>;
    // Before the fix: undefined — the consumer's own waitForAuth() resolved
    // with the stale, once-captured boot-time token (null) and clobbered
    // the real one.
    expect(headers.Authorization).toBe("Bearer dev-token");
  });
});
