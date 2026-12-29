import { appHeadMetadata, appViewport } from "@collhive/brand/pwa";
import ServiceWorkerRegistration from "@collhive/chat-ui/src/components/ServiceWorkerRegistration";
import type { Metadata, Viewport } from "next";
import type { ReactNode } from "react";
import { loadBranding } from "../lib/branding";
import { webThemeStore } from "../lib/theme";
import "./globals.css";

// Installable app: the icons and Apple home-screen tags, and an edge-to-edge viewport
// (`viewport-fit=cover`; the safe-area padding is on <body>, see `.chat-safe-area`).
// The manifest link comes from app/manifest.ts. The <title> stays the tenant's display name.
// Pages that sign someone in. The worker is installed on the page they land on afterwards.
const SIGN_IN_PATHS = ["/login", "/setup", "/signed-out"];

export const metadata: Metadata = appHeadMetadata("chat");
export const viewport: Viewport = appViewport();

export default async function RootLayout({ children }: { children: ReactNode }) {
  const result = await loadBranding();
  const title = result.ok ? result.branding.displayName : "CollHive";

  return (
    <html lang="en">
      <head>
        {/* Theme bootstrap — sets `data-theme` on <html>
            from localStorage (`collhive_web_theme`; nothing stored = "system")
            before anything paints, so the page opens directly in the chosen
            theme with no flash. A plain synchronous inline script in <head>,
            so it runs before <body> is even parsed. */}
        {/* biome-ignore lint/security/noDangerouslySetInnerHtml: fixed, non-user-controlled literal from @collhive/brand/theme's buildThemeInitScript — no user input reaches this string */}
        <script dangerouslySetInnerHTML={{ __html: webThemeStore.initScript }} />
        <title>{title}</title>
      </head>
      <body
        className="chat-safe-area"
        style={{
          height: "100dvh",
          margin: 0,
          display: "flex",
          flexDirection: "column",
        }}
      >
        {children}
        <ServiceWorkerRegistration
          buildId={process.env.NEXT_PUBLIC_BUILD_ID ?? "dev"}
          skipPathPrefixes={SIGN_IN_PATHS}
        />
      </body>
    </html>
  );
}
