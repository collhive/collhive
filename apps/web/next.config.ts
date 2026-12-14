import path from "node:path";
import type { NextConfig } from "next";

// The Markdown parse worker bundles micromark. One of its dependencies,
// `decode-named-character-reference`, resolves under the "browser" condition to a
// build that calls `document.createElement`, which a worker does not have, so the
// worker threw on load. Point both bundlers at its table-based (node) build.
const decodeEntities = require.resolve("decode-named-character-reference");

const nextConfig: NextConfig = {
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
  // .next/standalone/apps/web/server.js nesting the Dockerfile's COPY
  // paths and CMD hardcode already works, but only incidentally. Setting it
  // explicitly makes that nesting deterministic instead of inference-based
  // (see Next.js docs on outputFileTracingRoot for monorepos).
  outputFileTracingRoot: path.join(__dirname, "../../"),
  transpilePackages: ["@collhive/brand", "@collhive/chat-ui", "@collhive/types"],
  async rewrites() {
    const backendUrl = process.env.BACKEND_URL ?? "http://localhost:8000";
    return [
      { source: "/api/:path*", destination: `${backendUrl}/api/:path*` },
      { source: "/ws/:path*", destination: `${backendUrl}/ws/:path*` },
    ];
  },
};

export default nextConfig;
