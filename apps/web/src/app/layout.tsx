import type { ReactNode } from "react";
import { loadBranding } from "../lib/branding";
import { webThemeStore } from "../lib/theme";
import "./globals.css";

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
        <meta name="viewport" content="width=device-width, initial-scale=1" />
      </head>
      <body
        style={{
          height: "100dvh",
          margin: 0,
          padding: 0,
          display: "flex",
          flexDirection: "column",
        }}
      >
        {children}
      </body>
    </html>
  );
}
