# @collhive/brand

Design tokens for the CollHive product family. Specced in [UX.md](../../UX.md); implemented here.

## Inside this monorepo

```json
"@collhive/brand": "*"
```

## From an external repo (git URL)

```json
"@collhive/brand": "github:<org>/collhive#main"
```

Pin to a tag for stability once tokens stabilise:

```json
"@collhive/brand": "github:<org>/collhive#brand-v0.1.0"
```

## Exports

### `@collhive/brand/tokens.css`

All CSS custom properties (`--color-*`, `--text-*`, `--radius-*`, `--shadow-*`, `--space-*`, etc.) on `:root`.

```css
@import "@collhive/brand/tokens.css";
```

### `@collhive/brand/tailwind`

Tailwind v3 preset — maps token names to utility class names (`bg-ink`, `text-warm-authority`, etc.).

```ts
// tailwind.config.ts
export default {
  presets: [require("@collhive/brand/tailwind")],
};
```

### `@collhive/brand/colors`

The TypeScript mirror of `tokens.css`'s colours for contexts that cannot read
CSS variables (React Native in `apps/mobile`, the Electron main process):
`colors` (dark), `lightColors` (light, same keys), `composerColors`, and
`withAlpha(color, alpha)` for washes. `colors.mirror.test.ts` pins both
palettes (and the CommonJS twin `colors.cjs`) to `tokens.css`.

### `@collhive/brand/theme`

The System / Dark / Light preference shared by every surface that offers the
switch (admin portal, employee web chat;
the parked desktop app later). Framework-free: `createThemeStore(storageKey)` binds one
surface's `localStorage` key and gives `getStoredTheme()` /
`setStoredTheme()` plus `initScript`, the inline bootstrap `<script>` source
(`buildThemeInitScript(key)`) a root layout renders before first paint. Also
`THEMES`, `THEME_OPTIONS` (order and labels), `DEFAULT_THEME` (`"system"` —
no stored choice follows the OS), `isTheme`, `applyTheme` (writes the literal
value onto `<html data-theme>`) and `resolveTheme`. It lives here because
`tokens.css`'s light rules match only the literal `data-theme` values it
writes.

```ts
import { createThemeStore } from "@collhive/brand/theme";
export const webThemeStore = createThemeStore("collhive_web_theme");
// layout: <script dangerouslySetInnerHTML={{ __html: webThemeStore.initScript }} />
```

The React side — `useThemePreference(store)` and `THEME_SWITCH_OPTIONS` (the
options with their lucide icons) — is in `@collhive/chat-ui`, which already
carries React and lucide; this package stays dependency-free. Consumed as
TypeScript source, so a Next.js app lists `@collhive/brand` in
`transpilePackages`.

## One token source

No app redeclares a `--color-*` token or hard-codes a brand colour value;
`scripts/check-brand-copies.mjs` (`npm run lint:brand-copies`) enforces it.
See UX.md §Brand Identity.
