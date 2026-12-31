"use client";

import {
  Activity,
  BrainCircuit,
  ChevronLeft,
  ChevronRight,
  Cpu,
  LayoutDashboard,
  MessageSquare,
  Palette,
  ScrollText,
  Server,
  Settings,
  ShieldHalf,
  Sparkle,
  Timer,
  Users,
  UsersRound,
} from "lucide-react";
import Link from "next/link";
import { usePathname, useRouter } from "next/navigation";
import { useCallback, useEffect, useMemo, useState } from "react";
import { useAuth } from "@/lib/auth";
import { useCurrentAdmin } from "@/lib/useCurrentAdmin";
import { usePersistedBoolean } from "@/lib/usePersistedBoolean";
import { AgentPanel } from "./AgentPanel";
import { BrandMark } from "./BrandMark";
import { PageTitleContext } from "./pageTitleContext";
import { SignOutButton } from "./SignOutButton";
import { ThemeSwitch } from "./ThemeSwitch";

// Five groups (Workforce / Access / Intelligence / Governance / Settings),
// same ten items and same overall order as the earlier four-group shape
// (Personas included), just split so
// MCP Servers/Access/Users move out of Workforce into their own "Access"
// group (same ten items, same order).
// Overview stays ungrouped.
//
// The Automations item's `href` points at the Blocks tab
// (`/admin/automations/blocks`), not the bare `/admin/automations` —
// `/admin/automations` is a 307 redirect (see apps/admin/next.config.ts;
// kept temporary, unlike the other two admin redirects, because THIS one
// sits on the path of every session via this very nav link, so an admin's
// browser should never get a reason to cache it past a future
// change to the section's default tab). Since this item's real target is
// one specific tab but it must read "active" across all three
// (`/admin/automations/{blocks,skills,workflows}`), `activePrefix`
// decouples the link target from the active-state prefix match below —
// every other item still matches on its own `href`.
// Every item declares `activePrefix` explicitly (defaulting to its own
// `href` for all but the Automations item) rather than relying on a `??`
// fallback at read time — `as const` infers each object literal's own
// exact shape, so a field present on only SOME items isn't accessible via
// a single destructure across the whole union without TypeScript
// rejecting the build (caught by `next build`'s typecheck, not by any
// test: a good example of why this repo doesn't rely on TS alone for nav
// correctness — see automations/layout.test.tsx for the sociable test
// that actually renders this and asserts the active state).
const NAV_GROUPS = [
  {
    label: null,
    items: [
      {
        href: "/admin",
        activePrefix: "/admin",
        label: "Overview",
        icon: LayoutDashboard,
        id: "nav-dashboard",
      },
      // Live database connections, turns and calls.
      {
        href: "/admin/activity",
        activePrefix: "/admin/activity",
        label: "Activity",
        icon: Activity,
        id: "nav-activity",
      },
    ],
  },
  {
    label: "Workforce",
    items: [
      {
        href: "/admin/personas",
        activePrefix: "/admin/personas",
        label: "Personas",
        icon: Sparkle,
        id: "nav-personas",
      },
      {
        href: "/admin/automations/blocks",
        activePrefix: "/admin/automations",
        label: "Automations",
        icon: Timer,
        id: "nav-automations",
      },
    ],
  },
  {
    label: "Access",
    items: [
      // Decision 2026-10-20: one "Tools" section (MCP servers |
      // Environments tabs, `tools/layout.tsx`) replaces the former separate
      // "MCP Servers" and "Environments" items.
      {
        href: "/admin/tools/mcp-servers",
        activePrefix: "/admin/tools",
        label: "Tools",
        icon: Server,
        id: "nav-tools",
      },
      {
        href: "/admin/users",
        activePrefix: "/admin/users",
        label: "Users",
        icon: Users,
        id: "nav-users",
      },
      {
        href: "/admin/groups",
        activePrefix: "/admin/groups",
        label: "Groups",
        icon: UsersRound,
        id: "nav-groups",
      },
      {
        href: "/admin/security-profiles",
        activePrefix: "/admin/security-profiles",
        label: "Security profiles",
        icon: ShieldHalf,
        id: "nav-security-profiles",
      },
    ],
  },
  {
    label: "Intelligence",
    items: [
      {
        href: "/admin/providers",
        activePrefix: "/admin/providers",
        label: "Providers",
        icon: Cpu,
        id: "nav-providers",
      },
      {
        href: "/admin/models",
        activePrefix: "/admin/models",
        label: "Models",
        icon: BrainCircuit,
        id: "nav-models",
      },
    ],
  },
  {
    label: "Governance",
    items: [
      {
        href: "/admin/audit",
        activePrefix: "/admin/audit",
        label: "Audit Logs",
        icon: ScrollText,
        id: "nav-audit",
      },
    ],
  },
  {
    label: "Settings",
    items: [
      {
        href: "/admin/branding",
        activePrefix: "/admin/branding",
        label: "Branding",
        icon: Palette,
        id: "nav-branding",
      },
      {
        href: "/admin/system",
        activePrefix: "/admin/system",
        label: "System",
        icon: Settings,
        id: "nav-system",
      },
    ],
  },
] as const;

