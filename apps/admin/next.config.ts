import { execSync } from "node:child_process";
import { randomBytes } from "node:crypto";
import path from "node:path";
import type { NextConfig } from "next";

// The Markdown parse worker bundles micromark. One of its dependencies,
// `decode-named-character-reference`, resolves under the "browser" condition to a
// build that calls `document.createElement`, which a worker does not have, so the
// worker threw on load. Point both bundlers at its table-based (node) build.
const decodeEntities = require.resolve("decode-named-character-reference");

// Which build this is. The service worker's cache name and its script URL carry it, so a new
// release's worker replaces the old one and deletes its caches. The release image takes it from
// the RELEASE_COMMIT build argument, a checkout from git; a build with neither (a source build in
// a context without .git) gets a fresh random id, so every build is a new one. It is kept in
// COLLHIVE_INTERNAL_BUILD_ID (a private name: CI systems set a plain BUILD_ID) so the build's worker processes, which inherit the environment, agree on it; Next's
// own build id is the same value.
function resolveBuildId(): string {
  const known = process.env.COLLHIVE_INTERNAL_BUILD_ID?.trim();
  if (known) return known;
  let id = process.env.RELEASE_COMMIT?.trim().slice(0, 12) ?? "";
  if (!id) {
    try {
      const sha = execSync("git rev-parse --short=12 HEAD", {
        stdio: ["ignore", "pipe", "ignore"],
      });
      id = sha.toString().trim();
    } catch {
      id = "";
    }
  }
  if (!id) id = randomBytes(6).toString("hex");
  process.env.COLLHIVE_INTERNAL_BUILD_ID = id;
  return id;
}
const buildId = resolveBuildId();

const nextConfig: NextConfig = {
  env: { NEXT_PUBLIC_BUILD_ID: buildId },
  generateBuildId: async () => buildId,
  webpack(config) {
    config.resolve.alias = {
      ...config.resolve.alias,
      "decode-named-character-reference$": decodeEntities,
    };
    return config;
  },
  turbopack: {
    resolveAlias: {
      // Turbopack takes a path relative to the project, not an absolute one.
      "decode-named-character-reference": path.relative(__dirname, decodeEntities),
    },
  },
  // Standalone output produces a minimal self-contained server bundle
  // (.next/standalone) for the Docker runtime image. Requires
  // the build context to be the monorepo root so workspace packages under
  // packages/* get traced correctly.
  output: "standalone",
  // Without this, Next infers the file-tracing root from the nearest
  // lockfile — which happens to be the monorepo root today, so the
  // .next/standalone/apps/admin/server.js nesting the Dockerfile's COPY paths
  // and CMD hardcode already works, but only incidentally. Setting it
  // explicitly makes that nesting deterministic instead of inference-based
  // (see Next.js docs on outputFileTracingRoot for monorepos).
  outputFileTracingRoot: path.join(__dirname, "../../"),
  allowedDevOrigins: ["127.0.0.1"],
  transpilePackages: ["@collhive/brand", "@collhive/chat-core", "@collhive/chat-ui"],
  async redirects() {
    return [
      // /admin/skills was folded into a tab under Automations. Without this, an admin's existing bookmark or
      // browser-autocompleted URL would 404. Permanent because the move is
      // final. (The former /admin/rbac -> /admin/access redirect went with
      // the Access page itself.)
      {
        source: "/admin/skills",
        destination: "/admin/automations/skills",
        permanent: true,
      },
      // /admin/automations has no page of its own now that it holds three
      // tabs (Skills | Blocks | Automations) — this sends it to the Blocks
      // tab, the section's default (it was the whole page there before
      // the tabs existed). Deliberately `permanent: false` (307),
      // UNLIKE the redirect above: that is a genuine retirement
      // (nothing links to /admin/skills any more), but
      // apps/admin/app/admin/_components/AdminShell.tsx's own nav item still points at the
      // bare /admin/automations, so this redirect fires on every session,
      // not just stale bookmarks. A 308 is heuristically cacheable
      // (RFC 7538 §3) with no Cache-Control on the response — if a
      // later change gives the section root a real page or a different default
      // tab, browsers that cached a 308 would keep serving the OLD
      // destination indefinitely, no server-side fix possible. 307 keeps
      // that door open at the cost of one avoidable round-trip per visit
      // for anyone who bookmarks the bare URL directly (nobody does
      // today — the nav link itself targets /admin/automations/blocks
      // directly and never traverses this redirect at all).
      {
        source: "/admin/automations",
        destination: "/admin/automations/blocks",
        permanent: false,
      },
      // /admin/tools has no page of its own: it holds the MCP
      // servers | Environments tabs, and opens on MCP servers. 307, like the
      // Automations root above. The earlier /admin/mcp-servers and
      // /admin/environments are deliberately NOT redirected (no transition;
      // decided by the maintainer, 2026-10-20).
      {
        source: "/admin/tools",
        destination: "/admin/tools/mcp-servers",
        permanent: false,
      },
    ];
  },
  async headers() {
    return [
      {
        // The worker script is never cached by the browser's HTTP cache, so a new release's
        // worker is seen on the next navigation.
        source: "/sw.js",
        headers: [
          { key: "Cache-Control", value: "no-cache" },
          { key: "Content-Type", value: "application/javascript; charset=utf-8" },
        ],
      },
    ];
  },
  async rewrites() {
    const backendUrl = process.env.BACKEND_URL ?? "http://localhost:8000";
    return [
      {
        source: "/api/:path*",
        destination: `${backendUrl}/api/:path*`,
      },
      // The admin agent runs over a WebSocket (/ws/admin/agent). Without this rewrite the WS hits the Next.js app instead of
      // the backend and never connects ("Not connected"). Mirrors apps/web.
      {
        source: "/ws/:path*",
        destination: `${backendUrl}/ws/:path*`,
      },
    ];
  },
};

export default nextConfig;
