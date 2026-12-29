import { appHeadMetadata, appViewport } from "@collhive/brand/pwa";
import ServiceWorkerRegistration from "@collhive/chat-ui/src/components/ServiceWorkerRegistration";
import type { Metadata, Viewport } from "next";
import { AuthProvider } from "@/lib/auth";
import { OidcProvider } from "@/lib/oidc";
import { themeInitScript } from "@/lib/theme";
import "./globals.css";

export const metadata: Metadata = {
  title: "CollHive Studio",
  description: "CollHive Studio: set up and run the CollHive AI platform",
  ...appHeadMetadata("studio"),
};

// Installable app: edge to edge (`viewport-fit=cover`); the safe-area padding is on
// `.admin-frame` and the assistant panel (globals.css).
export const viewport: Viewport = appViewport();

export default function RootLayout({ children }: { children: React.ReactNode }) {
  return (
    <html lang="en" className="h-full">
      {/* Dark admin theme: background + text come from globals.css (@layer base:
          body → --color-ink / --color-text-primary). Do NOT set bg-slate-50 /
          text-slate-900 here — those light-theme utilities override the base body
          rule (utilities outrank @layer base in Tailwind v4) and the light body
          shows through as white space wherever the h-screen content doesn't cover. */}
      <body className="h-full antialiased">
        {/* Theme bootstrap — sets `data-theme` on <html> from
            localStorage BEFORE anything below paints, so a reload opens
            directly in the saved theme with no flash. Must be a plain
            synchronous inline script (no src, no async/defer/type=module):
            the browser executes it, in document order, before rendering
            the AuthProvider/OidcProvider tree that follows — see
            lib/theme.ts's themeInitScript for the literal source and
            lib/theme.test.ts for the string that's actually asserted
            against. Deliberately placed here (not app/admin/layout.tsx,
            the other option this change named) so /admin/login, /auth/*
            and the bare "/" redirect are ALSO flash-free, not just pages
            already past the auth guard. */}
        {/* biome-ignore lint/security/noDangerouslySetInnerHtml: fixed, non-user-controlled literal from lib/theme.ts's themeInitScript — no user input reaches this string */}
        <script dangerouslySetInnerHTML={{ __html: themeInitScript }} />
        <AuthProvider>
          <OidcProvider>{children}</OidcProvider>
        </AuthProvider>
        <ServiceWorkerRegistration buildId={process.env.NEXT_PUBLIC_BUILD_ID ?? "dev"} />
      </body>
    </html>
  );
}