// A plain (non-`const`-inferred) shape, deliberately widened from
// `NAV_GROUPS`' own per-group literal tuple types: `NAV_GROUPS.flatMap(...)`
// does not typecheck here — each group's `items` is its own distinct
// `readonly [...]` tuple type (that's what gives every OTHER usage above
// its literal `href`/`label` string types), so the union TypeScript infers
// across all six groups is not one `flatMap` call can express, and `next
// build`'s typecheck (not `next build`'s bundling — this compiled and ran
// fine, it only failed `tsc`) rejects it. A plain loop with an explicit
// target type sidesteps the inference entirely; each group's items are
// still individually assignable to `NavItem` (a structural subtype), just
// not through `Array.prototype.flatMap`'s own generic signature.
interface NavItem {
  readonly href: string;
  readonly activePrefix: string;
  readonly label: string;
  readonly icon: typeof LayoutDashboard;
  readonly id: string;
}

const ALL_NAV_ITEMS: NavItem[] = [];
for (const group of NAV_GROUPS) {
  ALL_NAV_ITEMS.push(...group.items);
}

function isNavItemActive(pathname: string, matchAgainst: string): boolean {
  return matchAgainst === "/admin" ? pathname === "/admin" : pathname.startsWith(matchAgainst);
}

/** The active top-level nav item, for the top bar breadcrumb — no
 * item matches on, e.g., `/admin/login` (deliberately unguarded, outside
 * every nav item's prefix), so the breadcrumb renders nothing there. */
function activeBreadcrumbMatch(pathname: string): NavItem | null {
  return ALL_NAV_ITEMS.find((item) => isNavItemActive(pathname, item.activePrefix)) ?? null;
}

/**
 * The breadcrumb's non-terminal segment's LINK target — usually just the matched nav
 * item's own `href`, since every nav item's `href` and `activePrefix`
 * are identical today EXCEPT "Automations" (`href:
 * "/admin/automations/blocks"`, `activePrefix: "/admin/automations"` —
 * covering all three tabs: Blocks/Skills/Workflows, per the Automations
 * page's own tab strip). For THAT item, always linking to `href` means
 * every automations sub-page's breadcrumb silently sends the admin to
 * Blocks regardless of which tab they were actually under —
 * `/admin/automations/workflows/new`'s breadcrumb must link back to
 * `/admin/automations/workflows`, not Blocks. Derived from the pathname
 * itself (not one hardcoded route), so a future page under an existing
 * tab needs no new case here — only a genuinely NEW tab would.
 */
function breadcrumbParentHref(pathname: string, matchedItem: NavItem): string {
  if (matchedItem.id === "nav-automations") {
    const tabMatch = pathname.match(/^\/admin\/automations\/(blocks|skills|workflows)\b/);
    if (tabMatch) return `/admin/automations/${tabMatch[1]}`;
  }
  return matchedItem.href;
}

const AGENT_PANEL_WIDTH = 320;
const AGENT_PANEL_COLLAPSED = 48;
export function agentWidthCss(collapsed: boolean): string {
  return `calc(${collapsed ? AGENT_PANEL_COLLAPSED : AGENT_PANEL_WIDTH}px + env(safe-area-inset-right))`;
}
// 220px — the design's `.sidebar` spec.
const SIDEBAR_WIDTH = 220;
const SIDEBAR_COLLAPSED = 48;
// 56px — the design's `.topbar` spec.
const TOPBAR_HEIGHT = 56;

