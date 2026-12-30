/**
 * Structural regression tests: a
 * REGRESSION where `AdminShell` rendered two structurally different trees
 * for `!ready` vs `ready` — `children` sat under a different parent
 * element in each — so React unmounted and remounted `children` (and
 * everything inside it) on every `ready` flip. On a hard load that means
 * every page's own mount-effect data fetch fires TWICE (once before
 * `ready`, unauthenticated; once again after the remount).
 *
 * These tests live in their own file, separate from AdminShell.test.tsx,
 * because they need to observe the `!ready` render directly — and
 * AdminShell.test.tsx's own header explains why the REAL AuthProvider
 * can't express that in this test environment: "effects flush
 * synchronously during render() [in React 19 + @testing-library/react],
 * so the loading-state branch (ready=false) is not observable." These
 * tests sidestep that by mocking `@/lib/auth`'s `useAuth` directly — a
 * true seam substitution (the same class of mock AdminShell.test.tsx
 * already makes for next/navigation), not a weakening of the "keep
 * collaborators real" sociable-testing rule, since the thing under test
 * here is AdminShell's OWN tree shape, not the real timing of `ready`.
 *
 * External seams mocked:
 *   - @/lib/auth      — gives direct, synchronous control over `ready`/
 *                        `token`, which the real AuthProvider cannot
 *                        express in this test environment (see above).
 *   - next/navigation — same reason as AdminShell.test.tsx.
 *   - AgentPanel       — uses a WebSocket internally; replaced with a stand-in.
 */
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { render, screen } from "@testing-library/react";
import { useEffect } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";

// ── Mock @/lib/auth ────────────────────────────────────────────────────────
const mockUseAuth = vi.fn();
vi.mock("@/lib/auth", () => ({
  useAuth: () => mockUseAuth(),
}));

// ── Mock next/navigation ──────────────────────────────────────────────────
const mockPush = vi.fn();
vi.mock("next/navigation", () => ({
  usePathname: vi.fn(() => "/admin"),
  useRouter: vi.fn(() => ({ push: mockPush })),
}));

// ── Mock AgentPanel (WebSocket seam) ─────────────────────────────────────
vi.mock("./AgentPanel", () => ({
  AgentPanel: () => <div data-testid="agent-panel" />,
}));

import { AdminShell } from "./AdminShell";

describe("AdminShell — single stable tree across the ready flip", () => {
  beforeEach(() => {
    mockUseAuth.mockReset();
    mockPush.mockClear();
  });

  // (a) `children` are in the DOM but not visible while `!ready` — this is
  // the property the original fix needed (keeping `notFound()` part
  // of the tree Next resolves for the response). Deleting the
  // hidden-children rendering (e.g. reverting to an early `return` that
  // omits `children` from the `!ready` branch entirely) must turn this
  // red — proven below by mutation.
  it("renders children in the DOM (not visible) while auth state is not yet ready", () => {
    mockUseAuth.mockReturnValue({
      token: null,
      ready: false,
      setToken: vi.fn(),
      clearToken: vi.fn(),
    });
    render(
      <AdminShell>
        <div data-testid="page-content">Page</div>
      </AdminShell>
    );

    const content = screen.getByTestId("page-content");
    expect(content).toBeInTheDocument();
    expect(content).not.toBeVisible();
    // The loading screen itself must be showing and visible.
    expect(screen.getByTestId("admin-loading")).toBeVisible();
  });

  // (b) The exact regression: the SAME child instance must persist across
  // the ready flip — no unmount+remount. A mount-effect counter is the
  // sharpest way to observe this: a remount runs it twice; a stable tree
  // runs it once, ever, regardless of how many times `ready` flips.
  it("does not remount children when ready flips from false to true", () => {
    let mountCount = 0;
    function CountingChild() {
      useEffect(() => {
        mountCount += 1;
      }, []);
      return <div data-testid="page-content">Page</div>;
    }

    mockUseAuth.mockReturnValue({
      token: null,
      ready: false,
      setToken: vi.fn(),
      clearToken: vi.fn(),
    });
    const { rerender } = render(
      <AdminShell>
        <CountingChild />
      </AdminShell>
    );
    expect(mountCount).toBe(1);

    // Simulate the real `ready` flip (lib/auth.tsx's post-mount effect
    // resolving localStorage) by re-rendering with the new auth state —
    // same child element, same tree, just a different `ready`/`token`.
    mockUseAuth.mockReturnValue({
      token: "dev",
      ready: true,
      setToken: vi.fn(),
      clearToken: vi.fn(),
    });
    rerender(
      <AdminShell>
        <CountingChild />
      </AdminShell>
    );

    // Still exactly 1: no remount happened. Before the fix, this was 2
    // (the `!ready` branch's hidden <div> and the `ready` branch's <main>
    // are different parent elements, so React tears down and rebuilds
    // `children` between them).
    expect(mountCount).toBe(1);
    expect(screen.getByTestId("page-content")).toBeVisible();
  });

  // (b2) Signing in moves from the bare login route to the full chrome: the
  // chrome appears around `children`, which must not be remounted.
  it("does not remount children when sign-in switches from bare to full chrome", async () => {
    const { usePathname } = await import("next/navigation");
    let mountCount = 0;
    function CountingChild() {
      useEffect(() => {
        mountCount += 1;
      }, []);
      return <div data-testid="page-content">Page</div>;
    }
    mockUseAuth.mockReturnValue({
      token: null,
      ready: true,
      setToken: vi.fn(),
      clearToken: vi.fn(),
    });
    vi.mocked(usePathname).mockReturnValue("/admin/login");
    const { rerender } = render(
      <AdminShell>
        <CountingChild />
      </AdminShell>
    );
    expect(screen.queryByTestId("agent-panel")).not.toBeInTheDocument();
    expect(mountCount).toBe(1);

    mockUseAuth.mockReturnValue({
      token: "dev",
      ready: true,
      setToken: vi.fn(),
      clearToken: vi.fn(),
    });
    vi.mocked(usePathname).mockReturnValue("/admin");
    rerender(
      <AdminShell>
        <CountingChild />
      </AdminShell>
    );
    expect(screen.getByTestId("agent-panel")).toBeInTheDocument();
    expect(mountCount).toBe(1);
  });

  // (c) Source-level guard: app/admin/layout.tsx must stay a Server
  // Component. Re-adding "use client" there would silently restore bug #1
  // from the original diagnosis (Next commits the shell before a
  // notFound() thrown by a nested Server Component page can set the
  // response status) — a regression no DOM-level test in this file can
  // see, since jsdom has no concept of RSC/SSR response status at all.
  it('app/admin/layout.tsx carries no "use client" directive', () => {
    const layoutPath = join(__dirname, "..", "layout.tsx");
    const source = readFileSync(layoutPath, "utf-8");
    expect(source).not.toMatch(/^\s*["']use client["'];?\s*$/m);
  });
});
