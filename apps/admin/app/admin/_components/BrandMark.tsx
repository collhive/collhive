/**
 * The CollHive logo mark, theme-correct via CSS — never JS. Renders BOTH `mark-white.svg` (dark theme) and
 * `mark-dark.svg` (light theme) as siblings and lets `.brand-mark-dark`/
 * `.brand-mark-light` (globals.css) show/hide the right one via the same
 * `data-theme`/`prefers-color-scheme` selector shape tokens.css's own
 * light/system blocks use — so there's never a client-side flash (no
 * `useTheme()` mount effect to wait on) and it works even with JS
 * disabled.
 *
 * Both images are `alt=""`: every one of this component's four call
 * sites (the sidebar brand row, the assistant-panel header, the login
 * card, the setup card) already sits right next to its own visible
 * "COLLHIVE STUDIO" or "Admin MCP Assistant" text — the mark is decorative there,
 * and a non-empty `alt` would have a screen reader announce the name
 * twice. (Standardises three of the four pre-existing call sites, which
 * had `alt="CollHive"` — the fourth already used `alt=""`.)
 */
export function BrandMark({ className }: { className?: string }) {
  return (
    <>
      {/* biome-ignore lint/performance/noImgElement: static SVG asset */}
      <img src="/mark-white.svg" alt="" className={`brand-mark-dark ${className ?? ""}`} />
      {/* biome-ignore lint/performance/noImgElement: static SVG asset */}
      <img src="/mark-dark.svg" alt="" className={`brand-mark-light ${className ?? ""}`} />
    </>
  );
}