// Routes inside /admin that must be reachable while logged out.
// /admin/setup/[token] is the one-time local-account setup
// link — necessarily reachable with no session at all.
const UNGUARDED_PREFIXES = ["/admin/login", "/admin/setup"];

// The interactive admin chrome: sidebar nav, top bar, auth guard, and the
// Admin MCP Assistant panel. Split out of app/admin/layout.tsx
// so that file can be a plain Server Component — every hook this component
// uses (usePathname/useRouter/useAuth/usePersistedBoolean/useEffect) forces
// "use client" on whatever file declares them.
//
// This split is NECESSARY but was NOT, on its own, SUFFICIENT to close
// worth recording since it's exactly what its own writeup
// predicted would fix it. Splitting the file alone left an unmatched
// /admin/* URL still returning HTTP 200: a second, independent bug lower
// in this same component (the `!ready` early return below) was ALSO
// omitting `children` from the rendered tree, which just as effectively
// kept a nested notFound() (e.g. app/admin/[...catchAll]/page.tsx) from
// ever becoming part of the response Next actually sends — see that
// branch's own comment for the mechanism. Both fixes were required
// together; verified empirically (curl against a built app) rather than
// from the framework's docs, since neither Next.js's own documentation
// nor the plausible-sounding theory alone predicted the second bug.
//
// Restyled ("shell + token sweep") to the design's 220px
// grouped sidebar / 56px top bar shape and to the chrome/surface tokens
// (was `--color-slate`, dark-only in effect since the light theme never
// repainted it). Deliberately left OUT of
// the top bar, despite appearing in the original design: the `⌘K` search shortcut
// and the notifications bell — neither is backed by anything in this app
// (no search index, no notification source), and a decorative control
// that does nothing is worse than no control at all. Revisit once a real
// feature exists behind either. The account block's identity line is
// similarly honest about what's actually known — see useCurrentAdmin.ts.
export function AdminShell({ children }: { children: React.ReactNode }) {
  const pathname = usePathname();
  const router = useRouter();
  const { token, ready } = useAuth();
  const isDevBypass = token === "dev";
  const currentAdmin = useCurrentAdmin();
  const [agentCollapsed, setAgentCollapsed] = usePersistedBoolean("admin_assistant_collapsed");
  const [sidebarCollapsed, setSidebarCollapsed] = usePersistedBoolean("admin_nav_collapsed");

  // The two-level breadcrumb's write side — see
  // pageTitleContext.ts's own header comment for why the published entry
  // carries the pathname it was published for, and why `pathname` is
  // handed DOWN through the context value rather than read a second time
  // by PageHeader itself.
  const [pageTitleEntry, setPageTitleEntry] = useState<{ path: string; title: string } | null>(
    null
  );
  const publishPageTitle = useCallback((path: string, title: string) => {
    setPageTitleEntry((prev) =>
      prev?.path === path && prev.title === title ? prev : { path, title }
    );
  }, []);
  const pageTitleContextValue = useMemo(
    () => ({ pathname, publish: publishPageTitle }),
    [pathname, publishPageTitle]
  );

  const isUnguarded = UNGUARDED_PREFIXES.some(
    (prefix) => pathname === prefix || pathname.startsWith(`${prefix}/`)
  );

  useEffect(() => {
    if (ready && !token && !isUnguarded) {
      router.push("/admin/login");
    }
  }, [ready, token, isUnguarded, router]);

  // While auth state hasn't been read from storage yet, `children` must
  // still render — invisibly, under an opaque loading overlay — rather
  // than being omitted: `ready` starts false
  // on every server render (no localStorage on the server) and flips true
  // almost immediately after client mount (see lib/auth.tsx), so an early
  // return that OMITS `children` entirely means a notFound() thrown by the
  // routed page (e.g. app/admin/[...catchAll]/page.tsx) never becomes part
  // of the tree Next actually renders for the response it sends: the
  // response status is committed against the loading branch, always 200,
  // and the resolved not-found content only reaches the client afterwards
  // as inert RSC payload for hydration to reveal — which is what shipped
  // an HTTP 200 for an unmatched /admin/* URL even after this file stopped
  // being a "use client" component.
  //
  // Below fixes a REGRESSION the first fix
  // above introduced: an early `return` for the `!ready` branch means
  // `children` sits under a DIFFERENT parent element (a bare hidden `div`)
  // than it does once `ready` flips (`<main>`, below) — two structurally
  // different trees. React reconciles by position/type, so a reparented
  // `children` is torn down (unmounted, losing all component state) and
  // rebuilt from scratch under the new parent on every `ready` flip. The
  // fix is a SINGLE return with ONE stable tree: `children` always renders
  // inside the very same `<main>` element below, in the very same position
  // among its siblings, in EITHER state — proven by
  // `AdminShell.mount.test.tsx`, which tracks a mount-effect counter across
  // the flip and asserts it never exceeds 1 (mutation-proven: reverting to
  // the old two-branch shape turns it red at exactly 2). The chrome
  // (`<aside>`/`<main>`/the agent-panel rail) is CSS-`visibility`-toggled
  // in place — never omitted or reparented — and the loading overlay is a
  // conditional SIBLING (`showLoading && <div>...`), which does not shift
  // the chrome's position in the outer div's children array and so does
  // not reparent `children`.
  //
  // How the token actually reaches an outbound request fired during
  // `children`'s first, server-rendered commit is documented where it's
  // implemented, not here: see `lib/client.ts`'s header comment
  // (`useClient`) and `lib/auth.tsx`'s header comment (`getToken`/the boot
  // effect) for the current, authoritative account.
  const showLoading = !ready && !isUnguarded;
  const chromeVisibility = showLoading ? "hidden" : "visible";

  // The fixed panel sits on the right edge, so its width and the main column's right margin both
  // include the right safe-area inset (0 in a browser tab): on a landscape phone the rail still
  // has its full 48px of content beside the notch, and main ends where the panel begins.
  const agentWidth = agentWidthCss(agentCollapsed);
  const sideWidth = sidebarCollapsed ? SIDEBAR_COLLAPSED : SIDEBAR_WIDTH;
  const breadcrumbMatch = activeBreadcrumbMatch(pathname);
  const breadcrumbLabel = breadcrumbMatch?.label ?? null;
  // The second level only ever appears for a route that
  // ISN'T the matched nav item's own top-level href — e.g. "Users /
  // New user" at /admin/users/new, never a redundant "Users / Users"
  // at /admin/users itself, even if that page's own PageHeader title
  // happens to equal the nav label. `pageTitleEntry?.path === pathname`
  // is the staleness guard from pageTitleContext.ts — a route with no
  // PageHeader (most pages today) never shows a second level, and
  // neither does the route just navigated AWAY from one.
  const pageTitle =
    breadcrumbMatch && pathname !== breadcrumbMatch.href && pageTitleEntry?.path === pathname
      ? pageTitleEntry.title
      : null;

  return (
    <PageTitleContext.Provider value={pageTitleContextValue}>
      <div
        className="admin-frame relative flex overflow-clip"
        style={{ background: "var(--color-ink)" }}
      >
        {showLoading && (
          <div
            className="fixed inset-0 flex items-center justify-center"
            style={{ background: "var(--color-ink)", zIndex: 50 }}
            data-testid="admin-loading"
          >
            <span className="text-sm" style={{ color: "var(--color-text-muted)" }}>
              Loading…
            </span>
          </div>
        )}
        {/* ── Sidebar ───────────────────────────────────────────── */}
        {/* On the sign-in and setup routes the chrome is not rendered at all: a bare
            `false` keeps its slot in the children array, so `<main>` and `children`
            keep their position and are not remounted when a sign-in brings it back. */}
        {!isUnguarded && (
          <aside
            className="flex shrink-0 flex-col rounded-none border-r transition-[width] duration-200"
            style={{
              width: sideWidth,
              background: "var(--color-chrome)",
              borderColor: "var(--color-border-dark)",
              visibility: chromeVisibility,
            }}
          >
            <div
              className="flex h-14 shrink-0 items-center gap-3 overflow-hidden border-b px-4"
              style={{ borderColor: "var(--color-border-dark)" }}
            >
              <BrandMark className="h-5 w-5 shrink-0" />
              {!sidebarCollapsed && (
                <span
                  className="text-sm font-bold"
                  style={{ letterSpacing: "0.12em", color: "var(--color-text-primary)" }}
                >
                  COLLHIVE STUDIO
                </span>
              )}
            </div>

            <nav className="flex min-h-0 flex-1 flex-col gap-0.5 overflow-y-auto px-3 py-2">
              {NAV_GROUPS.map((group) => {
                // Group headings are non-interactive labels, not links or
                // collapsibles — and carry no information
                // once collapsed to icon-only, so they don't render then.
                const headingId = group.label
                  ? `nav-group-${group.label.toLowerCase()}`
                  : undefined;
                const showHeading = Boolean(group.label) && !sidebarCollapsed;
                return (
                  // biome-ignore lint/a11y/useSemanticElements: a <fieldset> would render form-control chrome (border/legend) around a nav list; role="group" on a div is the correct ARIA-in-HTML pattern for a labelled nav section
                  <div
                    key={group.label ?? "root"}
                    className="flex flex-col gap-0.5"
                    role="group"
                    aria-labelledby={showHeading ? headingId : undefined}
                  >
                    {showHeading && (
                      <div
                        id={headingId}
                        className="px-3 pt-4 pb-2 text-[10px] font-semibold uppercase"
                        // Explicit 0.08em, not the `tracking-wider` utility
                        // (same root
                        // cause as the dev-bypass pill: this Tailwind v4 app's `tracking-*`
                        // utilities aren't wired to its own `--tracking-*`
                        // tokens). Matches the group label style of the design.
                        style={{ letterSpacing: "0.08em", color: "var(--color-text-muted)" }}
                      >
                        {group.label}
                      </div>
                    )}
                    {group.items.map(({ href, label, icon: Icon, id, activePrefix }) => {
                      const isActive = isNavItemActive(pathname, activePrefix);
                      return (
                        <Link
                          key={href}
                          href={href}
                          data-agent-id={id}
                          className="flex h-9 items-center gap-2.5 rounded-none px-3 text-[13px] font-medium transition-colors"
                          style={{
                            color: isActive
                              ? "var(--color-accent-text)"
                              : "var(--color-text-secondary)",
                            background: isActive
                              ? "color-mix(in srgb, var(--color-warm-authority) 10%, transparent)"
                              : "transparent",
                            borderLeft: isActive
                              ? "2px solid var(--color-warm-authority)"
                              : "2px solid transparent",
                          }}
                        >
                          <Icon size={18} className="shrink-0" />
                          {!sidebarCollapsed && <span className="truncate">{label}</span>}
                        </Link>
                      );
                    })}
                  </div>
                );
              })}
            </nav>

            {/* ── Account block (name, role, Sign out, ThemeSwitch) ──── */}
            <div
              className="shrink-0 border-t p-2"
              style={{ borderColor: "var(--color-border-dark)" }}
            >
              <div className="flex items-center gap-2 p-1">
                <span
                  className="flex h-7 w-7 shrink-0 items-center justify-center rounded-none font-mono text-[10px]"
                  style={{
                    background: "color-mix(in srgb, var(--color-warm-authority) 22%, transparent)",
                    color: "var(--color-accent-text)",
                  }}
                >
                  {currentAdmin.initials}
                </span>
                {!sidebarCollapsed && (
                  <div className="min-w-0 flex-1">
                    <div
                      className="truncate text-[11.5px]"
                      style={{ color: "var(--color-text-primary)" }}
                    >
                      {currentAdmin.label}
                    </div>
                    {currentAdmin.role && (
                      // No border: --color-border-
                      // accent failed 3:1 in light against this pill's ground
                      // when this was decided (it has cleared 3:1 since the
                      // color-contrast fix), and nothing else here carries the "this is a
                      // pill" boundary redundantly. A
                      // background wash replaces it as the sole visual
                      // boundary instead, same idiom as the assistant-toggle
                      // button below.
                      <span
                        className="mt-1 inline-flex items-center rounded-none px-1.5 py-0.5 text-[10px] font-semibold"
                        style={{
                          color: "var(--color-accent-text)",
                          background:
                            "color-mix(in srgb, var(--color-warm-authority) 12%, transparent)",
                        }}
                      >
                        {currentAdmin.role}
                      </span>
                    )}
                  </div>
                )}
              </div>
              <ThemeSwitch collapsed={sidebarCollapsed} />
              <SignOutButton collapsed={sidebarCollapsed} />
            </div>

            <button
              type="button"
              onClick={() => setSidebarCollapsed((v) => !v)}
              className="flex h-10 shrink-0 items-center justify-center rounded-none border-t text-sm transition-colors"
              style={{ borderColor: "var(--color-border-dark)", color: "var(--color-text-muted)" }}
              aria-label={sidebarCollapsed ? "Expand sidebar" : "Collapse sidebar"}
            >
              {sidebarCollapsed ? <ChevronRight size={16} /> : <ChevronLeft size={16} />}
            </button>
          </aside>
        )}

        {/* ── Main content ──────────────────────────────────────── */}
        <main
          className={`flex min-w-0 flex-1 flex-col ${
            // The guarded pages scroll inside their own panel; the unguarded
            // login/setup cards have no panel of their own, so on a short
            // viewport the main column scrolls them instead of clipping.
            isUnguarded ? "overflow-y-auto" : "overflow-clip"
          }`}
          style={{
            marginRight: isUnguarded ? "env(safe-area-inset-right)" : agentWidth,
            visibility: chromeVisibility,
          }}
        >
          {/* ── Top bar — breadcrumb, environment pill, assistant toggle ── */}
          {!isUnguarded && (
            <div
              className="flex shrink-0 items-center gap-4 rounded-none border-b px-6"
              style={{ height: TOPBAR_HEIGHT, borderColor: "var(--color-border-dark)" }}
            >
              <div
                data-testid="topbar-breadcrumb"
                className="min-w-0 truncate whitespace-nowrap text-[13px]"
                style={{ color: "var(--color-text-secondary)" }}
              >
                {breadcrumbLabel && pageTitle && breadcrumbMatch ? (
                  // Two levels — the top nav item plain,
                  // the current page's own title bold, for a
                  // multi-level breadcrumb (e.g. "Workforce / Access"). Only the LAST
                  // segment is bold — matches every one-level route too
                  // (the `else` branch below), which is just this same
                  // rule with a single segment.
                  //
                  // The non-terminal segment is a real `<Link>` — previously
                  // inert text everywhere, so a route with no page-level
                  // back-link of its own (e.g. /admin/users/new,
                  // /admin/providers/new,
                  // /admin/tools/mcp-servers/new, /admin/automations/blocks/new,
                  // /admin/automations/workflows/new) had no click target
                  // back to the section's list at all — only
                  // /admin/personas/new had a dedicated back-link. One fix here closes it for all of them at once, and
                  // means a future new create/edit route needs nothing
                  // extra to get the same back-nav for free.
                  <>
                    <Link
                      href={breadcrumbParentHref(pathname, breadcrumbMatch)}
                      className="hover:underline"
                      style={{ color: "var(--color-text-secondary)" }}
                    >
                      {breadcrumbLabel}
                    </Link>
                    <span className="mx-2" style={{ color: "var(--color-text-muted)" }}>
                      /
                    </span>
                    <b className="font-semibold" style={{ color: "var(--color-text-primary)" }}>
                      {pageTitle}
                    </b>
                  </>
                ) : (
                  breadcrumbLabel && (
                    <b className="font-semibold" style={{ color: "var(--color-text-primary)" }}>
                      {breadcrumbLabel}
                    </b>
                  )
                )}
              </div>
              <div className="flex min-w-0 flex-1 items-center justify-end gap-3">
                {/* Folds the old full-width "DEV AUTH BYPASS" banner into the
                top bar's environment-pill slot — same
                text, same condition, now a pill instead of a strip above
                the page content. */}
                {isDevBypass && (
                  <span
                    data-testid="dev-bypass-pill"
                    // min-w-0 + truncate: on a phone the pill gives way instead of widening the top bar.
                    className="flex h-[26px] min-w-[7rem] items-center rounded-none border px-2 text-[10px] font-semibold uppercase"
                    style={{
                      color: "var(--color-attention)",
                      borderColor: "color-mix(in srgb, var(--color-attention) 40%, transparent)",
                      // --pill-wash-attention (globals.css), not a literal
                      // color-mix() (caught
                      // by the widened contrast walk's light-theme pass): at
                      // a flat 8% wash in both themes this measured 4.416:1 in
                      // light, just under the 4.5:1 floor. The design
                      // treats this exact pill the same way: the wash drops to transparent in light (border +
                      // text carry the colour on the bare surface, 4.96:1),
                      // dark keeps its literal 8% unscoped. See globals.css's
                      // `--pill-wash-*` block for the full rationale.
                      background: "var(--pill-wash-attention)",
                      // Explicit 0.06em rather than
                      // the `tracking-wide` UTILITY: Tailwind v4's tracking-*
                      // classes in this app aren't wired to this project's own
                      // --tracking-* tokens (see UX.md's pre-existing note on
                      // the group-heading label, same root cause) — sidesteps
                      // it here by setting the exact value directly instead of
                      // relying on a utility class that renders something else.
                      letterSpacing: "0.06em",
                    }}
                  >
                    <span className="truncate">
                      DEV AUTH BYPASS — not connected to a real identity provider
                    </span>
                  </span>
                )}
                <button
                  type="button"
                  onClick={() => setAgentCollapsed((v) => !v)}
                  data-agent-id="assistant-toggle"
                  aria-label={
                    agentCollapsed ? "Expand assistant panel" : "Collapse assistant panel"
                  }
                  aria-pressed={!agentCollapsed}
                  className="flex h-[30px] w-[30px] shrink-0 items-center justify-center rounded-none"
                  style={{
                    // No border: --color-border-
                    // accent failed 3:1 in light here too when this was decided
                    // (it has cleared 3:1). The
                    // background wash (already present for the active state)
                    // is the visual boundary now, not the border.
                    color: agentCollapsed
                      ? "var(--color-text-secondary)"
                      : "var(--color-accent-text)",
                    background: agentCollapsed
                      ? "transparent"
                      : "color-mix(in srgb, var(--color-warm-authority) 12%, transparent)",
                  }}
                >
                  <MessageSquare size={16} />
                </button>
              </div>
            </div>
          )}
          {children}
        </main>

        {/* ── Agent Panel ───────────────────────────────────────── */}
        {/* Not rendered signed out, so AgentPanel never opens its socket there. */}
        {!isUnguarded && (
          <div
            className="admin-agent-panel fixed inset-y-0 right-0 flex flex-col rounded-none border-l transition-[width] duration-200"
            style={{
              width: agentWidth,
              background: "var(--color-chrome)",
              borderColor: "var(--color-border-dark)",
              zIndex: 40,
              visibility: chromeVisibility,
            }}
          >
            {/* Collapsed: just an expand affordance. */}
            {agentCollapsed && (
              <button
                type="button"
                onClick={() => setAgentCollapsed(false)}
                className="flex h-full w-full items-center justify-center transition-colors"
                style={{ color: "var(--color-text-muted)" }}
                aria-label="Expand assistant panel"
              >
                <ChevronLeft size={18} />
              </button>
            )}
            {/* Expanded: the panel header. */}
            {!agentCollapsed && (
              <div
                className="flex shrink-0 items-center gap-3 border-b px-4 py-3"
                style={{ borderColor: "var(--color-border-dark)" }}
              >
                <BrandMark className="h-4 w-4 shrink-0" />
                <span
                  className="flex-1 text-sm font-semibold"
                  style={{ color: "var(--color-text-primary)" }}
                >
                  Studio Assistant
                </span>
                <button
                  type="button"
                  onClick={() => setAgentCollapsed(true)}
                  className="transition-colors"
                  style={{ color: "var(--color-text-muted)" }}
                  aria-label="Collapse assistant panel"
                >
                  <ChevronRight size={16} />
                </button>
              </div>
            )}
            {/* AgentPanel stays MOUNTED across collapse/expand (only hidden with CSS)
            so its WebSocket + conversation state survive the toggle — unmounting
            it here used to tear down the socket (WS). */}
            <div className={agentCollapsed ? "hidden" : "flex min-h-0 flex-1 flex-col"}>
              <AgentPanel className="flex-1 overflow-hidden" />
            </div>
          </div>
        )}
      </div>
    </PageTitleContext.Provider>
  );
}
