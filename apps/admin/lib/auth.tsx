"use client";

import { clearAppCaches } from "@collhive/brand/pwa";
import { createContext, useCallback, useContext, useEffect, useRef, useState } from "react";

const TOKEN_KEY = "collhive_token";

interface AuthContextValue {
  token: string | null;
  ready: boolean;
  setToken: (token: string) => void;
  clearToken: () => void;
  /**
   * Reads the CURRENT token synchronously, at call time. This is the ONE
   * authoritative source `useClient()` (lib/client.ts) reads from when it
   * builds a request — never `token` (React state, only current as of the
   * last render a given component happened to receive) and never a
   * hook-local copy of it.
   *
   * Backed by a ref this provider owns and writes synchronously in the
   * SAME call as `setToken`/`clearToken`/the boot-time localStorage read
   * below — so `getToken()` is never one render (or one hook instance)
   * behind reality.
   *
   * Exists because of a real regression: the
   * previous shape had `useClient()` keep its OWN ref, seeded from
   * `token` on every render but then unconditionally overwritten, the
   * first time each hook INSTANCE's local `waitForAuth()` resolved, with
   * the boot-time value `waitForAuth` had captured when the app started
   * (often `null`, for a not-yet-signed-in visitor). Any `useClient()`
   * consumer that first mounted AFTER sign-in — which is exactly what a
   * client-side navigation into a new page does — clobbered a real,
   * already-set token back to that stale boot value, and because the
   * client object is deliberately stable across renders (see lib/client.ts),
   * nothing ever ran again to correct it: every request from that page
   * went out unauthenticated until a hard reload. Routing every reader
   * through one ref this provider itself writes removes the second,
   * drift-prone copy entirely — there is no longer a "boot value" to fall
   * back to anywhere in the token-reading path.
   */
  getToken: () => string | null;
  /**
   * Resolves exactly once, the first time auth state has been read from
   * localStorage. Conveys READINESS only — no value (see `getToken` for
   * where the actual token comes from, always read fresh at the point of
   * use). Mirrors `ready`, but as an awaitable a *request* can wait on
   * (see `lib/client.ts`), rather than something only a *render* can react
   * to via a dependency array: the first commit of any admin page is
   * necessarily server-rendered with no knowledge of localStorage, so an
   * early mount-effect fetch cannot avoid running before `ready` flips
   * true — the fetch itself has to be able to defer, which a boolean flag
   * alone doesn't let it do.
   */
  waitForAuth: () => Promise<void>;
}

const AuthContext = createContext<AuthContextValue | null>(null);

export function AuthProvider({ children }: { children: React.ReactNode }) {
  const [token, setTokenState] = useState<string | null>(null);
  const [ready, setReady] = useState(false);

  // The authoritative token value backing `getToken()` — see the doc
  // comment above. Kept ALONGSIDE the reactive `token` state above, not
  // instead of it: several consumers (AdminShell's redirect effect,
  // SignOutButton, AgentPanel, useAdminAgent) still need to RE-RENDER on a
  // token change, which only React state gives them. This ref is for
  // reading the current value at an arbitrary later point in time — a
  // request firing — with no render involved.
  const tokenRef = useRef<string | null>(null);

  // Created lazily on first render, resolved exactly once by the mount
  // effect below.
  const resolveWaitRef = useRef<(() => void) | null>(null);
  const waitPromiseRef = useRef<Promise<void> | null>(null);
  if (!waitPromiseRef.current) {
    waitPromiseRef.current = new Promise<void>((resolve) => {
      resolveWaitRef.current = resolve;
    });
  }

  // React runs child mount effects before this PARENT effect (AuthProvider
  // wraps `children`), so a child that calls `setToken`/`clearToken` from
  // its own mount effect can run before this boot read does. That's safe
  // only because `setToken`/`clearToken` write `localStorage` synchronously
  // in the same call (see below) — by the time this boot read runs, it
  // reads back exactly the value the child just set, rather than
  // clobbering it with a stale one.
  useEffect(() => {
    const stored = localStorage.getItem(TOKEN_KEY);
    tokenRef.current = stored;
    setTokenState(stored);
    setReady(true);
    resolveWaitRef.current?.();
  }, []);

  const getToken = useCallback(() => tokenRef.current, []);
  const waitForAuth = useCallback(() => waitPromiseRef.current as Promise<void>, []);

  const setToken = useCallback((t: string) => {
    localStorage.setItem(TOKEN_KEY, t);
    tokenRef.current = t;
    setTokenState(t);
  }, []);

  const clearToken = useCallback(() => {
    // The installed app's service worker keeps nothing of the user's, but a sign-out (or a 401)
    // still leaves no cache of the worker's behind. The worker stays registered.
    void clearAppCaches();
    localStorage.removeItem(TOKEN_KEY);
    tokenRef.current = null;
    setTokenState(null);
  }, []);

  return (
    <AuthContext.Provider value={{ token, ready, setToken, clearToken, getToken, waitForAuth }}>
      {children}
    </AuthContext.Provider>
  );
}

export function useAuth(): AuthContextValue {
  const ctx = useContext(AuthContext);
  if (!ctx) throw new Error("useAuth must be used within AuthProvider");
  return ctx;
}
