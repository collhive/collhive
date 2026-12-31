# CollHive — UI Specification

## For Claude Code Implementation

This document is the **canonical visual + interaction spec** for both CollHive surfaces (Admin Portal + Electron Chatbox). It is the design counterpart to:

- **ARCHITECTURE.md** — defines *what* exists (tables, agents, RBAC, AgentAction types). When this doc and ARCHITECTURE.md disagree, ARCHITECTURE.md wins; this doc is wrong and should be fixed.
- **ARCHITECTURE.md §Roadmap** — the phased build (all shipped: the shared UI as `@collhive/chat-ui` + `@collhive/chat-core`, the Admin Portal and the employee web app; the desktop and mobile apps are parked, outside this repository) plus the open forward-looking epics. Forward work lives as GitHub issues.
- **`ux-assets/`** — calibrated SVG asset library. The mark, wordmark, app icons, tray icons, and favicons live there. Whenever this doc mentions "use the mark" or "logo lockup", the file path under `ux-assets/` is named explicitly. See `ux-assets/README.md` for the full file inventory.
- **Design pages** are not kept in the repo (decision 2026-12-09): the rules a design page sets are written into this document, and where a screen deviates from its original design the deviation is recorded here.

-----

## Brand Identity

### Product names (decision 2026-12-09)

- **CollHive** is the product, and the name of the employee chat surfaces (web, desktop, mobile). Their wordmark reads `COLLHIVE`.
- **Spelling:** `CollHive` (capital H) in any text a person reads; `COLLHIVE` in the all-caps wordmark; lowercase `collhive` where a name is all lowercase (package names `@collhive/*`, the `collhive` service module, URLs, domains, header and cookie names); `CollHive` / `collHive` inside mixed-case code names (`CollHiveApi`, `window.collHiveApi`).
- **CollHive Studio** is the admin surface (`apps/admin`): its page title, the sign-in and setup pages, and the sidebar wordmark `COLLHIVE STUDIO`. On-screen text calls it **Studio** ("Active members can use Studio through this group"), never "the admin portal".
- **Admin** stays the name of the permission (`users.role = 'admin'`, a group's members-are-admins, the Studio Assistant), not of the surface. Studio is where admins work.
- Unchanged by the naming: the `/admin` routes, the `/api/admin/*` paths and the `apps/admin` folder.

### Concept

**“The controlled gateway.”**
CollHive sits between people and systems, enforcing identity, permissions and audit on every action.

Three brand pillars drive every UI decision: **Governed · Secure · Auditable**

-----

## Design Tokens

> **Implementation:** these tokens ship as `packages/brand/src/tokens.css` (`@collhive/brand/tokens.css`). UX.md is the canonical spec; the file is the canonical artefact. Edits land in both — file change first, UX.md update in the same PR.

### Color Palette

```css
:root {
/* Core */
--color-ink: #0D0F12; /* Primary background, dominant dark surface */
--color-slate: #1A1F28; /* Secondary dark surface, cards on dark bg */
--color-stone: #E6E6E5; /* Light background, muted surfaces */
--color-warm-authority: #C8AB6B; /* Gold — primary accent, CTAs, active states */
--color-sand-accent: #E2DBC8; /* Soft gold — hover states, subtle highlights */

/* Semantic */
--color-bg-primary: var(--color-ink);
--color-bg-secondary: var(--color-slate);
--color-bg-light: var(--color-stone);
--color-accent: var(--color-warm-authority);
--color-accent-soft: var(--color-sand-accent);

/* Text */
--color-text-primary: #FFFFFF;
--color-text-secondary: #A8A8A8;
--color-text-muted: #949494; /* fixed — see below; was #5C5C5C */
--color-text-on-light: var(--color-ink);

/* Chrome / Surface / Elevated (the original design split) */
--color-chrome: #1A1F28; /* sidebar / assistant-panel frame */
--color-surface: #1A1F28; /* content floating on the ground (dialogs, save bar, footnotes) */
--color-surface-elevated: #20262F; /* one step up from surface (kebab menus, sticky table header) */
--color-accent-text: #C8AB6B; /* the accent used as literal text/icon colour, not a fill */
--color-on-accent: #0D0F12; /* fixed ink text on a solid accent fill — never flips with theme */

/* Status */
--color-success: #4CAF7D;
--color-error: #E26565; /* raised — see below; was #E05C5C */
--color-warning: #C8AB6B; /* reuse gold — fits brand */
--color-info: #5E90C0; /* raised — see below; was #5C8FBF */

/* Borders */
--color-border-dark: rgba(255, 255, 255, 0.35); /* fixed — see below; was rgba(255,255,255,0.08) */
--color-border-light: rgba(0, 0, 0, 0.10);
--color-border-accent: rgba(200, 171, 107, 0.54); /* raised — see below; was 0.40 */
}

:root[data-theme="light"] {
--color-ink: #F6F4EF;
--color-chrome: #EBE7DE;
--color-surface: #FBF9F5;
--color-surface-elevated: #EFECE5;
--color-accent-text: #6F5932;

--color-text-primary: #0D0F12;
--color-text-secondary: #4A4A4A;
--color-text-muted: #646464; /* fixed — see below */

--color-border-dark: rgba(13, 15, 18, 0.48); /* fixed — see below */
--color-border-accent: rgba(111, 89, 50, 0.71); /* raised — 71% of the light accent-text */

--color-success: #27764A;
--color-error: #C0392B;
--color-attention: #BD3F0C;
--color-info: #2F6FA3;

/* --color-warm-authority (the accent FILL) and --color-on-accent are
   deliberately unchanged — same gold, same fixed ink, in both themes. */
}
```

`@media (prefers-color-scheme: light)` re-declares the same light block, scoped to `:root[data-theme="system"]` — the literal attribute value, not "absent or system" (scoping on an ABSENT attribute would fire on every other consumer of this shared file too — `apps/web`'s bare `<html>`, Electron, `packages/chat-ui` — under any light-preference OS, none of which ever set `data-theme` in any form). The admin portal's and the employee web chat's inline bootstrap scripts always write one of the three literal values, including `"system"` itself, so requiring the literal costs them nothing while keeping every consumer that never sets the attribute (Electron, which has no theme switch, `apps/mobile` has no CSS at all) provably immune. An explicit `"dark"`/`"light"` choice still always wins over the OS preference. See "Theme switch" below.

#### Contrast — every token pair meets WCAG AA

Shortfalls in the original brand palette, found auditing the light theme
and confirmed pre-existing in dark too. All are fixed by raising the token
(lightness or mix only; hue kept), so every surface that imports
`tokens.css` inherits the fix with no per-site change. `--color-border-dark`
and `--color-text-muted` were raised; `--color-border-accent`
(until then reclassified as decorative) and the dark
`--color-error`/`--color-info` were raised:

| Token | Theme | Old → new | Measured after (floor) |
|---|---|---|---|
| `--color-border-dark` | dark | 8% → 35% white | ground 3.19, surface/chrome 3.20, elevated 3.14 (3:1) |
| `--color-border-dark` | light | 10% (the light design's value; never shipped) → 48% ink | ground 3.31, surface 3.34, chrome 3.23, elevated 3.26 (3:1) |
| `--color-text-muted` | dark | `#5C5C5C` → `#949494` | ground 6.33, surface/chrome 5.45, elevated 5.02 (4.5:1) |
| `--color-text-muted` | light | `#8A8A8A` (the light design's value; never shipped) → `#646464` | ground 5.38, surface 5.63, chrome 4.80, elevated 5.02 (4.5:1) |
| `--color-border-accent` | dark | 40% → 54% gold (was 2.32 on ground) | ground 3.28, surface/chrome 3.14, elevated 3.03 (3:1) |
| `--color-border-accent` | light | 40% gold (inherited, 1.30 on ground) → 71% of the light `--color-accent-text` `#6F5932` | ground 3.23, surface 3.31, chrome 3.02, elevated 3.10 (3:1) |
| `--color-error` | dark | `#E05C5C` → `#E26565` (was 4.24 on elevated) | ground 5.74, surface 4.95, elevated 4.55 (4.5:1) |
| `--color-info` | dark | `#5C8FBF` → `#5E90C0` (was 4.45 on elevated) | ground 5.69, surface 4.90, elevated 4.51 (4.5:1) |

Light needs a different mix for `--color-border-accent` because the gold
fill itself stays under 3:1 on the light grounds even fully opaque (2.01:1).
The raised border-accent also makes the chat bubbles' tails (shape A,
drawn in the bubble's border token over the ink ground) visible in light.
One known residual: the two `packages/chat-ui` buttons that paint
`--color-text-primary` on a solid `--color-error` fill (Revoke, Disconnect)
were already under 4.5:1 (3.59:1) and are 3.34:1 after the raise; a
chat-ui restyle redraws them.

The full contrast table (every pair the light-theme token audit covers,
plus both border tokens on all four backgrounds, both themes) is computed
from the real `tokens.css` values by
`packages/brand/src/tokens.contrast.test.ts`, which gates every pair with no
exemptions and pins the bubble tails by name. `--color-error-on-elevated`
exists alongside `--color-error` for literal error text painted on a
translucent wash of itself (a `ConfirmModal` danger button, a
`StatusBadge`/`Pill`/`MetricCard` delta on a nested card wash): it keeps
more headroom than `--color-error` for the nested-wash case.

**One token file for every surface.** `apps/admin`,
`apps/web` and `apps/desktop` all import `@collhive/brand/tokens.css`;
`apps/mobile` and the Electron main process read the TypeScript mirror
`@collhive/brand/colors` (`colors` dark, `lightColors` light, both pinned to
`tokens.css` by `colors.mirror.test.ts`; React Native washes go through its
`withAlpha(color, alpha)`). Desktop and mobile stay dark until their theme
switches: nothing in either selects the light values yet. No app
redeclares a `--color-*` token or hard-codes a brand hex value (nor, in
`apps/mobile`, a brand `rgb()` triple): `scripts/check-brand-copies.mjs`
(`npm run lint:brand-copies`; part of `npm run lint`, run by CI's Lint job, exercised
by `packages/brand/src/no-hand-copies.test.ts`) fails on any, with a short
reasoned allowlist (`scripts/check-brand-copies.allowlist.json`: the
tenant `primary_color` seed and the stored automation path colours). JSON
is not scanned: `apps/mobile/app.json`'s splash colour stays a literal
`#0d0f12`.

#### Theme switch

A per-user, per-browser preference — **not** tenant config, unrelated to
any `get_tenant_config`-style assistant tool. Three states: `system`
(default) / `dark` / `light`. Offered on two surfaces, each with its own
storage key so the two never share a choice when served from one origin:

| Surface | Control | `localStorage` key | Bootstrap script |
|---|---|---|---|
| Admin portal | sidebar footer, next to the account/Sign-out area (`apps/admin/app/admin/_components/ThemeSwitch.tsx`) — a three-button segmented control | `collhive_admin_theme` (`apps/admin/lib/theme.ts`) | first child of `<body>` in `apps/admin/app/layout.tsx` |
| Employee web chat | the settings menu's first group (the user badge in the chat header opens it): a **"Theme"** label, then System / Dark / Light as `menuitemradio` buttons, then a separator, then the menu's existing items (Tokens, Tools I'm not asked about, Automations, Sign out). Picking one applies and stores it at once and leaves the menu open | `collhive_web_theme` (`apps/web/src/lib/theme.ts`) | in `<head>` of `apps/web/src/app/layout.tsx` |

Both use the same icons, order and labels — System (Monitor), Dark (Moon),
Light (Sun) — from one list (`THEME_SWITCH_OPTIONS` in `@collhive/chat-ui`,
over `THEME_OPTIONS` in `@collhive/brand/theme`). **No stored choice means
`system`** on both (the web chat's default decided 2026-10-08,
the same as the admin's).

- **One implementation.** The framework-free half (`createThemeStore(key)`
  — read/write of the stored choice, `buildThemeInitScript(key)`,
  `applyTheme`, `resolveTheme`) is `@collhive/brand/theme`; the React hook
  (`useThemePreference(store)`) and the options with icons are in
  `@collhive/chat-ui`. Each surface only binds its key. The admin's bootstrap
  script is byte-identical to the one it shipped before it moved to the shared package (pinned by
  `packages/brand/src/theme.test.ts`).
- **Storage:** the stored value is written verbatim onto
  `<html data-theme="...">` — including the literal `"system"` value,
  never leaving the attribute absent, so the DOM state is always
  unambiguous. A storage-denied read falls back to writing
  `data-theme="system"` explicitly (not leaving the attribute unset),
  so a storage-denied user on a light OS still gets the light theme.
- **No flash on reload:** a synchronous inline `<script>` in the root
  layout reads the stored value and sets `data-theme` on `<html>` before
  anything renders — on the web chat, before `<body>` even exists
  (`apps/web/e2e/web-dark-scoping.spec.ts` asserts it at `<body>`'s
  creation).
- **`system` follows the OS live:** `@media (prefers-color-scheme:
  light)` in `tokens.css` repaints the tokens with no JS, scoped to the
  literal `:root[data-theme="system"]` — never merely "attribute
  absent," which is what the consumers that do not offer the switch yet
  (Electron, `packages/chat-ui` rendered by it) always are, keeping them
  immune to this rule regardless of the visitor's OS. An explicit
  `dark`/`light` choice never moves with the OS. `useThemePreference`
  tracks a `matchMedia` listener (only while `system` is active) to keep
  the switch UI's own "currently effective" state in sync.
- **Keyboard (web chat menu):** opening the settings menu focuses its first
  item; ArrowDown/ArrowUp move through the three theme options and then the
  menu items, wrapping at either end; Home/End jump to the ends;
  Enter/Space pick; Escape closes the menu and returns focus to the user
  badge.
- **Desktop stays dark.** The settings menu shows the
  Theme group only when the host's `PlatformAdapter` implements
  `getThemeStorageKey()` — the web adapter does, the Electron adapter does
  not — so the desktop menu is unchanged and its `<html>` never carries a
  `data-theme` (pinned by `apps/desktop/src/renderer/themeGroup.test.tsx`).
  The desktop app can later add the key (persisted through the app's own local state) and its
  bootstrap. The chat screens themselves are not yet restyled for light:
  the switch and the contract exist; the restyle is separate.

#### Colour rule — tokens only, lint-enforced

**Every colour anywhere under `apps/admin` (its whole source tree — `app`,
`lib`, `components`, `hooks`, `test-support`, root config files; `e2e` is
the one directory this deliberately never covers, since its specs have
their own typecheck gate) comes from a `packages/brand` token** —
`var(--color-...)` directly, or `color-mix(in srgb, var(--color-...) N%,
transparent)` for a translucent wash of one. Never a raw Tailwind
default-palette colour utility on any hue Tailwind ships (`text-white`,
`bg-white`, `border-white/*`, `bg-slate-*`, `text-zinc-*`, `border-red-*`,
...; this app has exactly one palette), never a literal hex (6- or
3-digit), `hsl()`/`hsla()`, or `rgb()`/`rgba()` triple, never a bare CSS
colour keyword (`"white"`, `"gray"`, ...) as a style value, and never the
legacy `--color-slate` var directly (use `--color-chrome`/`--color-
surface`/`--color-surface-elevated` — see §Design Tokens above for which
one).

**Enforced by `apps/admin/scripts/check-colors.cjs`** (`npm run
lint:colors`; wired into the root `lint:colors` script, `.pre-commit-
config.yaml`, and CI's lint job) — a static scan of every `.ts`/`.tsx`/
`.css`/`.cjs`/`.mjs`/`.js` file under the whole `apps/admin` tree (`e2e`
and the lint's own `scripts` directory excluded) for exactly the
forbidden classes/literals above, comments stripped first. A pure-black
`rgb(a)(0,0,0,...)` triple is exempt unconditionally (decorative
box-shadow/scrim elevation, the design's own
carve-out); every other literal needs an entry in `check-colors.
allowlist.json` (same directory) with a `file`, the `contains` substring
that must appear on the offending line (or `"*"` for a whole file), and a
`reason` — the lint also fails on a stale entry that matches nothing.
The allowlist covers: `PlotlyChart.tsx` (a dark-only chart-library layout
config needing literal colour strings), the branding page's
`primary_color` field default (a free-form colour picker's starting
point), seven toggle-switch knobs (`bg-white`, a decorative thumb that
stays white in both themes — the coloured track behind it carries the
theme signal), and `UserAvatar.tsx`'s `hsl(${hue}, ...)` identicon fill
(a deterministic per-user hue, not a hardcoded colour).

**The lint only catches a raw literal — it can't tell you which token is
the RIGHT one.** `--color-warm-authority` is the accent **fill**: a solid
background (a primary button, an active nav item's wash, a selected
row). Once something sits ON that fill — a button's label, an icon over
a solid gold circle — the foreground needs `--color-on-accent` instead:
fixed dark ink in BOTH themes, because text on a solid fill must stay
readable regardless of which theme darkened or lightened everything
else. Elsewhere — an icon, a tab label, a pill's text, a breadcrumb link
— gold is literal foreground colour with no solid fill behind it (a bare
page/chrome background, or at most a translucent wash); that case needs
`--color-accent-text`, which equals the fill in dark but darkens in
light for 4.5:1. Using the fill token or the ground token
(`--color-ink`, which flips light/dark and is right for a page/dialog
BACKGROUND, wrong for text on a fill) as literal foreground colour is
the mistake to watch for in either of those two real cases — both are
already valid tokens, just the wrong one for the job, so only a live
rendered-DOM contrast walk catches it, never the static lint.

**Native `<select>` popups and the browser's own `color-scheme` hint**
follow the same token/theme rules as every other popover surface:
`globals.css`'s `select option` rule reads `--color-surface-elevated`
(the same token every OTHER popover — kebab menus, sticky table
headers, the model-discovery dropdown — already uses), and the CSS
`color-scheme` property (which drives the BROWSER's own native-control
rendering — scrollbars, a `<select>`'s popup list — independently of any
CSS rule) is set on `:root` per theme, the same three-state selector
shape (explicit `data-theme`, the `system` media-query block scoped to
the literal `data-theme="system"`) every other theme-driven rule in this
file uses.

**`UserAvatar.tsx`'s per-user identicon fill** is a deterministic hue
from the user's id/name/email, rendered as `hsl(hue, 50%, L%)`, paired
with `--color-text-primary` (white in dark, dark ink in light) — the
fill's LIGHTNESS is per-theme (28% dark, 76% light), tuned so the WORST
of all 360 hues still clears 4.5:1 in both themes, verified by
`UserAvatar.contrast.test.ts`'s full-hue-range iteration. `PersonaAvatar.tsx`'s
own small fixed palette follows the same rule the opposite way: text is
always `--color-text-primary` (never one of the palette's fill colours
as literal text) — the fill stays background-only, verified 10.7–13.2:1
across every palette entry, both themes.

**`--pill-wash-{success,error,attention,info}`** (`apps/admin/app/
globals.css`) exist for the cases where the design genuinely wants
literal-coloured text on a wash of the SAME colour (a status badge's
green "Confirmed", not plain ink) — swapping the text to
`--color-text-primary` there would throw away the design intent, and
raising the wash strength instead just makes the same-hue-on-same-hue
contrast problem worse as the ground gets darker. Dark keeps a literal
wash; light drops it to `transparent` (text/dot alone carry the colour
there, on the bare surface) — the fix the design's own
success, error and warn pills and the dev-environment pill already
specify. Every call site references the token, never a literal
`color-mix()`, so a future theme adjustment touches one place.

**The CollHive logo mark is theme-correct via CSS, never JS.**
`apps/admin/app/admin/_components/BrandMark.tsx` renders both
`mark-white.svg` (dark) and `mark-dark.svg` (light) as siblings;
`globals.css`'s `.brand-mark-dark`/`.brand-mark-light` rules show/hide
the right one via the same `data-theme`/`prefers-color-scheme` selector
shape as every other theme-driven rule — no mount effect, no flash,
works with JS disabled. All four of the shell's logo call sites (the
sidebar brand row, the assistant-panel header, the login card, the setup
card) go through this one component, each with `alt=""` (decorative,
next to a visible text label).

#### Automation Composer palette

A dedicated `--color-composer-*` token set for the Automation Composer screen (`packages/chat-ui`'s Automations nav destination) — `packages/brand/src/tokens.css` is the source of record (the original design handoff, `docs/design/automation-composer/`, was removed 2026-09-08 once the composer had shipped). This is a deliberately different near-black warm palette from the core tokens above; it is scoped to the composer only, never substituted for or by the core tokens. The full value list (surfaces, borders, text, accents, and the accent/blue/danger/logic/ok washes) lives in `packages/brand/src/tokens.css` and its TS mirror `packages/brand/src/colors.ts` (`composerColors`). Two tokens (`--color-composer-ok-border`, `--color-composer-ok-wash-10`) were added beyond the handoff's own summary token table because its §Shell section's ACTIVE status pill needs them but the table omitted them — a handoff inconsistency, not an invention.

Typography adds `--font-composer-sans` (`"Helvetica Neue", Helvetica, Arial, sans-serif`) and `--font-composer-mono` (`"IBM Plex Mono", monospace`) — distinct from the app-wide families below, per the handoff. No web font is bundled for IBM Plex Mono; it falls back to the generic `monospace` family.

### Typography

```css
:root {
/* Font families */
--font-display: 'Inter', system-ui, sans-serif; /* headings, UI labels */
--font-body: 'Inter', system-ui, sans-serif; /* body text */
--font-mono: 'JetBrains Mono', 'Fira Code', monospace; /* code, JSON, IDs */

/* Scale (matches packages/brand/src/tokens.css —
   the table had drifted from the token file: --text-xs
   was 11px against a real build's 12px, --text-2xl was 32px against 24px.
   --text-xl retired entirely — once --text-2xl's
   fix made it numerically equal --text-xl's own long-standing 24px, the
   two were a literal duplicate rung with no distinct design-driven value
   of its own (the page-header h1 is the ONLY 24px definition
   anywhere in the design); every one of --text-xl's ~13 earlier `<h1
   className="text-xl">` consumers is the exact same "page/detail-view
   heading" role --text-2xl and PageHeader.tsx's own title already serve,
   so they were moved onto --text-2xl instead of inventing a value nothing
   ever asked for. Removed from both tokens.css and the Tailwind preset's
   fontSize scale — a future `text-xl` usage falls back to Tailwind's own
   stock default (1.25rem/20px) rather than reviving this project's own
   duplicate.

   The font-size is unchanged, but this move is NOT a zero-pixel change
   overall — Tailwind v4
   pairs a LINE-HEIGHT with each named rung (`text-xl`: 33.6px at 24px
   font-size; `text-2xl`: 32px at the same 24px), and this project's own
   preset only ever overrode the font-size half, never line-height. Each
   of the 13 migrated headings loses 1.6px of line box — cosmetic, and
   not restored via a `--text-2xl--line-height` override (the old 33.6px
   was itself an accident of which Tailwind class each heading happened
   to pick, never a design-specified value), but real. */
--text-xs: 12px;
--text-sm: 13px;
--text-base: 14px;
--text-md: 16px;
--text-lg: 20px;
--text-2xl: 24px;
--text-3xl: 48px;

/* Weight */
--weight-regular: 400;
--weight-medium: 500;
--weight-semibold: 600;
--weight-bold: 700;

/* Letter spacing */
--tracking-tight: -0.02em;
--tracking-normal: 0em;
--tracking-wide: 0.08em; /* ALL CAPS labels, nav items */
--tracking-wider: 0.06em; /* uppercase-label tracking (was 0.12em) */
}
```

### Spacing & Sizing

```css
:root {
--space-1: 4px;
--space-2: 8px;
--space-3: 12px;
--space-4: 16px;
--space-5: 20px;
--space-6: 24px;
--space-8: 32px;
--space-10: 40px;
--space-12: 48px;
--space-16: 64px;

/* Border radius */
--radius-sm: 4px;
--radius-md: 8px;
--radius-lg: 12px;
--radius-xl: 16px;
--radius-full: 9999px;

/* Shadows */
--shadow-sm: 0 1px 3px rgba(0,0,0,0.4);
--shadow-md: 0 4px 16px rgba(0,0,0,0.5);
--shadow-lg: 0 8px 32px rgba(0,0,0,0.6);
--shadow-accent: 0 0 0 1px rgba(200,171,107,0.3), 0 4px 16px rgba(200,171,107,0.1);
}
```

-----

## Logo & Mark Usage

### Primary Logo

- Mark: closed rectangular frame with bottom notch + gold accent bar (geometry detailed in `ux-assets/README.md`).
- Wordmark: **`COLLHIVE`** in all caps (the admin surface: `COLLHIVE STUDIO`), `--font-display` (Inter), `--weight-bold`, `--tracking-wider` — see §Product names for the spelling rules.
- Tagline: `ENTERPRISE AI ORCHESTRATION LAYER` in `--text-xs`, `--tracking-wide`, `--color-warm-authority`. Sits beneath the wordmark in the full lockup.
- Minimum size: 120px wide for full lockup; 32px for icon-only.

### Asset Files

Use these files directly — do not redraw the mark inline:

| Use case | File |
|---|---|
| Mark only, dark background | `ux-assets/svg/mark-white.svg` |
| Mark only, light background | `ux-assets/svg/mark-dark.svg` |
| Mark with `currentColor` for CSS-driven theming | `ux-assets/svg/mark.svg` |
| Mark, monochrome (print, single-colour contexts) | `mark-mono-white.svg` / `mark-mono-dark.svg` |
| Mark, disabled / muted state | `ux-assets/svg/mark-mono-grey.svg` |
| Empty-state watermark (25% opacity) | `ux-assets/svg/mark-mono-ghost.svg` |
| Full lockup (mark + wordmark + tagline), dark | `ux-assets/svg/logo-primary-dark.svg` |
| Full lockup, light | `ux-assets/svg/logo-primary-light.svg` |
| Horizontal lockup (mark + wordmark side-by-side) | `ux-assets/svg/logo-horizontal-{dark,light}.svg` |

### Usage Rules

- **Dark backgrounds (`--color-ink`, `--color-slate`):** use `mark-white.svg` + white wordmark + gold tagline
- **Light backgrounds (`--color-stone`):** use `mark-dark.svg` + dark wordmark + gold tagline
- **Monochrome contexts:** use `mark-mono-white.svg` or `mark-mono-dark.svg` — no gold
- Never rotate, stretch, recolor, or add drop shadows to the mark
- Always maintain clear space equal to the height of the `C` in `COLLHIVE` on all sides

### App Icons (Electron Tray + macOS/Windows)

App icon backgrounds (rounded square wrappers around the mark) are pre-baked as `monogram-*.svg`:

| Surface | File |
|---|---|
| Default app icon (ink rounded square) | `ux-assets/svg/monogram-dark.svg` |
| Slate variant | `ux-assets/svg/monogram-slate.svg` |
| Light variant | `ux-assets/svg/monogram-light.svg` |
| Gold variant (collateral only — not for production app icon) | `ux-assets/svg/monogram-gold.svg` |
| macOS menu bar tray (16×16, transparent bg) | `ux-assets/icons/tray-icon-16.svg` |
| Retina menu bar (32×32) | `ux-assets/icons/tray-icon-32.svg` |
| Browser tab favicon (32×32 with bg) | `ux-assets/icons/favicon.svg` |
| iOS/iPadOS home screen (180×180) | `ux-assets/icons/apple-touch-icon.svg` |

For Electron `electron-builder.yml` packaging see `ux-assets/README.md` §Electron — App Icons. Generate `.icns` / `.ico` / `.png` from `monogram-dark.svg` at the platform's required size.

-----

## Surface System

CollHive uses a layered dark-first surface hierarchy. Every screen is built from these layers:

```
Layer 0 — Page background: --color-ink (#0D0F12)
Layer 1 — Sidebar / rails: --color-slate (#1A1F28)
Layer 2 — Cards / panels: rgba(255,255,255,0.04)
Layer 3 — Hover states: rgba(255,255,255,0.06)
Layer 4 — Active/selected: rgba(200,171,107,0.10)
Layer 5 — Accent surface: rgba(200,171,107,0.15)
```

Borders between layers use `--color-border-dark` (`rgba(255,255,255,0.08)`).

-----

## Component Library

### Admin primitives

The Admin Portal's own primitives, built in
`apps/admin/app/admin/_components/` (one component per file) from the
original component design (dark and light). **Sharp corners (radius 0), the token set
from §Design Tokens above, and the sizes/paddings in
the component design are canonical for every one of these** — the
older "Buttons"/"Form Inputs"/"Status Badges"/"Cards"/"Tables"/"Sidebar
Navigation" subsections further below are the pre-restyle, rounded-corner
spec, superseded for the admin by the primitives listed here; they are
left in place only because `packages/chat-ui` (the Electron/employee web
app surfaces) still follows them. A dev-only gallery route
(`/admin/gallery`, rendered only when `dev_auth_enabled`) renders every
one of them in every state, backing a Playwright dimension/padding/
radius/position/font-size measurement spec and the contrast walk below.

| Primitive | File | States | Original design class (reference only) |
|---|---|---|---|
| `PageHeader` | `PageHeader.tsx` | title (+description, +actions slot); publishes `{path, title}` for `AdminShell`'s two-level breadcrumb (see Root Layout below) | `.pagehead` |
| `FilterRow` | `FilterRow.tsx` | with/without search box, arbitrary filter children, with/without count | `.filterrow`/`.searchfield` |
| `SegmentedControl` | `SegmentedControl.tsx` | each option active (`radiogroup`/`radio`, arrow-key roving focus, `useId()`-scoped ids) | `.segmented`/`.seg` |
| `DataTable` | `DataTable.tsx` | populated, sortable header (`aria-sort`, sticky), loading, empty (+ optional action), paginated ("1–50 of N") or footerless (`hideFooter`)/headerless (`hideHeader` — a pinned single-row table sitting directly above the main table's identical header); optional trailing `RowMenu` column; optional per-row `renderRowContent` (replaces a row in place, e.g. an `InlineRevealBand`) and `renderBelowRow` (an additional row beneath, e.g. an `InlineEditorBand`/`InlinePanel`); a column's own `className` fully replaces the cell's default styling; `layout="fixed"` (default `"auto"`) + a per-column `width` + `rowMenuColumnWidth` render a `<colgroup>` locking every column's width regardless of content, for a narrow, width-constrained rail whose auto-computed content width would otherwise overflow its container and push the trailing kebab off-screen; `selectedRowId` applies the same persistent background wash a hovered row gets to whichever row's id matches | `table.modern`/`.tablewrap`/`.pagination`/`.emptystate` |
| `RowMenu` | `RowMenu.tsx` | closed/open, danger item + separator, full keyboard nav (Arrow/Home/End/Escape/Enter, outside-click close, item activation refocuses the trigger); each item optionally `disabled` (a native disabled button, e.g. Users' "Reset credential" when local sign-in is off workspace-wide) with its own `disabledReason` tooltip, or carrying its own `dataAgentId`, or `triggerId` (`rowMenuTriggerId(rowId)`, lets a page restore focus to "the row's kebab" after an inline surface it opened closes) | `.kebab`/`.kebabmenu` |
| `Pill` | `Pill.tsx` | success / error / warn / muted / accent-outline | `.pill.*` |
| `Btn` | `Btn.tsx` (extended) | primary / secondary / ghost / danger (`destructive` kept as a deprecated alias for `danger`) × md/sm × default/hover/disabled, optional leading icon, no `text-transform` | `.btn.*` |
| `Input` / `Select` / `Textarea` | `Input.tsx` / `Select.tsx` / `Textarea.tsx` | default / focus / error (`aria-invalid`/`aria-describedby` wired to the error line), optional helper text | `.field input`/`select`/`textarea` |
| `PasswordInput` | `PasswordInput.tsx` | masked / revealed, via an eye/eye-off toggle button inside the field (`aria-label` "Show password"/"Hide password", `aria-pressed`, `type="button"`); `label` optional — see the paragraph below | (built on `fieldControlStyle`, no design swatch of its own) |
| `Field` | `Field.tsx` | label + arbitrary children + optional helper/error line | `.field` |
| `Card` | `Card.tsx` | with/without header (title + action), hoverable | `.card`/`.chead` |
| `MetricCard` | `MetricCard.tsx` | with/without a good/bad trend delta | `.metric`/`.mval`/`.mlabel`/`.delta` |
| `StickySaveBar` | `StickySaveBar.tsx` | `mode="edit"` (default): dirty/clean (Save disabled until dirty; Cancel too, UNLESS `cancelAlwaysEnabled`), saving; `mode="create"`: always submittable — no dirty gate, validated on click inside the caller's own `onSave`, disabled only while `saving`, no default note (pass one explicitly); `cancelAlwaysEnabled` (additive) opts a NAVIGATE-AWAY Cancel (leaves the page — `BlockForm`, `LocalServerEditPageInner`) out of the dirty gate, since disabling it there leaves a control that looks broken on a page the admin opened and chose not to change; a REVERT-style Cancel (System/Models/Branding — discards the in-memory draft) keeps the dirty gate, since a clean page has nothing to revert; either mode can omit `onCancel`/`onSave` for a note-only bar with no buttons; a labelled `<section>` (implicit region landmark — no explicit `role` attribute), `aria-live="polite"` on the note, unconditionally mounted with only its text toggled | `.savebar` |
| `InlineEditorBand` | `InlineEditorBand.tsx` | Save disabled until changed, Escape cancels unless `dirty` (opt-in — see the Escape-policy note below), saving; a labelled `<section>`; focuses its first control on mount, traps Tab, via the shared `useInlineFocusTrap` hook below | `.editorband` |
| `InlineRevealBand` | `InlineRevealBand.tsx` | shown / copied (only once the clipboard write resolves) / "Select and copy" fallback (a real `readOnly`, select-on-focus `<input>`, `min-width: min(240px, 100%)`) / dismissed via Done only — Escape is deliberately a no-op here, unlike `InlineEditorBand`/`InlinePanel` (a one-time, non-regenerable secret); a labelled `<section>`; `useInlineFocusTrap` called with no `onEscape` at all | `.revealband` |
| `InlinePanel` | `InlinePanel.tsx` | open / closed via its own Close; a labelled `<section>`/`aria-labelledby` the visible title; focuses the CONTENT's first control, not the header's own Close button — unless `contentReady={false}` (an async panel whose content is a loading spinner at mount skips initial focus until real content exists); Escape cancels unless `dirty` (opt-in) | `.inlinepanel` |
| `OrderedListEditor` | `OrderedListEditor.tsx` | a controlled ordered list (`<ol>` with an `aria-label`, focusable but out of Tab order): each row = its 1-based position, a caller-supplied cell (`renderItem`), and three labelled square buttons — "Move <item> up" / "Move <item> down" / "Remove <item>" (`itemLabel`), Move up disabled on the first row, Move down on the last, Remove at `minItems`; optional "Add" (`createItem`, `addLabel`); `emptyMessage`; `disabled` locks every control. **Focus follows the item and never drops to `<body>`:** a move keeps focus on the moved item's button (its other move button at an edge); a remove focuses the next row's Remove (else the previous row's) — and when that Remove is disabled because the list just reached `minItems`, that row's first enabled button, then its own control, then Add, then the list; an add focuses the new row's first control as soon as it is rendered (at once when the cell is ready synchronously — the shared picker lists are, once loaded — else when it appears, unless focus has moved meanwhile). A polite live region announces "<item> moved to position 2 of 3" / "<item> removed". Keyboard-only by design — no drag. An optional `renderDetail` puts a note under a row, across the cell's width, so the row's buttons stay level with its control. Used by Providers → Chains' member list and `ModelListEditor` | (no design swatch — built from `.btn` / field tokens) |
| `PickerSelect` | `PickerSelect.tsx` | the shared shell of the reference pickers: a `Field` label, a "Loading …" spinner line while the list loads, then one sharp-cornered native `<select>` on the field tokens (`data-agent-id` = its `id`). `ModelSelect` and `ChainSelect` only supply the options | `.field select` |
| `ModelSelect` / `ChainSelect` | `ModelSelect.tsx` / `ChainSelect.tsx` | one model ("<provider> / <model>", "(disabled)" or "(provider disabled)", dimmed) / one named chain ("<name> (N models[, K skipped])" or "(empty)"; never auto-picks); the same props (`id`/`label`/`value`/`onChange`/`nullable`/`excludeIds` — the ids not offered; the current value always is). **One shared list per page:** every instance reads `useAllModels` / `useAllChains`, a module-level store (`lib/sharedResource.ts`) — one fetch however many pickers, a picker mounted after the load renders its options at once. **Stale-while-revalidate:** the list revalidates in the background whenever a picker mounts with none mounted before (so another tab's, another admin's or a Studio Assistant tool's change — the model write tools don't navigate — shows on the next open), plus on the explicit invalidations: every model/provider write on `/admin/providers` and `/admin/providers/new`, every chain write on the Chains tab, and a Studio Assistant navigation. Mounted pickers keep the old list on screen while it reloads; a failed load is retried on the next mount, never kept as the answer | `.field select` |
| `ModelSetting` | `ModelSetting.tsx` (one list) | **every model setting in the admin, one component** — a `<fieldset>` named "<label> setting" around one `ModelListEditor`, with an optional one-line description. Controlled on the list's entries (`value`/`onChange`); each page maps its own list field onto it (`models` on a persona and a skill, `<setting>_models` on the system config) and sends `completeEntries(value)`, the filled-in rows only. Under the setting, worded by the refusal's **code** (`lib/modelList.ts`'s `SETTING_RULE_TEXT`): the **server's refusal** on the last save (`role="alert"`, error colour), or before any save a **pre-save hint** for the first rule the value breaks (polite `role="status"`, warning colour) — "This setting needs at least one model." (a persona; also when its chains hold none), "A model may appear only once in a list.", "A chain may appear only once in a list.", and from the server only "A chosen model (chain) no longer exists — reload the page and pick again.". A page maps a 422 by its `code` and places it by its `setting`, never by its text. Used on Admin → Models (one per tab), the persona "Models" panel, persona-new ("Models") and the skill form's override ("Override Models") | `.field select` + `.btn` |
| `ModelListEditor` | `ModelListEditor.tsx` (replaced `BackupListEditor`) | a setting's ordered list on the shared `OrderedListEditor` (Add model or chain / Move up / Move down / Remove). **Row 1 is captioned "First choice", the rest "Then"** — tried in order when an earlier one fails. **Each row: a Model / Chain `SegmentedControl` ("Entry N kind"), then the shared `ModelSelect` ("Entry N model") or `ChainSelect` ("Entry N chain")**; switching the kind empties the row; a picker never offers what the list already holds; a new row starts blank and is never sent. **Flags under a row** (with a warning icon, its id in the row controls' `aria-describedby`): in the error colour, the server would refuse it — "Listed twice — keep it once."; in the warning colour, saved but skipped at runtime — "Model disabled — skipped at runtime.", "Provider disabled — skipped at runtime.", "K of N models in this chain skipped at runtime (disabled model or provider).", "Every model in this chain is disabled (or its provider is) — skipped at runtime.", "Empty chain — it adds no models."; or not saved: "Choose a model — an empty row is not saved.". The long-list hint (5 or more distinct models once expanded) stays. Reads the shared model and chain lists, one fetch each per page | `.field select`, `.segmented` |
| `TabStrip` | `TabStrip.tsx` | a WAI-ARIA tab list for views of ONE page (not `SectionTabs`, whose tabs are routes): `role="tablist"` over `role="tab"` buttons, roving `tabIndex`, Left/Right (wrapping), Home/End, selection follows focus; each tab names its panel in `aria-controls` (`<idPrefix>-panel-<key>`) and carries `data-agent-id="<idPrefix>-tab-<key>"`. The selected tab has gold text and a 2px gold underline, like the section strip | `.tabstrip` |
| `SectionTabs` | `SectionTabs.tsx` (extracted from the Automations shell) | a section's route-per-tab strip + the area under it: each tab a real `Link`, active = gold text + 2px gold underline + `aria-current="page"`, inactive `--color-text-secondary` + transparent underline; `data-agent-id="<agentIdPrefix>-<label>"`; `isActive` defaults to an exact pathname match. Used by Automations (Skills | Blocks | Automations) and Providers (Providers | Chains) | the original design's `.tabstrip` |
| `useInlineFocusTrap` | `useInlineFocusTrap.ts` | mount-time initial focus (optionally scoped to a content sub-ref, for `InlinePanel`'s header-vs-content ordering; skipped while `contentReady` is `false`), Tab/Shift+Tab wrap, Escape → the current `onEscape` (read via a ref, so a later render's fresh closure runs; passing `undefined` — e.g. a `dirty` caller — makes Escape a no-op) | Shared by the three inline surfaces above; mirrors `ConfirmModal`'s own focus-trap contract at inline-surface scale. Returning focus to whatever OPENED a surface is deliberately the caller's job, not this hook's — see `rowMenuTriggerId` above |

**`PasswordInput` — one per surface family, not one shared component.** The admin's
`apps/admin/app/admin/_components/PasswordInput.tsx` is built on `Input.tsx`'s own
`fieldControlStyle` (sharp corners, tokens only — same `lint:colors`/`lint:radius` gates apply)
but, unlike `Input`, does **not** require a visible `label`: its two real call sites — the setup
page (`apps/admin/app/admin/setup/[token]/SetupClient.tsx`) and the admin local-login form
(`apps/admin/app/admin/login/_components/LocalLoginForm.tsx`) — are placeholder-only forms whose
accessible name comes from `aria-label`, and giving the toggle a visible `Field` label above the
input would be a bigger design change than "add a toggle" asks for; pass `label` when one IS
wanted and it renders through `Field` exactly like `Input` does. `packages/chat-ui/src/components/
PasswordInput.tsx` is the sibling for the employee surfaces — the employee web app's own
`/setup/[token]` page and the chat-ui `LocalLoginForm.tsx` the Electron/web login screen shares —
matching that package's existing inline input style (rounded corners, `--color-text-muted`
border) rather than the admin's sharp-cornered primitive, since `packages/chat-ui` carries none of
`apps/admin`'s radius/colour lints. Both import the identical eye/eye-off glyph from one shared
module, `packages/chat-ui/src/components/eyeGlyph.tsx` (exported from `@collhive/chat-ui`, which
`apps/admin` already depends on for `ConfirmModal`/`LoginScreen` — the two
components had copy-pasted the glyph verbatim, `jscpd`'s largest clone in the pair, so it moved to
one home neither can drift from), in this app's own stroke-icon convention
(`stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"`), coloured
`--color-text-secondary` with a `--color-accent-text`/`--color-warm-authority` focus ring. **Neither
automated gate actually covers the icon's contrast** — `contrast.spec.ts` samples visible TEXT
nodes only, and `tokens.contrast.test.ts` gates token PAIRS, not this button's
`color-mix(...)`-composited background — so this is a measured-in-a-real-browser fact, not an
enforced one: ≈5.9:1 admin dark (≈7.1:1 over `--color-ink` directly), ≈7.5:1 admin
light, ≈8.1:1 on the employee web app's `--color-ink`, all comfortably clear of 4.5:1. The toggle
button is always `type="button"` — it flips only this component's own `type` between
`password`/`text` and never submits the surrounding form — is disabled whenever the field itself
is, defaults `spellCheck` to `false`, and never touches `autoComplete` or any other native input
prop, which pass straight through unmodified. In the admin component, the error state's border/
shadow always wins over a call site's own `style.border` — the merge re-asserts it last — so a
future call site can't silently lose the error outline by also setting its own border. **Never
applied to the admin's secret-editing fields** (API keys, OAuth/static client secrets in
`NativeEditPanel.tsx`, `AuthConfigSection.tsx`, and the providers page's "Change API key" panel) —
those hold a value the admin can't read back and already have their own masked-dots/Change reveal
pattern, a different problem than "let me see what I just typed."

A toggle's own accessible name is a substring of the field's (`"Show password"` contains
`"Password"`), so any pre-existing `page.getByLabel("Password")` e2e locator became ambiguous the
moment this shipped — Playwright's `getByLabel` substring-matches by default, and a strict-mode
violation is the result (5 call sites across
`apps/admin/e2e/local-accounts-bootstrap.spec.ts`,
`apps/admin/e2e/admin-users.spec.ts`, and `apps/web/e2e/local-accounts-bootstrap.spec.ts`
broke this way). The fix is always the locator, never the label — `"Show password"`/`"Hide
password"` are the right, conventional names — so `getByLabel("Password", { exact: true })` at
every such call site (this repo's own `password-reveal.spec.ts` pair uses `{ exact: true }` on
its own "New password"/"Confirm password" locators too, defensively, though nothing collides with
them today).

**Escape policy for a form-bearing inline surface.** `InlineEditorBand`/
`InlinePanel` close on Escape only while nothing typed is dirty; once
`dirty`, Escape is a no-op and Cancel/Close is the explicit way out — an
accidental Escape mid-edit must never silently discard what the admin
just typed (a freshly-typed secret behind a guarded "Change," an edited
description, a half-built list). `dirty` is opt-in at the call site
(default `false`): a caller computes it — either a direct comparison
against its initial values, or an `onChangeCapture` for many individual
fields — and passes it down; the band then passes `undefined` instead of
its real `onCancel` to `useInlineFocusTrap`, which already no-ops
Escape on `undefined`. The visible Close/Cancel button stays wired to
the real handler unconditionally, regardless of dirty state.
`InlineRevealBand` never wires Escape to anything at all, for its own
stronger reason (a one-time, non-regenerable secret). `BlockForm`
(a full route page, not an overlay `InlinePanel` replaces) implements
the identical policy directly on a `window` keydown listener rather than
`useInlineFocusTrap` — no Tab-wrap/steal-initial-focus behaviour belongs
on a whole page.

**`StickySaveBar`'s `aria-live` note is rendered unconditionally** —
mounting the `<span aria-live="polite">` only while `dirty` would mean
it doesn't exist in the DOM a moment before `dirty` first flips true,
and a screen reader has to already be watching a live region at the
moment its content changes to announce the change. The span always
renders; only its text toggles between `"Unsaved changes"` and empty.

**Pill/MetricCard/StatusBadge share the `--pill-wash-*` tokens**
(`globals.css`) and, for error/rbac_denied/failed text specifically,
`--color-error-on-elevated` rather than `--color-error` — see §Design
Tokens above for why (the same literal-text-on-a-wash-of-itself
contrast problem, one layer deeper once a card wraps the pill in its own
wash too).

**`ConfirmModal`** (`packages/chat-ui/src/components/ConfirmModal.tsx`)
is restyled to the design's dialog
— sharp corners, an outlined (not solid-fill) danger Confirm button —
gated so `apps/web`/`apps/desktop` (neither of which ever sets
`data-theme`) render every property except the panel background exactly
as before: each gated property is a CSS variable the component reads
with a fallback equal to its original literal (`--confirm-modal-radius`,
`-button-radius`, `-danger-bg`, `-danger-border`, `-danger-color`,
`-primary-color`, `-primary-border`), defined unconditionally only in
`apps/admin/app/globals.css`. The panel background is the one deliberate
exception — `var(--color-surface-elevated, var(--color-slate))` — a real
colour change for every consumer of the shared component, one step
lighter than before. Cancel-before-Confirm ordering and the danger/
primary variant selection are unchanged. The admin's own
`ConfirmPrompt.tsx` (the Studio Assistant's inline Approve/Decline
prompt) follows the same design by hand, sized to `.btn.sm` — Approve/
Decline is not a Cancel/Confirm pair `Btn.tsx` has a variant for.

**Enforced by `apps/admin/scripts/check-no-dialog-inputs.cjs`** (`npm run
lint:no-dialog-inputs`; wired into the root `lint:no-dialog-inputs`
script and `.pre-commit-config.yaml`) — the design's own no-modal decision
("yes/no confirmation modals stay; modals where information must be
typed go") as a static, allowlist-free AST check: any `role="dialog"`
subtree (any `ConfirmModal`, including one imported under a local
alias, or a literal `role="dialog"` element) must never contain a
typed-input descendant — an intrinsic `<input>`/`<select>`/`<textarea>`,
this app's own `Input`/`Select`/`Textarea`/`Field`/`Combobox`/
`ModelSelect` wrapper components, or one reached only via a
JSX-valued attribute (e.g. a hypothetical `description={<input/>}`).
Unlike `check-colors.cjs` there is no allowlist file — a real exception
doesn't exist today, and the decision is a flat rule, not a
per-file judgement call. `check-no-dialog-inputs.rules.test.ts` drives
the real detection function against synthetic fixtures for both true
positives (all three bypass shapes above, plus the original nesting/
`.map()` cases) and false-positive dodges (a plain yes/no
`ConfirmModal`, a wrapper used outside any dialog, an unrelated renamed
import).

**Gallery route**: `apps/admin/app/admin/gallery/page.tsx` is a plain
async Server Component — it reads `GET {BACKEND_URL}/api/tenant/config`
directly server-side and calls `next/navigation`'s `notFound()` before
any response is sent when `dev_auth_enabled` isn't `true`, so an
unmatched request gets a real 404 status, not a 404-looking page that
still returns 200. `GalleryClient.tsx` keeps an independent client-side
copy of the same gate as defense in depth. The route is deliberately
`admin/gallery/page.tsx`, not under a `_`-prefixed folder — Next's App
Router excludes any `_`-prefixed folder from routing entirely — with the
actual rendering logic living in a non-routed `_gallery/
PrimitivesGallery.tsx` helper, the same convention this app's
`_components`/`_lib` folders already use.

### Buttons

```
Primary Button
background: --color-warm-authority
color: --color-ink
font: --weight-semibold, --text-sm, --tracking-wide, uppercase
padding: 10px 20px
radius: --radius-md
hover: background --color-sand-accent
active: scale(0.98)
disabled: opacity 0.4, cursor not-allowed

Ghost Button
background: transparent
border: 1px solid --color-border-dark
color: --color-text-secondary
hover: border-color --color-border-accent, color white

Destructive Button
background: transparent
border: 1px solid color-mix(in srgb, var(--color-error) 40%, transparent)
color: --color-error
hover: background color-mix(in srgb, var(--color-error) 10%, transparent)
(React Native: withAlpha(colors.error, 0.4) / withAlpha(colors.error, 0.1))
```

### Form Inputs

```
Input Field
background: rgba(255,255,255,0.04)
border: 1px solid --color-border-dark
color: --color-text-primary
font: --text-sm
padding: 10px 14px
radius: --radius-md
placeholder: --color-text-muted

focus:
border-color: --color-warm-authority
box-shadow: 0 0 0 2px rgba(200,171,107,0.15)
outline: none

error:
border-color: --color-error
box-shadow: 0 0 0 2px color-mix(in srgb, var(--color-error) 15%, transparent)

Select, Textarea — same as Input
```

### Status Badges

```
success background rgba(76,175,125,0.15) color #4CAF7D dot •
error background color-mix(in srgb, var(--color-error) 15%, transparent) color --color-error dot •
warning background rgba(200,171,107,0.15) color #C8AB6B dot •
pending background rgba(255,255,255,0.06) color #A8A8A8 dot •

Structure: [dot] [label]
font: --text-xs, --weight-medium, --tracking-wide, uppercase
padding: 4px 10px, radius --radius-full
```

### Cards (Bento Grid)

```
Base Card
background: rgba(255,255,255,0.03)
border: 1px solid --color-border-dark
radius: --radius-xl
padding: --space-6

Hover
background: rgba(255,255,255,0.05)
border: 1px solid rgba(255,255,255,0.12)
transition: 150ms ease

Active / Selected
background: rgba(200,171,107,0.08)
border: 1px solid --color-border-accent
box-shadow: --shadow-accent
```

### Tables

```
Table
border-collapse: separate
border-spacing: 0

Header Row
background: rgba(255,255,255,0.04)
color: --color-text-secondary
font: --text-xs, --weight-semibold, --tracking-wide, uppercase
padding: 10px 16px
border-bottom: 1px solid --color-border-dark

Data Row
color: --color-text-primary
font: --text-sm
padding: 12px 16px
border-bottom: 1px solid --color-border-dark
hover: background rgba(255,255,255,0.03)

Monospace cells (IDs, timestamps, status codes)
font-family: --font-mono
font-size: --text-xs
```

**Narrow screens.** The page column is what is left between the two 48px rails, about 270–290px on a phone, and a page body always fits it: the document and the main column never scroll sideways, whatever the content.

- **Page header.** `PageHeader` is a wrapping row. The title block keeps a 16rem minimum (never more than the column); when the title block and the actions do not fit side by side, the actions drop to their own row below the title and description, left-aligned, and wrap among themselves. The test is the column's width, not the window's, so the Assistant panel opening or closing moves the break. On a wide column nothing changes.
- **Tables.** `DataTable` sits in a scroll frame (`overflow-x: auto`, the table's border on the frame). While the table is wider than its frame (tracked with a `ResizeObserver`) the frame is a focusable `role="region"` labelled with the table's own label, so a keyboard user can scroll it; while the table fits it adds no tab stop, so the tab order is unchanged. A table wider than the column scrolls inside that frame and never widens the page. The row menu (`RowMenu`) is portalled to `document.body` and placed `fixed` beside its kebab (right edges aligned, kept inside the window, flipped above near the bottom), so the frame cannot clip it. The kebab names it with `aria-controls`; Tab and Shift+Tab inside it close it and move focus to the next tabbable element after the kebab / the kebab itself (the menu is at the end of `body`, so the browser's own Tab would jump to the far end of the page); the menu follows its kebab while anything scrolls and closes only once the kebab has scrolled out of the visible area of the window or of a scrolling ancestor, so the browser scrolling a frame a few pixels to show a focused input, or a wheel nudge, does not close it; other popovers that live in a cell or under a row use fixed placement too (`useAnchorRect`): the `Combobox` list (it follows and closes the same way, and opens above the input when there is no room below) and the Users warning tooltip. Trade-off: inside the frame the sticky header row sticks to the frame, not to the page scroll.
- **Other widening parts.** Tab strips (`SectionTabs`, `TabStrip`) scroll sideways in their own strip, and the Audit and System segment tabs do on narrow screens only (from the `sm` breakpoint they wrap, as before); the automation composer's toolbar keeps its controls on the title's row at desktop widths (the back button, title and "Runs as" shrink and truncate first) and drops the whole control cluster to its own row only on a narrow screen, so Validate and Save stay reachable and its board and side panel stack; two-column page layouts use `repeat(auto-fit, minmax(min(20rem, 100%), 1fr))` and stack when the column is narrow; page panels use `p-4` below the `sm` breakpoint and `p-8` from it; a master-detail list panel is at most 60% of the width; the top bar's breadcrumb and the dev-bypass pill truncate (the pill keeps a 7rem minimum).
- **Checked by** `apps/admin/e2e/narrow-screen-pages.spec.ts`, which visits every Studio route that has a page file (the rest are named, with the reason, in the spec and compared with the files on disk) at 390×844 with both rails collapsed. It asserts that the document, the main column and every scroller fit, that no button, link or field is cut off by a clipping box, that the page header's actions do not cover its title, that a Services table scrolls in its frame with its row menu fully visible, that the Users personas search list stays open in an overflowing frame, and that the composer toolbar is one row at 1280 and 1440 with the Assistant open or collapsed (on the web chat too). The `p-4`/`p-8` padding is not asserted.

### Sidebar Navigation

```
Sidebar
width: 240px (expanded), 48px (collapsed)
background: --color-slate
border-right: 1px solid --color-border-dark
padding: --space-4

Nav Item
display: flex, align-items center, gap 10px
padding: 10px 12px
radius: --radius-md
color: --color-text-secondary
font: --text-sm, --weight-medium
icon: 20px, --color-text-secondary

hover:
background: rgba(255,255,255,0.05)
color: white

active:
background: rgba(200,171,107,0.10)
color: --color-warm-authority
icon-color: --color-warm-authority
border-left: 2px solid --color-warm-authority

Section Label
font: --text-xs, --weight-semibold, --tracking-wide, uppercase
color: --color-text-muted
padding: 16px 12px 8px
```

### Agent Panel (Persistent Right Rail)

The Studio Assistant panel — **Admin Portal only**, never on the Electron Chatbox. Drives the prefill / review / confirm flow defined in ARCHITECTURE.md §Review and Confirm Flow.

**Answers are Markdown.** The assistant's answer is drawn as formatted Markdown, the same as in the chat (see "Chat — formatted answers": headings, lists, tables, code with a Copy code button, links only for https/http/mailto with the host shown, no images, no raw HTML), with the chat's `.chat-md*` styles on brand tokens, so both themes follow. In the 320px panel a wide table or code block scrolls sideways inside its own box. The answer arrives whole, in one frame, and is formatted when it lands: the Assistant does not stream its answer, on purpose, because the server scrubs any secret value the admin typed from the final text before sending it. The panel loads only the Markdown rules (`chat-md.css`) and the bubble rules (`chat-bubbles.css`), both parts of the chat's styles, not the rest of `chat.css`, so nothing else in the admin portal changes. **Stays plain text:** the admin's own messages, the confirm cards (tool name and arguments), the tool and action chips, the file and download rows, the cut-off note and error text. The assistant is told to format with Markdown (its prompt ends with the shared formatting rule).

**Before the panel is ready.** The composer takes typing the moment the page loads, but a prompt is sent only once the panel is ready: its socket open and the saved conversation loaded (a failed load counts as loaded). Until then Send is disabled, Enter sends nothing and keeps the text, and the text is still there, unsent, when the panel becomes ready (a second Enter sends it). Once a prompt has been sent, a reload of the saved conversation (after a sign-in refresh) no longer replaces the turns on screen, until a Reset or a page reload: the answer is stored only after it is delivered, so a reload right after could replace a real answer with "No reply was stored"; before the first prompt the reload replaces the screen, and never shows a turn twice. A turn still waiting for its answer when the connection closes (or is torn down by a sign-in refresh) ends as an error, "Connection lost before the answer arrived. Reload the page to see what was saved.", its Approve/Decline card is removed (the server has cancelled the action), and the composer, Attach and Reset come back. Reset is disabled until the panel is ready. Attached files stay on the composer until a prompt is actually accepted. When the connection is lost for good (closed by the server, or the reconnects used up) the panel shows "Not connected. Reload the page." above the composer, in the error colour. The composer's textarea carries `data-ready="true|false"` for tests and tooling to wait on.

**Safety constraints baked into this UI:**
- The agent emits **navigation, prefill, highlight, and draft-card** AgentActions only — see "AgentAction Types" below for the full union. Save/delete/confirm types **do not exist** in the union.
- All write actions are triggered by existing form Save buttons in the Main Content Area, never by the panel. The panel can prefill a form; only the admin can submit it.

```
Panel
width: 320px (expanded), 48px (collapsed)
background: --color-slate
border-left: 1px solid --color-border-dark
position: fixed right 0, full height
z-index: 40

Header
padding: --space-4 --space-5
border-bottom: 1px solid --color-border-dark
display: flex, align-items center, gap --space-3

Logo mark: 20px icon — ux-assets/svg/mark-white.svg
Label: "Studio Assistant" --text-sm --weight-semibold white
Collapse button: right-aligned chevron icon

Chat Area
flex: 1, overflow-y auto
padding: --space-4
background: --color-ink (the chat thread's ground; the header, toolbar and
composer stay --color-chrome)

Messages
drawn by the chat's MessageBubble: the same square user and assistant bubbles
and tails as the employee chat (chat-ububble / chat-abubble, chat-bubbles.css)

AgentAction Indicator
background: rgba(200,171,107,0.06)
border: 1px solid --color-border-accent
color: --color-warm-authority
font: --text-xs, --font-mono
padding: 6px 10px
radius: --radius-sm
prefix icon: arrow or navigate symbol

Input Area
padding: --space-4
border-top: 1px solid --color-border-dark
Textarea and send button; Enter sends, Shift+Enter adds a new line. No hint
line under the composer.
```

### Agent Panel — files and the services tools (decisions 2026-11-03)

ARCHITECTURE §Studio Assistant, "UI parity for services and definitions, files and secret values".

- **Composer:** a paperclip button, "Attach files", opens the file picker. Each file becomes a chip with its name and size and an × to take it back; a chip shows "Uploading…" while it uploads, and an error in the chip if it fails ("The upload failed." or the server's refusal, e.g. a file over 16 MiB). Send waits until the uploads finish. An eleventh file is refused at once: "A message carries at most 10 files."
- **Messages:** the files a message carried show as chips above its bubble. Files a tool produced (an export, the files a Try it sent) show as download chips under the answer; clicking one saves it. If the turn failed, the files it produced show under the admin's message, live and after a reload. On reload the conversation is read in order: a message with no stored reply (a failed turn) shows the error "No reply was stored for this message.", and every later turn is kept. A chip whose bytes have expired (after 24 h) says "Expired" and does nothing. A failed download shows a red line above the composer.
- **Confirm cards** of the new tools:
  - a secret, a source token or the admin's own credential: "N characters (not shown)", then "This replaces the secret's current value." / "This is a new secret." (sources: "This replaces the stored token." / "No token is stored now."). The value never appears on the card or in the trace.
  - Try it on a tool not marked read-only: "This tool is not marked read-only: running it may change data in the system the service reaches…" (and the destructive variant).
  - an update from a definition: the code diff, and that it "Saves the new code and packages as a NEW UNPUBLISHED version".
- The Services page's Try it is unchanged; the Assistant offers the same, for any tool. It refuses before the card when the files attached exceed 16 MiB in total, or when the conversation already holds its 40 files (reset it, or wait for older ones to expire).

### AgentAction Types (Admin Portal)

Discriminated union emitted by the Studio Assistant. Defined in `packages/types/index.ts` as the hand-authored `AgentAction` union (Phase 4.2). The Pydantic-side definition is the enforcement surface — **save / delete / confirm types deliberately do not exist in the union** so the agent cannot trigger writes even if a future prompt asks it to.

| Action | Renderer behaviour |
|---|---|
| `navigate_to` | Push the named route |
| `focus_element` | Sets DOM focus on the named field — does not modify its value. Best-effort: see below. |

Element targeting is UUID-driven end to end, not a static id map: `focus_element` selectors are built server-side from the runtime entity's own UUID (`[data-agent-id="{uuid}"]`, `backend/admin_agent/tools/wrapper.py`). The backend deliberately stays convention-free here — it emits only the UUID it already has, never a frontend-specific element-id naming scheme (that coupling was chose not to rebuild it in the other direction).

**`focus_element` is best-effort, not guaranteed**. Two backend bugs and one frontend bug had to be fixed, and one class of failure is documented rather than fixed:

- **Emission (backend, `_resolve_ui_effect` in `wrapper.py`).** All six write tools' `on_success_ui` set BOTH `navigate` (a literal route) AND `focus=Ref("result.id")`. The earlier resolver checked `navigate` first and returned on that match, so `FocusElement` was **never emitted by any real tool** — the frontend selector fix alone (below) could not have worked, because nothing ever sent it a `focus_element` action to begin with. Fixed: `_resolve_ui_effect` now returns every action a `UiEffect` resolves to, `navigate` before `focus`.
- **Selector match (frontend, this section's original kept).** The primary row/card for every entity type the six write tools (`automation_blocks_write`, `rbac_write`, `llm_models_write`, `skills_write`, `mcp_servers_write`, `local_mcp_servers_write`) create carries a bare `data-agent-id={entity.id}` (`BlockRow`, the RBAC role row, `ModelRow`, the skill row in `SkillGroupSection`, and `McpServerKindSection` — the last covers both native and local MCP servers, since both render through the same row component). Where that row already carried a *prefixed* `data-agent-id` consumed by an existing test (`BlockRow`'s `block-row-{id}`, `McpServerKindSection`'s `btn-edit-server-{id}`), the prefixed form was left alone and the bare id was added to the row's wrapper element instead — one element, one `data-agent-id`. Each row also gained `tabIndex={-1}` so a non-interactive `<div>`/`<tr>` is programmatically focusable without joining Tab order.
- **Timing (frontend, `useAgentActions.ts`).** Each action executes the instant its WS frame arrives, with no signal that a preceding `navigate_to` finished mounting the destination page — and that page typically fetches its list in a `useEffect`, well after the `focus_element` frame for a just-created row arrives. `domFocus` now retries: it tries `document.querySelector` immediately, and on a miss watches `document.body` with a `MutationObserver` (`childList`, `subtree`) until the selector matches or `FOCUS_WATCH_TIMEOUT_MS` (~5000ms) elapses, at which point it gives up silently (debug-level console trace only). A new `navigate_to` or `focus_element` cancels any watcher still pending from a previous one. This covers async list loads generally, not just the one bug report — but it is still a best-effort wait, not a guarantee.
- **Unreachable targets (frontend page state — documented, not fixed).** Even with both bugs above fixed, the target row can be unmounted by state the `navigate_to` action never resets: `HideableListPanel`'s collapsed state (persisted to `localStorage`), `CollapsibleSection`'s collapsed state (persisted under the `collhive_mcp_server_sections` key), and a leftover filter string left in `SkillGroupSection`'s own search box can all hide the very row `focus_element` is trying to reach — the observer above waits for a selector match that will never come, and times out. Worse, `apps/admin/app/admin/providers/page.tsx` renders only the **first** provider's models, so `create_model`'s focus target is structurally unreachable for any provider that isn't first in the list — no amount of waiting fixes that. Two further **structural** cases, both: (a) `SkillsPageInner` initialises every skill group **collapsed** on each mount (state not persisted; `SkillGroupSection` conditionally renders rather than CSS-hides), so `create_skill`'s target is never in the DOM and its focus can never land — regardless of route, and deliberately left as-is (fixing the collapse-by-default behaviour was a separate decision, explicitly deferred); (b) *(fixed, below)* only the blocks page used to subscribe to `AGENT_NAVIGATE_EVENT`, so on the other four destinations a same-route `navigate_to` didn't refetch the list. Net: focus now lands by default on every assistant destination **except skills** (structurally unreachable regardless of route, per (a) above), and same-route navigation is no longer a precondition anywhere. None of this is addressed; it is called out here so it isn't mistaken for a rare flake.

**Same-route reload is now shared, not blocks-only.** The `AGENT_NAVIGATE_EVENT` listener described above was, at first, wired only into the blocks page (`AutomationsPageInner.tsx`) — the other five assistant-reachable destinations (`providers`, `mcp-servers`, `access`, `automations/skills`, `system`, `branding`) left a stale list or a stale form behind when the admin was already on the page the assistant navigated to. The listener was then extracted into a shared `apps/admin/hooks/useAgentNavigateReload.ts` (subscribes on mount, calls the caller's `reload`/`load` on a matching-route event, unsubscribes on unmount, always resolves the *latest* `reload` via a ref rather than resubscribing per render) and wired all seven assistant destinations to it (the blocks page was switched to the shared hook too, not left on its own copy). `system`/`branding` reload their config **draft** on the event (re-syncing the on-screen form to whatever the assistant just changed), not just a list — the same mechanism, applied to a singleton-config page instead of a list page. The event's shape (`{ route: string }`, filtered by each page's own `usePathname()`) is unchanged; the change only consolidated *who listens*. The skills-collapsed-by-default case in (a) above remains open and is unrelated to this fix — extending the event to carry the created entity's id so a page could auto-expand/select it was explicitly deferred.

The union has three members: `navigate_to`, `focus_element` and `prefill_api_operations` (the last is produced by `backend/services/api_wrappers.py`, outside `wrapper.py`). `highlight_element`, `open_drawer` and `prefill_field` were removed (decision 2026-12-24): no backend call site ever emitted them.

`focus_element` resolving to a real focused row now has e2e coverage (`apps/admin/e2e/focus-element.spec.ts`) — it injects the WS `action` frame directly (no LLM in the harness) and asserts `document.activeElement`, without which the two bugs above would have shipped invisibly the same way they did the first time.

### Specialist Persona Indicator (Electron Chatbox)

Shows the persona that answered the turn (the persona whose own run answered, whether picked by the Supervisor, the only one selected, or the one an invoked skill ran under). Sourced from the `routed` WS frame / persisted `group_routed` payload — `persona_name` and `persona_icon_url` (from the `personas` row) — no longer from the `skill_groups.persona_*` columns; there is no description tooltip any more (the payload carries none). Hidden only on a clarification (the Supervisor asked which persona; nothing ran) — there is no direct answer.

```
Persona Bar
background: rgba(200,171,107,0.08)
border: 1px solid --color-border-accent
border-radius: --radius-lg
padding: 8px 14px
display: flex, align-items center, gap --space-3
margin-bottom: --space-4

Avatar: 28px circle, background --color-slate, border 1px solid --color-border-accent
  Source: group_routed payload persona_icon_url
  Fallback: ux-assets/svg/mark-white.svg (the default CollHive mark) when icon_url is NULL
Name: --text-sm, --weight-semibold, --color-warm-authority
  Source: group_routed payload persona_name
Status: --text-xs, --color-text-secondary, "is active..."
Transition: fade in 200ms when the answering persona changes
```

### Agent Trace Panel (Detailed View)

Renders the live `audit_trace_events` stream for the current employee turn. The full canonical event enum is defined in ARCHITECTURE.md §audit_trace_events; the table below specifies which events the renderer surfaces and how. Whether the panel is shown at all is governed by `tenant_config.detailed_view_mode` — see "Detailed View Modes" below.

```
Trace Panel
background: rgba(255,255,255,0.02)
border: 1px solid --color-border-dark
radius: --radius-lg
padding: --space-4
margin-top: --space-4

Trace Event Row
display: flex, gap --space-3, align-items flex-start
padding: 6px 0
border-bottom: 1px solid rgba(255,255,255,0.04)

Sequence number: --text-xs, --font-mono, --color-text-muted, min-width 20px
Event type badge: see Status Badges above
Event text: --text-xs, --color-text-secondary
Timestamp: --text-xs, --font-mono, --color-text-muted, ml-auto

Rendered events and colors:
group_routed:             --color-warm-authority
skill_selected:           --color-warm-authority
tool_selected:            --color-warm-authority, (a persona's own tool)
rbac_check:               --color-success, (granted: folded into its call row as a --color-success ✓, denied: own row)
rbac_denied:              --color-error  (special render — see "Skill-name Redaction" below)
tool_called:              --color-text-secondary
tool_result:              --color-success
tool_call_deduplicated:   --color-attention, (a repeated call caught, nothing dispatched)
clarification_requested:  --color-warning
error:                    --color-error
llm_step_models:          --color-text-muted, (◎, the model(s) a step ran on)
llm_retrying:             --color-warm-authority  (↻)
llm_fallback:             --color-attention  (⇄)
llm_fallback_skipped:     --color-text-muted  (↷)
llm_refused:              --color-error, (✗)   — "<model> refused: billing or credits problem (402 RESOURCE_EXHAUSTED) — <provider text, links as [link]>"
llm_stream_regenerated:   --color-attention, (↻, labelled)

Received but NOT rendered as separate rows:
identity_proxied:         implicit once skill_selected appears — folding it in would add noise
response_synthesized:     this event IS the final answer rendered above the trace panel
```

**Persona-bearing labels (the payloads name the persona, never a group).** Web/desktop (`packages/chat-ui`'s `TracePanel.tsx`) and mobile (`apps/mobile/src/traceLabels.ts`) render the same text: `group_routed` → by its `reason` *"Answering as `{persona_name}`"* (`single_persona`), *"Routed to `{persona_name}`"* (`routed`, and an earlier row with no reason), *"Skill invoked — answering as `{persona_name}`"* (`skill_invoked`); `tool_selected` → *"Using tool: `{mcp_tool}` (`{mcp_server}`)"* (◇, emitted only after the access check — a persona's attached tool, no skill involved); a granted `rbac_check` is **folded into the row it authorises** (decision 2026-10-26): that row keeps its icon and gains a green ✓ (`--color-success`; accessible name "Access granted" — visually-hidden text on web, `accessibilityLabel` on mobile), paired by identity (`@collhive/chat-core`'s `mergeGrantedChecks`: a tool grant to the nearest earlier `tool_selected` with the same tool and persona, a skill grant to the nearest earlier `skill_selected` with the same skill, a persona grant to the nearest later `group_routed` with the same persona); a grant with no partner keeps its own row, *"Access granted: `{skill_name ?? mcp_tool ?? persona_name ?? "unknown"}`"*. The header's event count counts the rendered rows; **Copy full trace** still copies every event, granted checks included. A denied one → *"Access denied: `{persona_name ?? "unknown persona"}`"*; `rbac_denied` → *"Not authorised to use `{persona_name ?? "this persona"}` for this action"*. `tool_call_deduplicated` (⟲) → by its `action`: *"Repeated call — reused the earlier result: `{mcp_tool}`"* (`replayed`), *"Repeated write not run again: `{mcp_tool}`"* (`refused`), *"Repeated call — answering from the results so far: `{mcp_tool}`"* (`ended_loop`). `persona_consulted`'s line is in "Chat — Handoff".

**History sent to the model.** Each model attempt that sends history adds a `history_fit` row, for example *"History: 38 of 120 messages (≈14k tokens) · Claude Sonnet · room 180k"*.
- *"trimmed to fit"* is added when older messages were left out of that call.
- *"no window recorded, cap only"* is added when the model has no context window set.
- *"no room left"* is added when the call's fixed part already fills the window.
- A call other than the persona's own run is named, e.g. *"History (routing): …"*, so several rows in one turn can be told apart.

It is Detailed view and DEBUG only, like every trace row; the standard view shows nothing. The wording is chat-core's `describeHistoryFit` (web, desktop and mobile).

**A tool result cut before the model saw it.** The `tool_result` row reads *"Tool result received — sent to the model cut to 16.0 KB of 1032.0 KB"* (one decimal, 1 KB = 1024 characters) when the result sent to the model was longer than its limit and was cut; a result sent whole keeps *"Tool result received"*. A consulted persona's answer that was cut says so on its `persona_consulted` line: *"… · your grants apply · answer sent to the model cut to 4.0 KB of 76.2 KB"*. The wording is chat-core's `describeToolResult` / `describeModelCut` (web, desktop and mobile alike); the row's copied JSON still holds the full result, and the marker carries sizes and an id only, never text. When the model then reads the rest, each `read_more` call shows as an ordinary tool call (`tool_called: read_more`, `tool_result`).

**A row's own date and time.** Each row's icon carries the event's own instant, `12 Nov 2026, 14:07:32` (day, month abbreviation, year, 24-hour time with seconds, the viewer's local time, hand-built — chat-core's `formatTraceTimestamp`; no `toLocale*String`). Web and desktop: a native `title` on the icon only (not on the row, which has its own titled buttons), plus the same text visually hidden beside the icon so keyboard and screen-reader users get it. Mobile: the time is in the row's accessibility label and shows as a small muted line under the row when it is tapped open; a row without arguments is tappable too and opens to just the time. A row with no `ts` (an older server, the Studio Assistant) draws and behaves as before: no title, no hidden text, no placeholder. The panel's order is the arrival order and is never sorted by time. Copy event and Copy full trace include the `ts`.

**A tool call's arguments.** The `tool_called` row reads *"Called: fetch_page · url=https://rdap.org/domain/example.com max_chars=2000 · write · no card (workspace)"*: the tool, then the arguments the call was made with as `key=value` pairs in payload order, then `· write` when the call writes and `· no card (your grant)`, `(tool setting)` or `(workspace)` when the ask-before-running card was skipped (the suffix is never cut). A string is drawn bare unless it is empty or holds whitespace, `=`, a quote or a control character, when it is JSON-quoted; numbers, booleans and `null` are bare, nested values compact JSON. Each value is cut at 60 characters and the line at 120, with `…`; keys left out read *"2 more arguments not shown"*. A value whose key looks like a secret (`password`, `secret`, `token`, `api key`, `authorization`, `credential(s)`, `private key`, `cookie`, so `access_token` but not `max_tokens`) draws as `••••`, at any depth. A call with no arguments reads *"Called: fetch_page"* as before. A row with arguments has a chevron button (web, `aria-expanded`, keyboard reachable) or is tappable (mobile, `accessibilityState.expanded`) that opens the full arguments as pretty JSON in a bordered block under the row, drawn like the service log block and capped at 20,000 characters. A `tool_confirm` row draws its redacted arguments the same way. Copy event and Copy full trace are unchanged and still copy the payload as recorded. The wording is chat-core's `describeToolCalled` / `describeToolConfirm`.

**A service call.** The `service_call` row reads *"Service call: search on Files — completed"*: the tool, the service's display name, and the outcome. It uses the `tool_called` row's icon (Cog on web and desktop, ⚙ on mobile) and colour (`--color-text-secondary` / `colors.traceTool`). Without a service name it reads *"Service call: search — completed"*. The outcome words:

| Outcome | Words |
|---|---|
| `ok` | completed |
| `tool_error` | the service reported an error |
| `credential_rejected` | your credential was refused |
| `crash` | failed with an internal error |
| `result_too_large` | result too large |
| `timeout` | timed out |
| `output_limit` | wrote too much output |
| `sandbox_destroyed` | its sandbox was lost |
| `start_failed` | could not start |
| `busy` | service busy |
| `refused` | no capacity to start |
| `failed` | failed |
| `cancelled` | stopped |
| anything else | finished |

The row doesn't display the duration, call id, revision or source hash, though they are in the row's payload (and in "Copy full trace"). The call's log lines and crash details are admin-only and never reach the client at all. The wording is chat-core's `describeServiceCall` (web, desktop and mobile).

**Which model answered.** Each agent step names the model(s) it ran on, one line per step and purpose (`llm_step_models`), by the model's display name (else its identifier) — on web, desktop and the Studio Assistant (`packages/chat-ui`'s `TracePanel`) and mobile alike, the wording shared in `@collhive/chat-core`'s `modelLabels`:

| Purpose | Line |
|---|---|
| a persona's run / the Studio Assistant | *"Answered by **Claude Opus 4.7**"* |
| routing (two or more personas) | *"Routed by …"* |
| the chat-policy guard | *"Screened by … (guard)"* |
| a consulted persona's run | *"Consult answered by …"* |
| a step-limit summary | *"Summarised by …"* |
| the conversation title | *"Title by …"* (on the first turn, arriving after the answer) |
| a skill description / wrapper discovery / an operation draft (admin) | *"Skill description by …"* / *"Operations discovered by …"* / *"Operation drafted by …"* |

A step that ran on more than one model names **every** model it called, in order, with its role: *"Answered by Claude Opus 4.7 (failed) → Mistral Large (backup 1, via chain EU only)"* — a primary is not annotated; a backup carries its position in the setting's list and the chain it came from; a model none of whose calls answered is marked *(failed)*. A step on which no model answered reads *"No answer from …"* (*"Routing failed on …"*, …). The failure lines stay their own rows, now by display name: *"Retrying Claude Opus 4.7 (503)"* / *"(network error)"* — or, for a provider error reported inside the stream, its kind: *"Retrying Nemotron Ultra (overloaded)"* / *"(rate limited)"* / *"(provider error)"*, *"Switched from Claude Opus 4.7 to Mistral Large (backup 1)"*, *"Skipped GPT-5 (backup 2, can't read the attachments)"*, *"Regenerated on Mistral Large after a dropped connection"* / *"… after a model error"*. **Token counts** are appended per model — *"Claude Opus 4.7 (1,234 in / 56 out tokens)"* — only on a DEBUG turn (the grant and the DEBUG switch); Detailed view alone shows names only, and a reloaded conversation never shows them. With Detailed view off (and no DEBUG) none of this appears: the default view is unchanged.

#### Skill-name Redaction on `rbac_denied`

When an `rbac_denied` event arrives in the Electron renderer, the trace row and any inline error state must show **persona context only** (group context), never the skill name. The payload no longer carries it — the redaction is enforced at the emission site, and the renderer's `persona_name ?? "this persona"` is defence in depth, not the guard. For admins, the attempted skill is recorded in `audit_tool_call_steps.skill_name` (written inside the chokepoint; **DB-only today — no admin API or UI reads that table**, and `audit_tool_calls.skill_name` is NULL on this path). The purpose is unchanged: employees must not be able to enumerate skills they cannot access.

```
Rendered:    "Not authorised to use Acme Finance Specialist for this action."
NOT rendered: "Not authorised to use Acme Finance Specialist > process-refund."
```

**Enforced by ordering at the emission site, not by the renderer.** No rendered-DOM test asserts that the redacted skill-name string never appears. The gap is real: `TracePanel.tsx`'s redaction branch on `rbac_denied` had **no test at all** (`TracePanel.test.tsx` covers other event types; no `rbac_denied` case exists), and nothing checked the row *above* it — `backend/agents/groups/base.py` used to emit `skill_selected` (payload `{"skill_name": …}`) unconditionally, *before* `check_skill_access` ran, so a denied caller still received the name one trace row earlier, rendered verbatim by `TracePanel.tsx`'s `skill_selected` case. `_check_dispatch_guards` (`backend/agents/groups/base.py`) ran `check_skill_access` — today the per-call `check_access` — *before* emitting `skill_selected`, and still does — on a denial, the only trace event written for that call is `rbac_denied`, which carries no skill name in its payload at all (not just a renderer-side redaction of a name that's still on the wire). `rbac_denied`'s payload also gained the then `group_name` at the same site, so the redacted row read "Not authorised to use \<group\> for this action" instead of falling back to "this group" (it carries `persona_name` instead). Tested by `backend/tests/integration/test_agent_coordination.py::test_skill_level_rbac_denial_never_leaks_skill_name_in_trace_stream` — drove the then `GroupSubagent.run` (today `PersonaSubagent.run`) directly with a real `FunctionModel` and asserts the skill's name appears in *no* payload of *any* trace event written for the denied turn (not just that the `rbac_denied` case redacts it), verified by mutation (reverting the emission order turns it red). A same-file companion test (`test_skill_level_rbac_grant_still_emits_skill_selected_with_name`) pins that a granted call still gets exactly one `skill_selected` with the name, so the fix doesn't silently drop the event for legitimate turns. **The remaining leaks are closed:** the required-args validator (`_build_required_args_validator`, `backend/agents/groups/base.py`) runs *before* the RBAC check by design — its `ModelRetry` text still names the composed tool (the model needs that name to self-correct; the retry text itself is untouched) — but if the turn later completes via a granted skill, `_emit_output_validation_retries` (`backend/agents/llm.py`) no longer persists that call. **Two fields on the `output_validation_retry` event carried the name independently, and both are redacted:** `feedback` (the `ModelRetry` text) is replaced with a fixed marker (`REDACTED_TOOL_LOOP_FEEDBACK`, `backend/constants.py`); `rejected` (`prev_tool_call.args` — the model's own verbatim, possibly-freeform arguments to the rejected call, which can echo the skill name or its parameter shape even when `feedback` is clean) is replaced with `{}`. Both replacements happen whenever `agent_purpose == TOOL_LOOP_AGENT_PURPOSE`, before `write_trace_event` is ever called. **The redaction applies to the persisted event for everyone, not just the live employee stream** — `backend/services/audit.py`'s `list_trace_events` returns the same row verbatim to the admin trace-payload API, so an admin reading the payload sees the marker too; only the server log (admin-only, not reachable via any API) carries the full, untruncated text of both fields. Every other `agent_purpose` is left untouched: only `route`'s retry text names skills, and only the conversation's own offers (the selected, live personas' enabled skills — the caller's reachable choice set, which this rule permits showing); the rest name no skill (re-checked per purpose — see `_emit_output_validation_retries`'s docstring). Tested by `backend/tests/integration/test_multi_step_subagent.py::test_ungranted_skill_name_never_leaks_via_output_validation_retry` — originally drove the then `GroupSubagent.run` with a granted skill and an ungranted, required-arg skill in the same skill group (a run registers one skill, so it now drives `PersonaSubagent.run` and revokes the user's persona connection mid-turn instead; the rejected call carries a non-empty, freeform argument naming the ungranted skill, reproducing the `rejected` leak specifically), captures every trace event written for the turn via the real `write_trace_event` seam, and asserts the ungranted skill's name appears in *no* event's JSON-serialised payload — neither `feedback` nor `rejected` — while confirming the event itself is still emitted (with both markers) and the unredacted text still reaches the server log. Verified red against pre-fix code before each redaction branch was added. Beyond that, the gap is coverage: this is a backend trace-event test, not an end-to-end DOM assertion — a local Playwright harness now exists but doesn't cover this specific redaction assertion yet; its four tests are the seam bugs noted elsewhere in this file.

**The tool loop's own final answer — no longer an RBAC residual.** When no tool call succeeds, the tool-loop model's own text is still returned verbatim as `direct_answer`, outside any trace payload this redaction governs, so it can restate anything the model was shown. No tool it is shown was out of the caller's reach when the turn started (re-verified against `backend/agents/groups/base.py`; access can still lapse mid-turn, as with the `feedback` redaction above): the Agent is built with the answering persona's attached tools (`persona_servers`, named by the sanitized MCP tool name) plus, on a turn that invokes a skill, that skill's own declared tools (named by the skill's name or `{skill}__{tool}`), less any tool the user's security profile denies (`ProfileRules.denies_tool`: server deny, tool deny, strict allow lists), any missing from the user's own view of a per-user server, and any on a disabled or missing server (those are dropped before `Agent(...)` is built, not refused per call); plus `consult_persona`, whose targets are the conversation's other live-selected personas. An automation's pinned-skill run registers the skill's declared tools only. When no tool is left, the tool-less prompt's `_TOOLS_UNAVAILABLE_RULE` names no tool. Beyond those names the model also reads text written by an admin, a skill's author or an MCP server, none of it derived from RBAC: the persona's `prompt`, the skill's `instructions`, each offered tool's description (an invoked skill's `description` or the manifest's) and manifest `input_schema`, and each consult target persona's `description`; plus the tool results and the conversation's message history. Any of those can mention anything its writer chose. The earlier wording ("the model is *shown* ungranted-skill tool definitions by design") described the earlier tool loop, which tracked it, is closed on that basis.

#### Detailed View Modes

`tenant_config.detailed_view_mode` controls whether the trace panel is visible to employees:

| Value | Toggle visible? | Default state |
|---|---|---|
| `locked_on` | no | always on |
| `default_on` | yes | on |
| `default_off` | yes | off |
| `locked_off` | no | always off |

The trace events are *always produced* by the backend; this flag controls only client-side rendering.

### Code / JSON Display

```
Code Block
background: rgba(255,255,255,0.04)
border: 1px solid --color-border-dark
radius: --radius-md
padding: --space-4
font: --font-mono, --text-xs
color: --color-text-secondary
overflow-x: auto
line-height: 1.7

Inline Code
background: rgba(255,255,255,0.08)
color: --color-warm-authority
font: --font-mono, 0.9em
padding: 2px 6px
radius: --radius-sm
```

-----

## Page Layouts

### Admin Portal — Root Layout

Per the original design (`.sidebar`/`.topbar`/`.assist`
rules):

```
┌───────────────────────────────────────────────────────────────────┐
│ Sidebar (220px) │ Top bar (56px): breadcrumb ⋯ env pill ⋯ assistant │
│                 ├─────────────────────────────────────────────────┤
│ [Logo]          │ Main Content Area           │ Agent Panel       │
│                 │                              │ (320px)          │
│ Nav Items       │ [Page Header]                │ [Admin MCP       │
│ - Overview      │ [Bento Grid / Page Content]  │  Assistant]      │
│ WORKFORCE       │                              │ [Chat History]   │
│  - Personas     │                              │ [Input]          │
│  - Automations  │                              │                  │
│ ACCESS          │                              │                  │
│  - Tools        │                              │                  │
│  - Users        │                              │                  │
│  - Security prof│                              │                  │
│ INTELLIGENCE    │                              │                  │
│  - Providers    │                              │                  │
│  - Models       │                              │                  │
│ GOVERNANCE      │                              │                  │
│  - Audit Logs   │                              │                  │
│ SETTINGS        │                              │                  │
│  - Branding     │                              │                  │
│  - System       │                              │                  │
├─────────────────┴──────────────────────────────┴──────────────────┤
│ Account block (pinned bottom of sidebar): avatar · name · role     │
│ pill · Theme switch (System/Dark/Light) · Sign out                 │
└───────────────────────────────────────────────────────────────────┘
```

**The frame never scrolls.** The shell's outer frame (`AdminShell.tsx`, `.admin-frame` in
`globals.css`) is exactly the viewport tall (`100dvh`, falling back to `100vh`), clipped (`overflow: clip`) and
`position: relative`, which makes it the containing block for any absolutely positioned descendant (e.g. a `sr-only` live
region), so none can extend the document. The
sidebar nav and each page's content panel scroll internally. On the unguarded `/admin/login` and `/admin/setup`
routes, the main column itself scrolls, so their card stays reachable on a short viewport.
Those two routes show **only the sign-in card** on the app background, like the employee chat's login page: no sidebar, no top bar and no Studio Assistant (its panel is not mounted, so it opens no `/ws/admin/agent` socket), and `main` has no right margin. The chrome is left out of the tree rather than hidden, with `children` kept in the same `<main>` and position, so signing in brings it back with no reload and no remount of the page. `/auth/callback` has no frame and
scrolls normally.

Group headings (`WORKFORCE`/`ACCESS`/`INTELLIGENCE`/`GOVERNANCE`/`SETTINGS`
above) are non-interactive labels — no link, no collapse/expand affordance.
`Overview` stays ungrouped, at the top. The `ACCESS` group holds MCP
Servers, Users, Groups and Security profiles; its former `Access` page (roles,
grants and a duplicate workspace chat-policy tab) was removed with roles
in `/admin/access` is a 404. `Personas` is the Workforce
group's first item — see "Admin Portal — Personas" below.

**Top bar (56px).** Breadcrumb on the left — the active top-level nav
item's own label (`AdminShell.tsx`'s `activeBreadcrumbMatch`, derived
from the same `activePrefix` match the sidebar's active-highlight uses).
On the right: the environment pill, then the assistant-toggle icon
button (mirrors, and controls the same state as, the assistant panel's
own internal expand/collapse chevron — both exist as entry points).
**Deliberately absent, despite appearing on the original design**: the `⌘K` search
shortcut and the notifications bell — neither is backed by anything in
this app (no search index, no notification source), and a decorative
control that does nothing is worse than no control at all. Revisit
either once a real feature exists behind it.

**Two-level breadcrumb for a nested route.** The original design draws a second
segment on a nested page — e.g. "Users / New user." Mechanically (`apps/admin/app/admin/_components/
pageTitleContext.ts` + `PageHeader.tsx` + `AdminShell.tsx`): `PageHeader`
publishes `{path, title}` to a small context on every render, where
`path` is the current pathname (handed down by `AdminShell`'s own
Provider — `PageHeader` itself never calls `usePathname()`, so every
test that renders `PageHeader` in isolation needs no `next/navigation`
mock). `AdminShell` shows the second level only when both: (1) the
current route isn't the matched top-level nav item's own `href` (so
`/admin/users` itself never shows "Users / Users" even though that
page's own title is also "Users" — only a route strictly below the nav
item's own page counts as nested), and (2) the published entry's own
`path` equals the current pathname — the staleness guard: a route with
no `PageHeader` publishes nothing, and a route just navigated away from
one leaves a stale entry the comparison correctly treats as absent. The
bar's left segment renders the top nav item plain, `/`, then the page's
own title bold. A page whose title isn't a plain string (JSX instead)
publishes nothing and falls back to one level, same as a page with no
`PageHeader`.

Level 1 is always the active NAV ITEM, never its sidebar GROUP, even
though the original design's own breadcrumbs are dominantly two segments at the
top level too (e.g. "Workforce / Personas") — the group heading is
decorative/non-interactive by design, carrying no `href` for a
breadcrumb segment to link to, and folding it in would be a second,
unrelated breadcrumb feature (which sidebar group a top-level page
belongs to), not an extension of the nested-route mechanism above (which
page a route sits under).

**Environment pill.** `DEV AUTH BYPASS — not connected to a real
identity provider` renders in the top bar's environment-pill slot,
under the sole condition `token === "dev"`. No other environment states
exist yet (staging/prod aren't distinguished in this app), so the pill
only ever renders for dev bypass today.

**Account block (pinned to the sidebar's bottom).** Avatar (initials) +
a short identity line + a role pill, then the theme switch (System/Dark/
Light) and Sign out. The identity shown is the signed-in admin's real
profile — `GET /api/me` (`backend/api/me.py`), read via `apps/admin/
lib/useCurrentAdmin.ts` and `client.getMe()` (`packages/api-client`;
`MeResponse.display_name` + `.role.name`). `/api/me` answers for every
session shape, including the dev-bypass sentinel token: it authenticates
as a real, DB-backed "Dev Admin" user (`backend/auth/dev.py`'s
`get_or_create_dev_admin`), not a synthetic one. Before the profile has
loaded (or if the read fails), the block shows an honest "Signed in"
placeholder with no role pill at all — never a fabricated identity.

**Sharp corners.** Every shell element (sidebar, top bar, account block,
nav items, the docked assistant panel and its own controls), and every
page-level primitive (inputs, buttons, cards, tables, panels), render at
`rounded-none`/radius 0, per the original design's own corner spec (`0`) — the design draws `border-radius:0`
on essentially everything, including `.avatar` and `.dot`.

Enforced across the portal (the design's acceptance check for sharp
corners was not met before this): the primitives
themselves were always correct, but 139 `rounded-{sm,md,lg,xl,2xl,3xl}`
occurrences across 54 page-level files (hand-rolled tab strips, selects,
textareas, buttons reaching for a Tailwind rounding utility instead of
the shared primitive — System's tab strip, `IdentitySsoTab`'s hand-rolled
fields, Personas' select, the Blocks editor's webhook/parameter-schema
fields, Skills' buttons, the Audit tabs, and `AuthConfigSection.tsx`
under `apps/admin/components/`, outside the `app/` tree check-colors.cjs
had to widen to reach for the same reason) and most of 33 `rounded-full`
occurrences (mostly badges/pills that should be square, same as `.pill`)
had survived the design's own "every page migrated" claim. All 139 + most
of the 33 converted to `rounded-none`; `apps/admin/scripts/
check-radius.cjs` (`npm run lint:radius`) — `check-colors.cjs`'s exact
shape (line-scan + file-scoped `check-radius.allowlist.json`, comments
stripped first) — was added to guard against it coming back. The
allowlist's genuine exceptions, none of which the shared design draws at
all: a toggle-switch track/knob (the round sliding-pill shape is the
metaphor that reads as a toggle rather than a checkbox — `Toggle.tsx`
and its hand-rolled duplicates in `BlockForm`/`LocalServerForm`/
`LocalServerEditPageInner`/`PersonaAccessRow`/`providers/page.tsx`), a
radio-button's circular indicator (`WrapperCreateView.tsx`'s
OpenAPI-vs-manual picker), a small colour-coded status dot
(`StatusBadge`'s own inner dot, `OperationEditor`'s test-result dot,
the skill list row's dot), and a round persona/user identicon avatar
(`UserAvatar.tsx`/`PersonaAvatar.tsx` — a different element from
the shared `.avatar` sidebar identity chip,
which is already `rounded-none` in `AdminShell.tsx`).

**Second pass:** the first pass and its lint only
matched `rounded-{sm,md,lg,xl,2xl,3xl}` and `rounded-full` — the
SUFFIX-LESS `rounded` utility (Tailwind's own 4px default) and an
inline `style={{ borderRadius: ... }}` (`Combobox.tsx`'s dropdown panel
set `0.5rem` this way) both bypassed every rule, class-string and lint
alike. 57 bare-`rounded` occurrences across 27 files, plus the one
inline style, had survived. `check-radius.cjs`'s first rule widened to
`\brounded(-(sm|md|lg|xl|2xl|3xl))?\b(?!-)` (still excludes
`rounded-none`/`rounded-full`, both unchanged, via the trailing
negative lookahead), and a new value-blind `borderRadius\s*:` rule was
added (scanning widened to `.ts` too, so it reaches shared style-object
modules like `fieldControlStyle.ts`, not just JSX-bearing `.tsx`) — an
already-correct `borderRadius: 0` site needs an allowlist entry rather
than the regex trying to special-case the literal value `0` against
every OTHER possible value. All 57 converted to `rounded-none`;
Combobox.tsx's panel to a literal `0`.

**Skills folded into an Automations tab.** A standalone
`Skills` nav entry was placed in Workforce, immediately before Automations, explicitly
as a placeholder anticipating this move. It is removed
outright: `/admin/skills` redirects to its new home at
`/admin/automations/skills`, one of three tabs — **Skills | Blocks |
Automations** — under the single `Automations` nav item, per the
original design's tab strip (which
itself shows no standalone Skills nav entry, only one `Automations` item).
See "Admin Portal — Automations section shell" below for the tab
shell, including the redirect and the route-naming decisions.

**Group heading style:** one uniform `pt-4 pb-2` padding above every
heading (the original design's own spacing is inconsistent between the first
heading and the rest — read as imprecision, not a deliberate rhythm);
`text-[10px] font-semibold uppercase`; tracking an explicit
`letterSpacing: "0.08em"` in the style object, not the `tracking-wider`
Tailwind utility class (this app's `@theme inline` maps no `--tracking-*`
var, so that utility silently renders at Tailwind v4's own built-in
default of 0.05em — half the original design's actual value — anywhere a real
tracking value matters; a literal is used instead). Collapsed sidebar
(icon-only, ≤48px): group headings are omitted entirely, since they
carry no information once every item is icon-only anyway. Active/hover
colours on grouped items are the same flat-nav treatment as every other
item (gold text + 10%-gold background + 2px gold left border on active);
the inter-item 2px gap lives on each group wrapper (`flex flex-col
gap-0.5`) rather than on `<nav>` itself, so it still lands between every
link, including across a heading, the way the original design's own flat
`gap:2px` nav draws it.

**Not-found boundary (`apps/admin/app/admin/not-found.tsx` +
`apps/admin/app/admin/[...catchAll]/page.tsx`).** `apps/admin` had
no `not-found.tsx` at any level, so a 404 under `/admin` — a
stale link, a bookmark to a removed route — rendered completely outside
this root layout: no sidebar, no way back except the browser's back
button. **Both files are load-bearing, not just the one that renders:** a
segment-level `not-found.tsx` only renders when `notFound()` is thrown
from *within* that segment's own tree — an unmatched URL that matches no
page anywhere never enters the `/admin` tree at all, so it falls straight
through to Next's built-in root 404 (this repo has no root
`app/not-found.tsx`), same broken outcome as before. `[...catchAll]`
closes that gap: it's a real, if maximally generic, match for every
otherwise-unmatched `/admin/*` URL, and its entire body is
`notFound()` — which is what routes the request into the `/admin` tree
and hands it to `app/admin/not-found.tsx`. (Checked against a built app, not just
reasoned: without the catch-all, curling an unmatched `/admin/*` URL against a built
app returned Next's generic "404: This page could not be found." with no
admin-layout markers in the SSR HTML; post-fix, it returns the same SSR
shape as any real `/admin/*` page.) Next always prefers a literal segment
over a catch-all, and `next.config.ts`'s redirects run before filesystem
route matching, so neither existing pages nor the `/admin/rbac`,
`/admin/skills`, `/admin/automations` redirects are shadowed — confirmed
by curling all of them post-fix. `app/admin/not-found.tsx`'s content is a
small centered card (icon + "Page not found" + one sentence) and a single
primary action, "Back to Overview," styled like `Btn`'s primary variant
and linking to `/admin`. No admin page should ever again strand a user
with a dead end; if you add a link, this pair is the safety net when it
goes stale, not a substitute for pointing it at a real route in the first
place.

Both the in-shell rendering and the "Back to Overview" link now have e2e coverage (`apps/admin/e2e/not-found-inside-shell.spec.ts`, `not-found-back-link.spec.ts`).

**Closed: an unmatched `/admin/*` URL now returns a real HTTP 404, not a soft 200.** The status assertion in `not-found-inside-shell.spec.ts` was `test.fixme` until this fix; it's now a normal, passing assertion (the harness's second live catch on this route tree, after the in-shell-rendering half above). Two independent bugs, both required fixing together — the first is what the original writeup predicted, the second was found only by driving a live built app and reading response headers, since neither matched the framework's documented behaviour:
1. `app/admin/layout.tsx` was a `"use client"` component. Every hook the admin chrome needs (`usePathname`/`useRouter`/`useAuth`/`usePersistedBoolean`) forces `"use client"` on whatever file declares them, and Next commits a client component's shell before a `notFound()` thrown by a nested Server Component page (`app/admin/[...catchAll]/page.tsx`) can set the response status. Fixed by splitting the file: `layout.tsx` is now a plain Server Component that renders a new client `AdminShell` (`apps/admin/app/admin/_components/AdminShell.tsx`), which carries every hook and every pixel of the old layout unchanged.
2. That split alone did **not** fix the status — verified by curling a built app with only the split applied, still 200. `AdminShell`'s own auth-loading gate (`if (!ready && !isUnguarded) return <Loading/>`) was *also* omitting `children` from the returned tree while auth state was unresolved — and `ready` (from `lib/auth.tsx`) is always `false` on every server render, since it flips `true` only via a client-side `useEffect` reading `localStorage`. So the loading branch, not the routed page, was *always* what Next rendered for the response it sent — regardless of whether that routed page was a real page or a `notFound()`. Fixed, ***originally***, by keeping `children` present but invisible via an early `return` with a separate `<div style={{display:"none"}}>{children}</div>` branch — the shape has since changed again; see the paragraph below.

Confirmed both were necessary: reverting either half in isolation (tested via a throwaway swap back to the pre-fix single-file `"use client"` layout, and separately via a version with the split but the loading-gate unchanged) reproduced the 200; the harness's status assertion failed with `Expected: 404, Received: 200` against the pre-fix build and passed once both fixes were in place. `/admin/personas` (a real page) and the three `next.config.ts` redirects (`/admin/rbac`, `/admin/skills`, `/admin/automations`) are unaffected — confirmed by curl.

**`AdminShell` renders one single, stable tree: a `display:"none"` early return would remount the page on every `ready` flip.** An early `return` for the `!ready` branch put `children` under a *different* parent element (a bare hidden `div`) than the `<main>` it sits under once `ready` is true — two structurally different trees. React reconciles by position/type, so `children` (and every component inside it, including a page's own local state) was torn down and rebuilt from scratch on every `ready` flip, not just on the very first commit. `AdminShell` therefore has a **single `return`, one tree, no early exit**: `children` always renders inside the very same `<main>` element, in the very same position among its siblings, in *either* state; the sidebar/main/agent-panel chrome is CSS-`visibility`-toggled in place (never omitted or reparented) and the loading overlay is a fixed-position `showLoading && <div>...</div>` *sibling* that doesn't shift anything else's position in the tree. Proven by `AdminShell.mount.test.tsx`, which tracks a mount-effect counter across a simulated `ready` flip and asserts it never exceeds 1 — mutation-proven red (counter hits 2) against the reverted `display:"none"`-early-return shape.

The same change also closed the residual `useClient()` gap `AdminShell.tsx`'s own comment had flagged as out of scope for the tree-shape fix: a page's mount-effect fetch (the `useCallback([client]) → useEffect([load])` shape every admin page uses) still fired **twice** on a hard load — once unauthenticated (a real `401`, logged both client- and server-side) on the necessarily-token-less first commit, once more when `useClient()`'s `useMemo` recreated the client object the instant `token` resolved from `localStorage`. Fixed at the source rather than per page: `useClient()` (`apps/admin/lib/client.ts`) now creates its `CollHiveClient` **once** — `token`/`clearToken`/`router` are read through refs instead of sitting in the memo's dependency array — and `lib/auth.tsx`'s `AuthProvider` exposes a one-time `waitForAuth(): Promise<string | null>` that resolves (with the freshly-read token, not a re-read of React state) the instant localStorage has been consulted. `packages/api-client`'s `ClientConfig` gained a matching optional `waitForAuth?: => Promise<void>` that `http.ts`'s `request()` awaits before building headers on every non-`noAuth` call — so the mount effect still fires exactly once (nothing about the tree shape changed to prevent that), but the request it issues now *waits* for auth to resolve instead of going out immediately unauthenticated. A live Playwright probe (`/admin` and `/admin/access`, logged in, driven against a real built app + real backend, not a mock) measured the request set at **8** on `/admin` and **7** on `/admin/access`, both all-authenticated (except the two always-`noAuth` calls, `/api/tenant/config` and `/api/health`), zero `401`s and zero console errors; a companion unit test (`apps/admin/lib/client.mount.test.tsx`) pins the one-request/one-effect-run/authenticated invariant directly, mutation-proven red (2 effect runs, 2 fetches) against the pre-fix `useMemo([token, clearToken, router])` shape.

**The token has one source: a hook-local copy of it broke sign-in.** The shape above, with a second, hook-local copy of the token, traded a hard-load bug for a sign-in bug. `useClient()`'s `waitForAuth` wrapper applied the boot-time-resolved token to its own `tokenRef` exactly once, guarded by a per-hook-instance `bootTokenAppliedRef`. That "once" was scoped to each `useClient()` *instance*, not to the app's lifetime: any consumer that first mounted *after* sign-in already happened — which is exactly what a client-side navigation to a fresh admin page does — had its own `waitForAuth()` resolve for the first time with the *boot-time* token (`null`, for a visitor who was signed out when the app booted), clobbering the real, already-set token back to `null`. With no `Authorization` header, `http.ts`'s `sentCredentials`-gated `onUnauthorized` guard correctly stayed silent (a `401` with no credentials sent looks exactly like "auth hasn't loaded yet") — so the failure mode was not a redirect loop but something quieter and worse: every admin page 401'd silently after sign-in, rendering plausible-looking zeros, recoverable only by a hard reload. Live probe before the fix: after "Sign in as dev admin," `/admin` showed 6 requests all `auth=NO status=401`; navigating to `/admin/access` showed 4 more, `/admin/models` 6 more, with `TOKEN: dev` in `localStorage` throughout — the token was real and present, just never read.

Fixed by removing the second copy rather than patching its "once" condition a third time: `lib/auth.tsx`'s `AuthProvider` now owns the **one** authoritative, synchronous token source — a `getToken(): => string | null` reading a ref the provider itself writes in the same call as `setToken`/`clearToken`/the boot-time `localStorage` read — and `waitForAuth` was narrowed from `Promise<string | null>` to `Promise<void>`, conveying readiness only. `useClient()` (`apps/admin/lib/client.ts`) passes `getToken` straight through to `createClient()`; there is no `tokenRef`, no `bootTokenAppliedRef`, no hook-local copy of the token left anywhere in the file, and therefore nothing that can go stale relative to `AuthProvider`'s own state regardless of when or how many times a `useClient()` consumer mounts. `packages/api-client`'s `http.ts` needed no change — it already awaited `waitForAuth()` and then called `getToken()` fresh, at request time; the bug was entirely in what `getToken()` had been wired to read. Re-measured live with all four flows: hard load logged in (8/`admin`, 7/`admin/access`, unchanged, 0 401s); **sign-in then navigate to `/admin/access` and `/admin/models` — the case a hook-local copy breaks — now 0 401s, all requests authenticated, dashboard shows real counts**; sign-out (0 authenticated requests afterward, token cleared, redirected to `/admin/login`); logged-out hard load (no hang, redirects to login, the pre-auth requests are the same harmless unauthenticated race as before). `apps/admin/lib/client.mount.test.tsx` gained a dedicated regression test mounting a *second*, later `useClient()` consumer only after a captured `setToken` call — red (`Authorization` header `undefined`) against the hook-local-copy code, green after; reintroducing the deleted `bootTokenAppliedRef` pattern as a mutation turns it (and the original hard-load test) red again, confirming both tests actually catch this class of bug rather than merely a specific implementation.

### Admin Portal — Automations section shell

The Automations section folds `/admin/skills` into a tab under a
single `Automations` nav item, per the original
design's tab strip: **Skills | Blocks | Automations**,
`padding:12px 2px`, `gap:24px`, active tab gold text + 2px gold underline,
inactive tab `--color-text-secondary` + transparent underline. This is a
shell/IA slice — each tab's own content is carried over unchanged (Blocks:
the pre-existing block-library management UI; Skills: the pre-existing
skill/group list-and-editor UI) or, for the one genuinely new tab, an honest
placeholder. What the slice itself settled:

- **Each tab is a real Next.js route, not client-side tab state**
  (`apps/admin/app/admin/automations/{layout.tsx,skills/page.tsx,
  blocks/page.tsx,workflows/page.tsx}`) — `/admin/automations/skills`,
  `/admin/automations/blocks`, `/admin/automations/workflows` (tab label
  "Automations" — see the naming note below). A route-per-tab means a
  bookmark or a shared link to one tab survives a reload; client-only tab
  state would lose that on first load (start on the default tab, then
  flicker to the linked one) or need its own querystring convention to
  avoid it. The shared `layout.tsx` renders the tab strip and highlights
  the active tab from `usePathname()`; each `page.tsx` is otherwise a thin
  wrapper around its pre-existing `*Inner` component.
- **Blocks moved off the bare `/admin/automations`, onto its own
  `/admin/automations/blocks` tab route, symmetric with Skills and the
  third tab.** Leaving Blocks at the bare `/admin/automations` (where the
  nav link, `AdminPage.AUTOMATION_BLOCKS`, and the `AGENT_NAVIGATE_EVENT`
  listener already pointed) would have minimised the diff — rejected:
  keeping the section root as one tab's real content, forever, is a worse
  trade than the small mechanical cost of moving it, especially once the
  real composer lands content behind the third tab and the asymmetry
  becomes permanent furniture instead of an artifact of the diff size. The nav
  link, `AdminPage.AUTOMATION_BLOCKS` (`backend/admin_agent/tools/
  navigation.py`), and the `AGENT_NAVIGATE_EVENT` comparison in
  `AutomationsPageInner.tsx`'s test were all updated in this change —
  exactly the change the `test_admin_page_routes.py` gate (added earlier
  in this same slice) exists to catch if any one of them is missed; it
  was run red-then-green against this specific move before landing.
- **The bare `/admin/automations` now has no page of its own** — three
  tabs live under it, none of them "the" section content — so it
  redirects to the Blocks tab (`apps/admin/next.config.ts`), the section's
  default (it was the whole page there before this change introduced the
  tab strip). The single `Automations` sidebar nav item's own `href`
  points directly at `/admin/automations/blocks` (not the bare
  `/admin/automations`), so an admin's session never actually traverses
  this redirect — it exists purely for a stray bookmark to the pre-tab
  URL. Because the nav item's real target is one specific tab but must
  still read "active" across all three (`/admin/automations/
  {blocks,skills,workflows}`), `apps/admin/app/admin/_components/AdminShell.tsx`'s
  `NAV_GROUPS` gives that one item a separate `activePrefix` field
  (`/admin/automations`) distinct from its `href` — every other item's
  `activePrefix` equals its own `href`.
- **This redirect is `permanent: false` (307), not 308 — the one
  deliberate exception among the three admin redirects, and the one that
  needed the most thought.** `/admin/rbac` and `/admin/skills` are
  genuine retirements: nothing in the app links to either path any more,
  so a permanent redirect is correct and a client is free to cache it
  forever. `/admin/automations` is different in kind, not degree — before
  the nav-href fix above, it sat on the path of *every session* (the nav
  item pointed straight at it), and even after that fix it is still the
  section's live "front door" for any external link or bookmark. A 308 is
  heuristically cacheable by default (RFC 7538 §3) and the redirect
  response carries no `Cache-Control` header, so a browser that cached a
  308 here would keep serving today's destination (the Blocks tab)
  indefinitely, bypassing the server entirely — including past a future
  a later change to the section's default tab, which is exactly the kind of
  change this redirect exists to stay flexible for. A 307 costs one
  avoidable round-trip per visit for anyone who bookmarks the bare URL
  directly (nobody does today — see above) in exchange for that
  flexibility never silently expiring.
- **`/admin/skills` redirects to `/admin/automations/skills`**
  (`apps/admin/next.config.ts`, 308, `permanent: true`) — mirroring the earlier
  own `/admin/rbac` → `/admin/access` redirect (removed with the Access
  page; both now 404), added for
  exactly this reason (`apps/admin` had no `not-found.tsx` then, so a 404
  under `/admin` rendered outside the admin layout entirely — no sidebar,
  no link back). `/admin/skills` has
  been a stable route for longer than `/admin/rbac` ever was, so the case
  for a redirect is at least as strong here, not weaker.
- **The tab strip has its own sociable test**
  (`apps/admin/app/admin/automations/layout.test.tsx`) — nothing else in
  the suite could catch a broken tab `href`: the backend
  `test_admin_page_routes.py` gate reads `ADMIN_PAGE_ROUTES`, a different
  map, not this file's `TABS`; Next's `typedRoutes` is off in this repo,
  so a typo'd `href` type-checks fine; `lint:components`/biome are
  structural only. The test renders the real layout at each of the three
  tab pathnames (plus the bare, redirect-only `/admin/automations`) and
  asserts, by role, which link carries the active gold-text/underline
  treatment — proven to bite by breaking one `TABS` href and
  watching it fail before fixing it back.
- **`ADMIN_PAGE_LABELS[AdminPage.AUTOMATION_BLOCKS]` reads "Blocks", not
  "Automations".** That dict is the Studio Assistant's only cue for page
  names (`backend/admin_agent/tools/navigation.py`) — leaving it saying
  "Automations" after this change would have the assistant announce
  "Navigating to the Automations page" while actually landing on the tab
  labelled Blocks, with the tab genuinely labelled "Automations"
  unreachable by that enum value at all (no `AdminPage` member exists for
  the placeholder `workflows` tab yet).
- **Route naming: the third tab is `workflows`, not `automations`.** A
  segment named `automations` nested inside the already-`automations`
  section folder would read as `/admin/automations/automations` — a
  doubled, easy-to-mistype segment that the real composer would then
  be stuck with permanently. `workflows` is a plain, non-colliding noun
  for what this tab holds (the shared library's automation
  definitions/workflows) that doesn't presume the exact
  blueprint/instance vocabulary a later schema split might settle on; the **label** shown in the tab strip stays "Automations" either
  way (labels and route segments are independent — the `AdminPage` enum's
  `AUTOMATION_BLOCKS` member is the precedent: value `automation_blocks`,
  tab label "Blocks").
- **The Automations tab (the composer library) was a placeholder at first.** That design — a persona-attached graph composer with
  Board/Canvas modes — depended on the blueprint/instance schema split,
  which landed later; it showed an honest "not
  built yet" empty state until then. **The real UI has shipped** — see "Admin Portal — Automation composer" below for the as-built page, and its one deliberate deviation
  from the original design (no persona chip in the composer toolbar; personas
  attach to blueprints from `/admin/personas` instead — that's where the
  actual attach/detach action lives).
- **No shared "+ New X" button in the tab-strip row.** The original designs draw one
  there, but each tab's own content already owns a creation entry point in
  its `HideableListPanel` header (Skills: "New skill"/"Bulk add"; Blocks: "+ Add") —
  duplicating it at the shell level would be two buttons doing the same
  job. Carried-over-as-is content keeps its existing entry point; the
  shell adds only the tab strip.
- **No per-item breadcrumb yet.** The original designs draw a contextual breadcrumb
  under the tab strip ("Automations › Skills › Book a meeting") reflecting
  the selected item — neither pre-existing page currently renders one, and
  adding it is properly the skill editor rebuild's job (against the
  original skill-editor design this change deliberately left alone per the
  "carry over as-is" scope).
- **`apps/admin/app/admin/agent-registry.ts` was left inconsistent on
  purpose, minimally, deferring to a later change.** Its `nav-skill-groups` entry
  still described the now-deleted standalone Skills nav link, and the
  three new `automations-tab-{skills,blocks,workflows}` ids this change
  introduces were **not** registered — both deliberate, since the whole
  file was imported by nothing. **Resolved by the file was
  deleted rather than fixed up or extended — element targeting is
  UUID-driven end to end (see the `AgentAction Types` section above), so
  a static nav-id map had no reader and nothing to register the new tab
  ids in.

### Admin Portal — Automation composer

The frontend replaces the earlier Automations-tab
placeholder with the real admin blueprint library and composer, and
extracts the composer itself into a shared `@collhive/chat-ui` export
("one composer component, shared... each host
supplies its own data source... and toolbar copy").

**`/admin/automations/workflows` — the blueprint list.** A
`DataTable` (columns Blueprint/Instances/Personas/Status), replacing
the earlier hand-rolled list-page convention (`/admin/personas`, the
Blocks/Skills tabs) this screen originally matched, since no design
existed for it at the time. Personas are computed client-side — walking
every persona reporting `automation_count > 0` and reading its real
attachment list, since the admin blueprint list/detail carry no persona
linkage of their own — rendered as `accent-outline` `Pill`s ("✦ {name}")
in their own column. Publish/Unpublish (in the Status column) and Delete
(a kebab `RowMenu` item) are row actions, not composer-toolbar buttons —
a blueprint's publish state and existence are list-level concerns, the
composer's own toolbar is purely about the graph. A 409 delete-while-
instances-exist surfaces the backend's own explanation verbatim (naming
how many users have it enabled) rather than a generic failure. "+ New
blueprint" (formerly `NewBlueprintModal`, a one-field form dialog) is now
the route page `/admin/automations/workflows/new` — exactly the deleted
modal's one field (Name) and its exact copy ("Everything else — trigger,
steps, delivery — is composed next.") — and navigates straight into the
composer on create, matching the deleted modal's own flow. Same
`DataTable`-row-focusability workaround as Blocks/Models (§Admin Portal —
Automations: Blocks, above): the bare `data-agent-id` for
`automation_blueprints_write`'s `focus_element` target lives on the
"Blueprint" column's own open-button, `getRowId` returns a prefixed key.

**`/admin/automations/workflows/[id]` — the composer**, toolbar (back chevron, breadcrumb, title,
status pill, Board/Canvas toggle, Validate, Save), paths bar, and the
graph canvas/board + step config panel/block picker underneath, all via
the SAME components (`AutomationBoard`, `AutomationCanvas`,
`AutomationStepConfigPanel`, `AutomationBlockPicker`,
`AutomationGraphIssuesPanel`) the employee automation destination already
used. It follows the admin theme, light included (decision 2026-10-21): the shared `--color-composer-*` palette has a light value, and `apps/admin/e2e/contrast.spec.ts` walks the route plus its armed add card, block picker, dirty draft and step config panel in both themes. Two deliberate deviations from the original design:

**Each `+` opens the picker for its own column.** The block picker is filtered to the type of the `+` that opened it, in the admin composer and the employee's own-automation composer alike (the picker is shared):
- **+ Trigger:** triggers; heading "ADD A TRIGGER".
- **+ Check:** conditions and *for each*; heading "ADD A CHECK".
- **+ Step:** actions, plus the owner's personal skills in the employee composer; heading "ADD A STEP".
- **+ Delivery:** deliveries; heading "ADD A DELIVERY".

A type with no blocks says "No trigger blocks available." ("No … blocks match." while searching), and the search placeholder counts only that type's blocks. Every block kind is reachable from one button, which a test asserts over the real `AutomationBlockKind` catalogue.

**The automations list row menu** is **Edit**, then a separator and a red **Delete**. Edit opens the same page as clicking the automation's name.

- **Status pill reads PUBLISHED/DRAFT, not ACTIVE/EDITING.** The original design
  draws an ACTIVE pill on the composer, but per its own decision
  ("Blueprint status pill = published — the pill can only mean
  published"), a blueprint has no run status of its own; `published`
  (green) vs. a dirty/unpublished draft (gold) is what's actually true
  here. `AutomationComposerToolbar`'s `ComposerStatus` union grew two new
  values for this, reusing the employee pair's exact tone tokens.
- **No persona chip in the toolbar.** The original design draws one ("✦ Sales
  Ops") next to the status pill. This change adds the `titleExtra` slot
  needed to render one (`AutomationComposerToolbar`/`AutomationComposerShell`,
  additive), but leaves it unpopulated here — persona↔blueprint
  attach/detach is a real, editable action, and that action lives on
  `/admin/personas` (see below), not as a read-only chip inside the
  composer. A future slice can populate `titleExtra` once there's a
  reason to surface it there too.

**The composer is genuinely one shared implementation, not a port.**
`AutomationGraphComposer` (`@collhive/chat-ui`) is the single-automation
composer extracted from the employee's own `AutomationsScreen`, generalized over its data source, status vocabulary, and toolbar
extra chrome only — every other behavior (the block picker, 422 issue
pinning, the unreachable-step flag, the one-time webhook-secret reveal,
Escape-to-back-out) is unchanged. The admin host supplies a small adapter
(`apps/admin/app/admin/automations/workflows/_lib/blueprintAdapter.ts`)
converting the admin blueprint API's leaner shapes to what the shared
composer already reads. See ARCHITECTURE.md §Automations\' admin blueprint composer UI
paragraph for the full mechanism.

**Persona ↔ automation attach/detach lives on `/admin/personas`.** The
Personas detail page's Automations section (a "not linked yet" placeholder
until the persona/automation link was read) now lists real attached blueprints — published pill,
instance count, "Open in composer ›" (opening this same composer route) —
with hover-to-detach, and a "+ Attach automation" action opens an inline
search-and-multi-select modal over the admin blueprint catalog. No
separate route for this, unlike the skills attach flow's own
`/admin/personas/[id]/attach-skills` page — nothing mandates a full page
for a search-and-pick-blueprints flow this size.

**The attachment governs.** The attach-automations panel
(`AttachAutomationsPanel`, now an `InlinePanel` — see the table below)
opens with one muted help line: *"Employees connected to this persona can
see and enable the automations it offers — no one else can. Detaching one
stops offering it: an employee who already enabled it keeps their copy,
but it stops running until another of their personas offers it."* The link
is what puts a blueprint in an employee's strip and lets them enable it,
not a display tag. The admin blueprint list already shows the offering
personas in its Personas column, so no other admin UI changed.

**Steps run as a persona.**
Every blueprint's AI steps run as the persona through which the employee
reaches it, with that persona's tools — there is no switch: the earlier *"Steps
run as the offering persona, with its tools"* toggle (new-blueprint form
and composer) and the readiness band with its **"Turn on"** button are
gone (a declared breaking change). The new-blueprint form has the Name
field only.

- **Attach automation** (`/admin/personas`, the `InlinePanel`): attaching
  a blueprint to a persona that does not offer one of its steps' skills
  shows the server's sentence inline (`attach-automations-error`) — not
  "API error 422: …"; the Workflows list's Publish shows a publish refusal
  the same way.

**Needs attention — the persona health marker (permanent).** A blueprint one of whose attached
personas does not offer a step's skill (migration `0118` switched every
blueprint without a check; a skill can also leave a persona later) carries
a band (`PersonaSkillReadinessBand`, `data-testid="persona-skill-readiness"`,
`data-ready="false"`) from the server's `persona_skill_readiness`; a
blueprint whose personas all offer every step's skill shows nothing.

- **Content** — a warn `Pill` *"Needs attention"* and one line per persona
  that does not offer a step's skill, from the server's ready-made message:
  *"Finance does not offer Invoice Check (step 2, Check invoices)"*. No
  button: the fix is the admin's (add the skill to the persona, or detach
  the blueprint from it), after which the band disappears.
- **Where** — in the Workflows list, compact, under the blueprint's name in
  its row; in the composer, in a thin band above it, with one muted
  sentence: *"Each step runs as the persona the employee reaches this
  blueprint through, so runs through a persona named above are refused
  until you add the skill to that persona, or detach the blueprint from
  it."* The composer re-reads it after each graph save.

**The admin's "Writes" badge.** In the admin composer, an AI step whose
run could call a tool that makes changes shows a quiet bordered badge (not the danger
marker) headed *"Writes"*, then one line per persona the blueprint is attached to:
*"Finance: Mail.send, Mail.draft"*, plus *"The skill declares: Mail.archive"* for tools
the step's skill declares; its footer says *"Each employee who enables it approves
these for themselves."* (`AutomationBoardWritesBadge`; the canvas glyph is not the
"blocked" one). Nobody approves anything on the admin side. The library row
(`/admin/automations/workflows`) shows a *"Writes"* pill beside the blueprint's name
when any step does. With "Allow automations to write" off, the composer shows the red blocked marker instead and the pill reads *"Writes (blocked: read-only workspace)"*. In the block picker (both composers) a block whose skill writes is selectable while writes are allowed, captioned *"writes, needs approval"*; with writes off it stays disabled, captioned *"writes, automations can't write in this workspace"*. Editing an existing step's settings and saving clears every
enabler's approvals of that step (they see "Needs tool approval"); steps left alone,
renaming, and publishing or unpublishing change nothing.

**The blocked-write marker names its tools** (`AutomationBoardBlockedMarker`,
on the Board cards and the Canvas nodes — the employee's own board and the
admin composer alike). A step whose run could reach a tool the read-only
ceiling blocks shows the danger-tone marker headed *"N tools blocked —
writes (read-only)"*, then one line per tool: *"Finance attaches
gmail.send"* for a tool the run persona attaches, *"the skill declares
invoices.update"* for one the step's skill declares. On the employee side
the persona is the one they run the blueprint as; in the admin composer
every persona the blueprint is attached to counts (the worst case), each
named; N counts distinct tools, so a tool several personas attach is one
line naming them all (*"Finance, Sales attach gmail.send"*). The marker
shows whenever the step's `blocked_write_tools` is non-empty (the one
preview field — the boolean `blocked_write_skill` is gone); on
an employee's own automation the persona is the one each step runs as (the
first of theirs offering the step's skill). The block picker disables a
row the same way when the block's `blocked_write_tools` is non-empty.

### Admin Portal — Skill editor

The skill editor is rebuilt against the
original skill-editor design: the declared-tools checklist becomes editable
(removing the earlier multi-tool save block), `expects` is
wired end to end, classification renders read-only, and the skills list
gains a filter that also matches on tool name. What the slice settled beyond
the original design itself:

- **The declared-tools checklist (`SkillToolsChecklist.tsx`) is grouped by
  server, one section per server** — the header shows the server's
  **display name** (`server.display_name`, e.g. `Google Calendar`), no kind
  label and no `(Native MCP)`/`(API Wrapper)` suffix. (Until decision 2026-10-20, it showed the server's stored slug, matching the
  design's `google-calendar`; a tool source has no slug any more, only an id
  and a unique display name.) The kind is still tracked internally per
  section — it drives the "View in API Wrapper" link below — just not
  rendered in the header. Below the header: one row per tool
  available on that server (from `listMcpServerTools`, now extended with a
  `mutating` field — see below), a checkbox, the tool name, and a resolved
  classification label. Checked = declared on the skill; unchecked =
  available on that server but not (yet) declared, shown dimmed at
  `opacity:0.55` — the original design's own `events.delete` row demonstrates
  exactly this state, including that an undeclared tool still shows its
  classification. **Checkboxes are plain native `<input type="checkbox">`
  with `accent-amber-400`, not the original design's bespoke filled-square art** —
  every other checkbox already built in this admin surface (role-grant
  opt-in, override-description) uses that pattern; matching it here keeps
  one convention across the form rather than introducing a second,
  visually distinct checkbox style for one section.
- **A skill's declared tools may span more than one MCP server** — the
  design only draws one section because its example skill happens to use
  one server, but the schema (`skill_tools.mcp_server_id` per row, since
  migration 0081) and the design's whole premise support many. The original design
  doesn't draw how an admin adds a second server, so this change added an
  **"+ Add tools from another server…" select** below the checklist
  (`SkillToolsChecklist.tsx`), populated from `listMcpServers()` minus
  servers already shown, plus a small "×" per section header to remove a
  whole server's declarations at once.
- **Per-tool "resolved classification" (`freebusy.query — read-only`,
  `events.insert — mutating`) is the declaration's own override if set,
  else the tool's server-inferred classification — not a flat fallback to
  "unclassified".** This needed a new field: `ToolOut.mutating`
  (`backend/schemas/mcp_servers.py`), computed in
  `list_mcp_server_tools` via the same `infer_mutating` dispatch already
  uses, with no skill context (the tool's own classification, as read from
  the server's manifest/wrapper method). The frontend combines override ??
  inferred (`declaredTools.ts`'s `resolveClassification`) — this is the
  literal mechanism `backend.agents.groups.base._mutating_for_call` uses at
  dispatch, so the editor never shows a classification dispatch wouldn't
  actually apply. Two states only (read-only / mutating) — a still-`null`
  resolution reads as mutating, fail-safe, matching the effective
  classification's own direction (below).
- **The save payload ALWAYS sends an explicit `mutating` for every declared
  tool — it never omits the key.** Per `DeclaredToolIn`'s three-state wire
  contract (`backend/schemas/skills.py`), an OMITTED key means "classify
  this ONCE now and CACHE the result onto the row, forever" — a fine
  default for the earlier single-tool form (which never had a checklist to
  omit from), but wrong for a checklist where the SAME (server, tool) pair
  routinely gets unchecked and re-checked, or a whole server section
  removed and re-added, within one editing session. A first version of
  this editor omitted the key for any currently-unchecked-then-checked
  entry, which (a) silently discarded an admin's existing override the
  moment they toggled a checkbox off and back on (the stored value would
  be overwritten by a fresh inference on save),
  and (b) regressed the earlier form's own behaviour for every genuinely
  NEW declaration too — the old form always sent an explicit `null`, so a
  freshly declared tool's classification stayed live-resolved forever; the
  omit-on-new-checkbox version instead froze whatever `infer_mutating`
  returned at save time onto the row, where `reclassify_null_skills_for_server`
  (which only ever touches NULL rows) would never revisit it again even
  after the tool's own classification later changed upstream. Fixed
  by separating two pieces of state in `SkillForm.tsx`: `originalOverrides`
  (a `Map` of every (server, tool) pair's stored override, populated once
  from `skill.tools` on load and refreshed from the server's own response
  after each save — checkbox toggles NEVER touch it) versus `checkedKeys`
  (a plain `Set`, the actual on/off UI state). The save payload always
  reads `originalOverrides.get(key) ?? null` for a checked key — a pair
  that has EVER been declared this session (through any number of
  uncheck/recheck or remove-section/re-add cycles) resends its real
  override unchanged; a pair that has genuinely never been declared this
  session sends explicit `null`, matching the old form's default exactly.
- **"Effective classification" derives from the SAME resolved values the
  per-tool rows show — not the raw stored overrides.** The skill-level line is not
  computed from the tool's own STORED override alone ("any declared tool
  that is not explicitly `mutating=False`"), which ignores inference
  entirely and gives a wrong answer: a declaration with no override that resolves read-only via
  inference showed "read-only" on its own row while the skill-level line
  still said "mutating" / "read-only automations will refuse this skill" —
  exactly backwards from what dispatch would actually do (`_mutating_for_call`
  resolves the SAME way the row does). So it feeds
  `effectiveMutating` the RESOLVED value per declared tool
  (`resolveClassification(override, inferred)`), computed from the same
  `sections`/`ToolOut.mutating` data the checklist rows already use — not a
  second, cheaper approximation. `declaredTools.ts`'s `effectiveMutating`
  itself stayed generic (it doesn't know or care which basis a caller
  feeds it) because `SkillGroupSection.tsx` (`SkillListRow.tsx`)'s list-row badge still uses the
  cheaper raw-stored-value basis — fetching every visible skill's tools'
  live inferred classification just for a compact list badge would be a
  per-row manifest fetch (tracked separately, not fixed here). That list badge is a documented approximation, not
  a second instance of the same bug: it is a coarser, still fail-safe
  summary, and nothing in its own copy claims to reflect live dispatch
  behaviour the way the editor's caption text does.
- **`SkillMutatingSelect.tsx` (the per-skill override dropdown) is REMOVED
  — a deliberate capability withdrawal, not a refactor casualty.** This was settled explicitly: the `mutating` override is scoped per
  DECLARATION (`skill_tools`, keyed `(skill_id, mcp_server_id, mcp_tool)`
), and a skill only ever had exactly one declaration before
  multi-tool skills, so a single skill-wide selector was never wrong until this change
  made multi-tool skills real. A control still shaped "one classification
  for the skill" would misrepresent that scope the moment a skill declares
  more than one tool. The override remains a real, working API-level
  affordance (`DeclaredToolIn.mutating`, still honoured by `create_skill` /
  `update_skill` and their Admin Control tool equivalents) — only the
  admin-portal UI control for setting it is gone; there is no in-app way
  left to SET an override at all. There is one indirect in-app way to
  CLEAR one back to fail-safe: uncheck the tool and save (a deliberate
  removal), then re-check it and save again — the second save is, from the
  editor's perspective, a genuinely new declaration (see `SkillForm.tsx`'s
  `originalOverrides`/`checkedKeys` split and its post-save resync), so it
  sends explicit `null`. The editor never sends `null` for a declaration
  that stays continuously checked; every existing override that isn't
  explicitly cycled off-then-on this way survives unchanged, by design —
  see the "save payload ALWAYS sends an explicit `mutating`" bullet above
  for the full `originalOverrides`/`checkedKeys` mechanism. `SkillMutatingBadge.tsx`
  (display-only) survives, now fed the skill's EFFECTIVE classification
  (`declaredTools.ts`'s `effectiveMutating`) in the skills list row instead
  of just the first declared tool's raw value — see
  `SkillGroupSection.tsx` (`SkillListRow.tsx`).
- **`ToolParamsPreview.tsx` is REMOVED, not carried into the checklist.**
  It rendered one tool's parameter schema for the single tool the old form
  edited; with N declared tools and no single "selected tool" any more,
  there is no natural place left to hang it, and the original design doesn't draw
  per-tool parameter detail in the checklist either. Not reinstated
  elsewhere in this change — a possible follow-up, not a silent gap (no
  admin surface claims to show it).
- **Three capabilities the checklist rewrite initially dropped were
  restored, all three, each
  disclosed:**
  - **A declared tool absent from the server's currently-fetched
    manifest is now shown, checked, and individually removable.** The
    checklist's first version rendered ONLY the tools a fresh
    `listMcpServerTools` call returned — a declaration for a since-renamed
    or removed operation (or one added from a stale cached manifest) was
    invisible and had no on-screen way to be unchecked, even though it was
    silently preserved on every save. `SkillToolsChecklist.tsx` now renders
    such a pair as an extra "not in manifest" row (warning icon, its own
    resolved classification, same checkbox) alongside the fetched ones.
    This one is worth restoring outright — an
    admin genuinely couldn't see or remove something still affecting
    dispatch.
  - **Declaring a tool by typed name (the old form's `Combobox
    allowCustom`).** The checklist-only UI had no equivalent for naming a
    tool the fetched manifest doesn't (yet) list — e.g. one added
    server-side moments ago, before a manifest refresh. A small
    "declare a tool by name" input + Add button per section reuses the
    exact same "not in manifest" row the item above already built (a
    manually-typed name is, definitionally, also not in the fetched
    manifest) — one mechanism, two reasons a tool ends up there.
  - **"View in API Wrapper ↗" per declared tool**, for `wrapper`-kind
    sections only (resolved via `listWrappers()` matched on
    `mcp_server_id`), mirroring the old single-tool form's link. **It must not
    point at a retired route**: a naive port pointed at `/admin/tools/api-wrappers/{id}/edit`, ported verbatim
    from the earlier form — but that standalone editor route was retired
    for the in-place `WrapperDetailPane` on `/admin/tools/mcp-servers`
    (`McpServersPageInner.test.tsx` carries its own regression assertion
    that the old href is never rendered THERE), and `apps/admin` has no
    `not-found.tsx`, so the link 404'd an admin clean out of the layout.
    The covering test only asserted the href STRING matched the (wrong)
    pattern, so it stayed green while the destination didn't exist — fixed
    by pointing the link at `/admin/tools/mcp-servers?server={id}` (a real,
    already-supported deep-link query param that selects the server and
    opens its detail pane) and by rewriting the test to check the href
    resolves to an actual `page.tsx` in the route tree, not just a string.
  - Nothing was dropped without a path back — there is no remaining
    undisclosed capability loss from this change's checklist rewrite.
- **The description field drops its old "inherit from the bound tool,
  toggle to override" mechanic — it's just one always-editable textarea
  now**, matching the original design's plain box exactly. That mechanic only made
  sense when a skill had exactly one bound tool to inherit from; with a
  declared SET, "inherit from which tool?" has no single answer. "Draft
  with AI" is **kept** (the original design doesn't draw it, but dropping a working,
  tested feature wasn't asked for) — it now drafts from the FIRST checked
  tool (in `Set` insertion order), an arbitrary-but-deterministic choice
  given there's no longer one canonical tool.
- **"Used by" / "Attach to persona" is OMITTED entirely** — personas did not exist then, and building the affordance now
  would be dead furniture pointing at nothing. `owner_user_id` (personal
  skills, migration 0081) is likewise unwired — every skill is
  "shared library" today, so the "Skill · shared library" subtitle line is
  static text, not derived from the column, until personal skills reach the editor. (It stays static: a
  personal skill, `skills.owner_user_id` since migration 0139, never reaches the admin editor.)
- **A breadcrumb ("Automations › Skills › `<name>`") now sits above the
  editor** (`SkillBreadcrumb.tsx`) — it was explicitly left as "properly
  the skill editor rebuild's job" (see its own section above) since neither
  pre-existing page rendered one. Shown for both the "New skill" and edit
  panels.
- **Filter by skill/tool (a line item of the skill editor work) extends the EXISTING
  per-group filter input** (`SkillGroupSection.tsx` (`SkillListRow.tsx`), shipped earlier) to
  also match a declared tool's `mcp_tool` name, not just the skill's own
  name/display_name — rather than replacing the grouped-list left panel
  with the original design's flat, ungrouped, match-annotated search list. The
  design's left panel is NOT normative for this change (only the editor
  itself is); redesigning working, tested list IA to chase a panel the
  epic didn't call out as in-scope would have been scope creep. The
  design's "N matches · matched a tool name" annotation is not reproduced —
  the existing filter has no per-row match-reason display today and adding
  one is a separate, small enhancement, not part of "filter by skill/tool"
  itself.
- **Typography: the description and `Expects` boxes ship at `text-[13px]`,
  matching the original design's drawn 13px exactly, per the earlier precedent**
  (`text-sm` is 14px in this codebase's Tailwind scale, not 13px — an earlier note established that gap first). Chrome elements the original design draws
  smaller — tool names in the checklist, the section header, the
  classification badges — ship at `text-xs` (12px, matching the original design's
  own 12px there) and `text-[10px]`/`text-[11px]` for the smallest labels,
  not a single bespoke size reused everywhere. Labels/section headers
  reuse the existing `text-xs font-semibold uppercase tracking-wider`
  idiom already used throughout `apps/admin` (`Input.tsx` et al.), not a new
  pattern introduced by this change — so the already-documented
  caveat above (`tracking-wider` renders at Tailwind v4's default 0.05em
  here, not this project's `--tracking-wider` token) applies unchanged;
  not re-disclosed per-component.
- **Admin-control tools for skills verified, not assumed.** The Admin Control tools
  (`create_skill`/`update_skill`) already took `SkillCreate`/`SkillUpdate`
  directly — adding `expects` and the multi-server declared set required NO
  code change there, only updated tool descriptions (the LLM-facing text)
  clarifying the whole-set-replace semantics and `expects`'s meaning.
  `update_skill`'s description originally got the omitted-vs-`null`
  distinction backwards — it said omitting a tool's `mutating` "resets it
  to unclassified (resolved live at dispatch)", when omitting actually
  FREEZES a one-time inference onto the row and it is explicit `null` that
  resolves live (the exact three-state contract
  this same section documents above). A Studio Assistant asked to clear an
  override would, on the wrong text, have frozen one instead — fixed in
  the tool description alongside this doc. Proven with integration tests
  exercising the tools directly (`test_skills_admin_tools.py`), not
  inferred from the schema being shared.

**Sidebar**

- Width: 240px expanded / 48px collapsed
- Background: `--color-slate`
- Top: Logo lockup (32px icon + “COLLHIVE” wordmark)
- Bottom: User avatar, name, role badge, settings icon

**Main content area**

- Background: `--color-ink`
- Padding: `--space-8`
- Max-width: none — fills available space
- Page header: breadcrumb + page title + action buttons (right-aligned)

**Agent Panel**

- Width: 320px expanded / 48px icon-only rail
- Below 1280px viewport: switches to overlay drawer

-----

### Admin Portal — Skill editor: Instructions

A free-text field was added to the skill editor
(`SkillForm.tsx` — the same component renders the "New Skill" create form
and the edit panel), placed directly under "What this skill does":

- **Instructions** — a 5-row `Textarea`. Helper: *"The task prompt used
  whenever this skill runs: what to do, what to include, what to avoid.
  Task only — no persona, tone or greeting. Leave empty to add nothing."*
  This is the skill's own system-prompt addition (see ARCHITECTURE.md's
  "System prompt assembly" paragraph under §The Subagents); persona framing
  stays with the persona.

It is sent trimmed; clearing it saves `''` (the column is NOT NULL — there
is no null state). It is not required.

"What this skill does" (the description) is the text the employee reads:
its helper says *"Employees read this when they pick the skill with /, and
the model reads it when the skill runs. Describe what it does — not which
endpoints to call."* There is no routing description field and no "no
routing description" pill in the Skills list: skills are invoked, never
routed to, and the column was dropped (an
admin's routing text was moved into an empty description by the
migration). Bulk-added skills start with the tool's own manifest
description as their description.

### Admin Portal — Blocks editor

> **Superseded:** the master-detail rail this section
> describes (a left rail + an inline detail pane) is retired — the list is
> now a `DataTable` and the detail pane is now two route pages. See
> **§Admin Portal — Automations: Blocks** above for the
> as-built shape; `BlockForm` itself (the fields this section documents
> below) is UNCHANGED by that change and still accurate.

The Blocks tab is rebuilt as the original design's
full-page master-detail editor — left rail grouped by kind with "used in N
automations", right detail pane with a breadcrumb, kind badge, and an
always-editable form — replacing `BlockFormModal` (a centered dialog) for
every block kind, not just ai_step. The original design is normative for
the shared shell (list grouping, breadcrumb, Used-in chips) and for the ai_step Source section.
What the slice settled beyond the three designs:

- **Deep link is a query param, `?block=<id>`, not a nested route
  segment.** Mirrors `SkillsPageInner`'s `?skill=` exactly rather than
  inventing a second convention for the sibling Blocks tab — one pattern
  for "which item is selected in this master-detail page" across the
  Automations section. Unlike `SkillsPageInner` (which only READS the
  param on first load), this page also WRITES it: selecting a row, saving
  a new block, or cancelling back to empty all call `router.replace` to
  keep the URL in sync with the on-screen selection — settled this way
  because the page must keep the selection on reload, which a read-only deep link does not guarantee once the
  admin has clicked around. `router.replace` (not `push`) so browsing
  blocks doesn't pile up a browser-history entry per row click. The
  backend's `navigate_to`/`focus_element` AgentActions are unaffected —
  they already target routes and `data-agent-id` selectors, neither of
  which this changes.
- **Deep-link tests must keep the mocked `next/navigation` router/
  searchParams objects referentially STABLE across renders, same as
  `SkillsPageInner.test.tsx`'s own documented reason** — `useClient()`'s
  `useMemo` depends on the `router` object identity, so a mock factory
  returning a fresh `{ push: vi.fn(), replace: vi.fn() }` literal on every
  `useRouter()` call churns the client every render and re-fires the
  page's load effect continuously, not just on mount. This change's first
  draft of `AutomationsPageInner.test.tsx` missed it (copied the shape
  without the stabilizing `vi.hoisted` singleton) and the symptom was
  exactly what the pre-existing comment warns about: a flaky exact-count
  assertion in the "ignores a navigation to a different route" test,
  reading as a routing bug in the new page when the real cause was test
  wiring. Fixed by hoisting `router`/`searchParams` to module-level
  objects, mirroring the retired file's own pattern precisely.
- **The list rail's per-row Edit/Delete icon buttons are gone.**
  Selecting a row now opens it directly into the (always-editable) detail
  form — there is no separate "view" state to escape via a pencil icon —
  matching the original designs, which draw no per-row affordances at all beyond
  the name/subtitle/chip. Delete moved into the detail pane's header
  (next to the breadcrumb/title, mirroring where `SkillsPageInner` already
  puts its own per-skill delete), gated behind the existing
  `DeleteBlockModal` confirm dialog — kept as the one deliberate exception
  to the design's "no modals" rule: deleting a block is irreversible and the
  409-in-use path needs a place to show its own error, which a bare
  confirm() cannot do. `BlockRow.tsx`'s bare `data-agent-id={block.id}`
  (the admin-agent focus target) survives unchanged — only the
  now-removed prefixed `btn-edit-block-{id}`/`btn-delete-block-{id}`
  siblings are gone; `useAgentActions.focus.test.tsx` was updated to stop
  passing the removed `onEdit`/`onDelete` props, not to assert on them.
- **"+ New block" stays in the list panel's header, not the tab-strip
  row the original design draws it in.** `AutomationsLayout`
  renders the Skills/Blocks/Automations tab strip as one shared
  component with no per-tab action slot, and the Skills tab already
  established the working convention of a page-specific "+" button living
  in `HideableListPanel`'s `headerActions` (`SkillsPageInner`'s "+ New
  Group"). Adding a portal/slot to the shared layout to match the original design's
  literal button placement was out of scope for this change — the shared
  shell is frozen separately, and a tab-strip action slot would
  need to work identically for a future Skills-tab equivalent, not just
  Blocks. Deferred, not silently dropped: the button exists, it works, it
  just lives one row down from where the original design drew it.
- **`token_cap` is deliberately NOT built as a parameter, even though both
  ai_step designs draw it in the Parameters table.** The original designs draw
  `focus`/`token_cap` as EXAMPLE rows illustrating what `parameter_schema`
  content looks like (the table itself is the existing, generic
  `ParameterSchemaBuilder` — nothing ai_step-specific renders those two
  rows), and the design doc flagged this explicitly: `AUTOMATION_MAX_TOKENS`
  (`backend/constants.py`) is read by `_execute_ai_step`
  (`backend/automations/runner.py`) and only ever LOGS a WARN when a run's
  usage exceeds it — it is never enforced, no run is ever capped or
  refused. Shipping a `token_cap` admin control (or pre-filling it into a
  new block's parameter schema) would tell an admin their number does
  something it does not. Nothing stops an admin from typing a parameter
  named `token_cap` into the generic builder by hand — the builder has no
  reserved-name allowlist and shouldn't grow one just to special-case a
  name that means nothing at runtime — but this change ships no UI that
  suggests it, names it, or defaults it in. Wire real enforcement first
  (a follow-up, not scoped here), then revisit the original design's drawn
  default of 20,000.
- **Autonomy renders as a read-only chip, shown ONLY for ai_step blocks**
  (kind=action) — `graph_runner.py` reads `block.max_autonomy` from
  ACTION-role steps exclusively (`step.role == StepRole.ACTION`), so a
  trigger/condition/delivery/for_each block showing an Autonomy section
  would be describing a value the runner never reads for that kind, which
  is exactly what the original design itself confirms by
  omitting the section entirely for the Scheduled trigger. `MaxAutonomy`
  has exactly one member (`read_only`), so — same call as for tool
  classification — there is no control, only a static chip; a new
  ai_step block's `max_autonomy` is hardcoded to `"read_only"` at save
  time rather than read from any form field (the old modal's now-removed
  Max Autonomy `<select>` only ever offered "none" or "read_only" for
  every kind, which was already more choice than the runtime ever
  consulted outside ai_step).
- **The Source picker's skill search matches a skill's display name OR any
  of its declared tool names** (`AiStepSourceFields.tsx`), client-side
  over the full `GET /api/admin/skills` catalog — no new endpoint, per the
  design note (`SkillResponse` already carries `tools[]` and
  `expects`). Tool tags render as `mcp_tool` names joined by " · ", exactly
  the original design's `accounts.list · invoices.status` form; `expects` renders
  as `expects · <hint>` or `expects · —` when unset, matching both drawn
  rows (`Prep account brief`'s hint vs `Summarise a mailbox`'s em dash).
- **Switching Source clears the OTHER mode's field rather than leaving it
  stale in draft state** — flipping from Library skill to Free prompt and
  back does not restore a previously-picked skill id; the picker shows no
  selection until the admin picks again. Simpler and safer than trying to
  remember a per-mode draft across toggles: `BlockForm.submit()` always
  derives the WIRE value from the current `source` at save time
  (`library_skill` ⇒ the current `sourceSkillId` or a validation error;
  `free_prompt` ⇒ an EXPLICIT `null`, never an omitted key, per the earlier stopgap\'s
  wire contract for clearing the field on PATCH), so a stale
  `sourceSkillId` sitting in component state while `source==="free_prompt"`
  is simply never read — but not re-showing it as "selected" if the admin
  flips back avoids a control that looks selected without having been
  re-confirmed against the current picker contents. **This bullet described
  intended behaviour that the original landing never actually wired
  up** — `onSourceChange` was passed `setSource` directly, so `sourceSkillId`
  was never cleared and the picker DID keep showing the stale pick as
  selected. Fixed by routing the toggle through
  a `handleSourceChange` wrapper in `BlockForm.tsx` that clears
  `sourceSkillId` when switching to Free prompt, so the description above
  is now what the code does, not just what was intended.
- **The "Input · context envelope" explainer block renders ONLY in
  free-prompt mode**, matching the original free-prompt design exactly —
  the library-skill design draws no such block, going straight from the Skill
  picker to Parameters. Both modes run against the same context envelope
  at the runner level; the explainer exists to clarify the free-prompt
  case specifically (no typed binding, unlike a library skill's `expects`
  hint), so reproducing it under the skill picker too would be redundant
  with the picker's own `expects` caption.
- **`BlockResponse` gained `used_in: int` and `used_in_names: list[str]`**
  (both Pydantic-defaulted, so the generated TS type marks them optional
  — `?? 0`/`?? []` at every read site), computed by
  `backend.services.automation_blocks._usage_by_block`: ONE extra query
  for the WHOLE list (`list_automation_blocks`) or for a single block
  (`get_automation_block`/after `update_automation_block`'s write) — a
  join of `automation_steps` to `automations`, aggregated in Python into
  `{block_id: [distinct automation display_name, ...]}`, ordered by
  automation display name (the join order is
  otherwise unspecified, so which names a truncated list keeps would vary
  run to run), never N+1 (the statement-count discipline, pinned by a
  `before_cursor_execute` statement-counting test). `used_in` is a distinct-AUTOMATIONS count, not a distinct-STEPS
  count, matching the original design's "used in N automations" wording (a block
  referenced by two steps of the SAME automation would still read "used in
  1"). **`used_in` is NOT always `len(used_in_names)`**: `used_in_names` is
  capped to `AUTOMATION_BLOCK_USED_IN_NAMES_LIMIT` (`backend/constants.py`,
  this list is unbounded input to the admin
  assistant's prompt via the `list_automation_blocks` tool, see below), so a
  block used by more automations than the cap shows a truncated name list
  under a `used_in` count that is still the true total. The "Used in" chip list + "Deleting an in-use
  block is refused" caption render only for an EXISTING block being
  edited (a brand-new, unsaved block has no usage to show — the original designs
  don't draw this empty case either, since they only ever show an
  already-created block's detail pane).
- **`create_automation_block`'s response is left at the zero-value default
  (`used_in=0`) rather than querying usage for a block that cannot yet
  have any** — a fresh block cannot be referenced by any `automation_step`
  the moment it's created, so the extra query would always return the
  same empty answer; `update_automation_block`'s response DOES query
  current usage (an edit can happen on an already-in-use block, and the
  detail pane's chips should not vanish immediately after a save).
- **Admin-control tools: no new admin-assistant capability needed.** `get_automation_block`/
  `list_automation_blocks` (`backend/admin_agent/tools/automation_blocks.py`)
  already return `BlockResponse` directly — the `used_in`/`used_in_names`
  fields flow through to the assistant for free, no tool-description or
  schema change required for this change. The mutating
  block tools `source`/`source_skill_id`; nothing here adds further
  surface for them to cover.
- **The Chat Policy guard now fires on every ai_step tool dispatch,
  including each `for_each` loop iteration — one guard-model call per
  dispatch, accepted as the cost of screening everything** (see ARCHITECTURE.md §Automations for the one-line cross-reference next
  to the guard rule). Not new UI-visible behaviour for this change, but
  worth stating here since the Autonomy chip's "enforced per tool call, in
  infrastructure" caption is describing that same dispatch chokepoint —
  the guard call sits at the same point, just upstream of the RBAC/
  autonomy check the chip's caption already names.
- **`delivery: webhook` was missing from `BlockForm.tsx`'s frontend-side
  `VALID_SUBTYPES_BY_KIND` at the original landing, even though the
  backend has allowed it since migration `0072` and the
  design draws a "Delivery · webhook" row** — an untouched, zero-edit
  Save on an existing `delivery/webhook` block silently rewrote it to
  `delivery/chat` and wiped its `config`, because
  the kind→subtype sync effect ran on MOUNT (not only on an actual kind
  change) and found the stored subtype outside the known set. Fixed two
  ways: `webhook` added to `delivery`'s valid subtypes (config editor reused
  verbatim — `WebhookConfigFields`, since `validate_webhook_delivery_config`
  shares the inbound trigger's `auth_type`/`signature_header` shape), and the
  sync effect skips its first (mount) firing so an existing block's stored
  pair is never rewritten just because the form loaded — only a real,
  in-session kind change touches subtype from here on. (`validate_webhook_delivery_config`
  is a strict SUBSET of `validate_webhook_config`: the
  two share an identical `auth_type`/`signature_header` shape, but the
  delivery-side validator has no `provider` field. `provider` is
  trigger-only and unread by the outbound send path; see ARCHITECTURE.md's
  "identical `auth_type`/`signature_header` shape" phrasing.)
- **The mount-skip guard that makes the fix above work was itself unsound
  under React StrictMode** — a bare
  `useRef(true)` consumed on the effect's first firing is exactly the
  shape StrictMode's dev-mode double-invoke-on-mount defeats: the SECOND
  of the two mount firings ran the sync for real, with `kind` unchanged
  since mount, so a stored subtype outside `VALID_SUBTYPES_BY_KIND` could
  still be silently rewritten on load. Fixed by keying the skip on
  `(block identity, last-seen kind)` instead of a one-shot flag — a firing
  is a no-op unless BOTH differ from what was last recorded, which is
  false for either StrictMode mount firing and true only for a genuine,
  in-session kind change.
- **The Poll Interval + generic Caps JSON escape hatch is shown ONLY for
  `kind=trigger`** — it used to render for
  every kind except `for_each`, including `ai_step`, `condition`, and
  `delivery`, none of whose designs draw it and none of whose runtime
  code reads `caps` at all (`caps.poll_interval_seconds` is read
  exclusively off a TRIGGER step's block, `backend/automations/
  scheduler.py`; `for_each`'s `caps.hard_ceiling` has its own dedicated
  editor). For every non-trigger, non-for_each kind, `BlockForm.tsx`'s
  `buildCaps()` now passes whatever `caps` the block already has straight
  through unedited on save, instead of silently wiping them via a hidden,
  always-empty field — the same preserve-unknown-keys discipline already
  applied to `config`.
- **"Used in" chips are keyed by array index, not automation display
  name** — `automations.display_name` carries
  no uniqueness constraint, so two distinct automations sharing a name
  would have collided as React keys. The list is a static snapshot from
  the current `BlockResponse` (no client-side add/remove/reorder), so an
  index key is safe.

-----

### Admin Portal — Personas

The admin authoring/display surface over the `personas`/`persona_skills`
schema, with `PageHeader`/`FilterRow`/
`DataTable`/`RowMenu`/`InlinePanel` primitives. **Scope:** admin
authoring and display. What is attached
here governs: a persona's attached skills are what a conversation
selecting it routes among, for the users connected to it (connections
are made from the Users page; this list only counts them).

**Routes:**
- `/admin/personas` — a single `DataTable` (Persona/Skills/Servers/
  Automations/Users columns + a trailing kebab `RowMenu`), deep-linked via
  `?persona=<id>` (written by `/admin/personas/new`'s redirect) — scrolls
  the row into view and focuses its kebab trigger; this page has no
  separate detail pane left to "select" into.
- `/admin/personas/new` — full-page create form (unchanged).

**Dialog → replacement table:**

| Was (dialog / route) | Now |
|---|---|
| Attach-skills full-page route (`/admin/personas/[id]/attach-skills`) | `AttachSkillsPanel`, an `InlinePanel` under the row (kebab → "Attach skills") |
| — (new) | `AttachServersPanel`, the SAME `InlinePanel` pattern (kebab → "Servers & tools") |
| `AttachAutomationModal` (inline search-and-multi-select modal) | `AttachAutomationsPanel`, the SAME `InlinePanel` pattern (kebab → "Attach automation") |
| The old detail pane's inline `PersonaEditForm` | The SAME form, now the content of an "Edit" `InlinePanel` under the row (kebab → "Edit"; mirrors `AccessPageInner`'s own role-edit `InlinePanel`) — less the model setting, which has its own "Models" panel (below) |
| — (new) | `PersonaModelsForm`, the SAME `InlinePanel` pattern (kebab → "Models") — the model setting moved out of Edit |
| `DeletePersonaModal` | Kept as-is — a `ConfirmModal`, nothing typed to lose (kebab → "Delete", danger). Adds "This also deletes N employee automations." when `employee_automation_count > 0` — a number only, never names or owners |

Only ONE row's panel is open at a time (`activePanel`), the same
single-expanded-row convention as `UsersPageInner`'s change-role band.

**The row menu (kebab), in order:** Edit · **Models** ·
Attach skills · Servers & tools · Attach
automation · — separator — · Delete (danger). Each item carries its own
`data-agent-id`: `persona-edit-<id>`, `persona-models-<id>`,
`persona-attach-skills-<id>`, `persona-servers-<id>`,
`btn-attach-automation-<id>`, `persona-delete-<id>`.

**"Models" panel.** The kebab's second item, on every
persona — opens `PersonaModelsForm` in the row's `InlinePanel`, titled "Models for
<name>". It holds the persona's **model setting** and nothing else: the
shared `ModelSetting` ("Models" — required: at least one model)
with its one ordered list, prefilled from the row's `models`. Its own
**Save** PATCHes the persona with `models` only (the filled-in rows,
whole and in order) — no identity field — then closes the panel, returns
focus to the row's kebab and updates the row from the response, as Edit
does. A 422 refusal of the setting shows inline at the setting, worded by
its code (`modelSettingErrorOf`), and the panel stays open; any other
failure shows as a `role="alert"` line above the buttons, focused.
**Cancel** discards. Escape closes the panel only while nothing has
changed — once the primary or the list differs from the row, the panel is
`dirty` and Escape is a no-op (the same rule as Edit). A persona with no
model opens with the first model preselected (the required picker
auto-picks), so the panel starts dirty: Escape does nothing until Save or
Cancel. This predates the change when it applied to Edit. The "Edit" panel
no longer shows or sends the model setting.

**"Tool calls per answer" — the panel's second group.** The
panel keeps the label "Models" (decision 2026-10-08); under the model
setting, a `<fieldset>` legend **"Tool calls per answer"** with one line
of helper text — "In a conversation with several personas, the lowest hard
limit and the lowest “ask to continue” among them apply." — then two shared
`Input`s, side by side (stacked on a narrow screen), and a third full-width
one (the hard limit is optional and there is an automation
limit), then a fourth, required one, **Failed tool calls in a row before the
answer stops**:
- **Hard limit** (`form-persona-tool-call-hard-limit`, number, optional,
  placeholder "No limit", prefilled from `tool_call_hard_limit` — empty =
  off = unlimited, the default for a new persona) — helper "The answer stops
  after this many tool calls (1–100) and is written from what was gathered.
  Leave empty for no limit."
- **Ask to continue after** (`form-persona-tool-call-soft-limit`, number,
  optional, placeholder "Never", prefilled from `tool_call_soft_limit`) —
  helper "After this many tool calls the employee is asked once whether to
  continue. Leave empty to never ask." Any 1–100 while the hard limit is
  empty; below the hard limit when one is set.
- **Failed tool calls in a row before the answer stops**
  (`form-persona-tool-failure-retry-limit`, number, **required**, 1–100,
  prefilled from `tool_failure_retry_limit`, default 10 — never empty) — helper
  "If this many tool calls fail one after another (a success starts the count
  over), the answer stops with the tool's error (1–100, default 10). Applies
  with or without a hard limit, in chat and in automation steps. In a
  conversation with several personas the lowest applies." Error: "Enter a
  whole number from 1 to 100."
- **Tool calls per automation step**
  (`form-persona-automation-tool-call-hard-limit`, number, optional,
  placeholder "No limit", prefilled from `automation_tool_call_hard_limit`,
  default 50 for a new persona) — helper "An automation step run as this
  persona stops after this many tool calls (1–100). Leave empty for no
  limit. Separate from the chat limits above." An automation step never uses
  the chat hard limit.

Validated inline as typed (`lib/toolCallLimits.ts`, the server's rules):
"Enter a whole number from 1 to 100, or leave it empty for no limit." under
Hard limit and under Tool calls per automation step; "Enter a whole number
from 1 to 100, or leave it empty to never ask." / "Ask after fewer tool
calls than the hard limit (N)." under Ask to continue after — each the
input's error state (`aria-invalid`, described by the error line). Save
does nothing while either is invalid. **One Save for the panel:** it
PATCHes the limits (`tool_call_hard_limit`, `tool_call_soft_limit` and
`automation_tool_call_hard_limit` — each `null` when emptied — and
`tool_failure_retry_limit`, always a number) only when they
changed, and the model setting when it
changed or when the limits did not (a save of only the limits sends only
them). A 422 refusal of a limit (`ToolCallLimitError`) shows under its
input, worded by its code, never with the server's sentence; the panel
stays open. A changed limit makes the panel `dirty`, like a changed model
setting (Escape is then a no-op).

**Skills/Automations columns render unit-bearing text, not a bare
integer** — `"6 skills"` / `"1 automation"` / `"no automations"`,
matching the original design's own copy.

**Servers column and "Servers & tools" panel.**
- A **Servers** column after Skills counts the persona's attached MCP
  servers (`PersonaListItem.server_count`, disabled servers included) in
  the same unit-bearing form ("2 servers" / "1 server" / "no servers",
  `data-agent-id="persona-server-count-<id>"`).
- The kebab's **"Servers & tools"** item (`persona-servers-<id>`, after
  "Attach skills") opens
  `AttachServersPanel` in the row's `InlinePanel` ("Servers & tools for
  <name>"), the same pattern as Attach skills: a help line ("Attach adds
  every tool the server publishes, now and later; Choose tools picks a
  fixed set. Chat still uses the persona's skills for now."), a search box
  (`attach-servers-search`, initial focus) matching a server's name or any
  tool name, then one `AttachableServerRow` per server — attached ones
  first (tinted), then every enabled server not yet attached.
- A row (`attachable-server-row-<serverId>`) shows the display name, a
  **Per-user** pill for a per-user-credential server, a **Disabled** pill
  for an attached server that has since been disabled, and a status line:
  "<kind> · N tools" when not attached; "All tools — follows the server's
  manifest (all N tools)" for a whole-server attachment; "k of N tools"
  for a chosen list (k counts the names still in the manifest).
- Buttons: **Attach** (`btn-attach-server-<id>`, unattached rows — saves
  every tool, following the manifest: `tool_names: null`, the default),
  **Choose tools** (`btn-choose-tools-<id>`, toggles the checklist), and
  **Detach** (`btn-detach-server-<id>`, attached rows).
- The checklist (`ServerToolChecklist`) opens with a **Follow the server**
  switch (`role="switch"`, `data-agent-id="switch-follow-server-<id>"`,
  replacing the one-shot `btn-all-tools-<id>` button) and the description
  "Every tool it publishes, including ones it adds later." For an
  environment a second line adds "Includes the session and file tools every
  environment has." The switch is ON exactly when the row is attached with
  `tool_names: null`; otherwise OFF. **Flipping it never saves, in either
  direction; Save does.** ON: every box
  (`server-tool-<serverId>-<tool>`) shows ticked and disabled, and the
  button reads **Save** (`btn-save-tools-<id>`) and stores
  `tool_names: null`. OFF: the boxes are editable and keep the ticks they
  had (the whole manifest when coming from a following attachment or an
  unattached row, the stored list otherwise); **Save N tools** stores
  exactly the ticked names and is disabled at zero (detach instead).
  While the switch is OFF on an attachment that currently follows the
  server, an inline note (`server-freeze-note-<id>`) shows above Save:
  "Saving fixes this list: tools the server adds later will not be
  included." Cancel closes the checklist.
- An attachment with `tool_names: null` also carries a small **Follows
  server** badge (`server-follows-badge-<id>`) beside the name on the
  collapsed row; the status line stays.
- **The built-in tools server (decision 2026-10-21) is never
  attached "following the manifest".** **Attach** saves the explicit list of
  the tools that exist now (the row reads "Built-in · N of N tools", never
  "All tools — follows the server's manifest"); its checklist has no **Follow the
  server** switch and shows a note (`server-explicit-note-<id>`): "Attaching
  selects the tools that exist now. A built-in tool added later appears
  unticked until you tick it."
- Every change is saved at once and the panel re-reads both lists; the
  table's Servers count refreshes, the panel stays open. A refusal (e.g.
  the API's 422 for a tool no longer in the manifest) shows inline under
  the list. The footer reads "N attached" and a **Done** button closes the
  panel.

**Users column** — after Automations:
`PersonaListItem.connected_user_count` in the same unit-bearing form (`"3 users"` / `"1 user"` / `"no users"`,
`data-agent-id="persona-users-<id>"`). Read-only here — connections are
made from each user's row on the Users page (see "Admin Users Page"
below).

**Enabled, and no private personas.**
- The "Edit" `InlinePanel`'s `PersonaEditForm` carries an **Enabled**
  toggle (the shared `Toggle`, id `form-persona-enabled-<id>`, label
  "Enabled — offered to connected users and routable"), saved as
  `enabled` in the PATCH. A disabled persona shows a muted **Disabled**
  pill beside its name (`data-testid="persona-disabled-<id>"`) and drops
  out of every employee picker, routing choice set and access check.
- Every persona listed is admin-authored, and every row's kebab offers
  the same items (Edit, Models, Attach skills, Servers & tools, …). There
  is no group notion anywhere on the page. Employee-owned "My skills" personas, and with them the "Show private
  personas" checkbox, the Owner column, the Private pill and the
  private-persona kebab and Edit-panel special cases.
- An employee's personal skills live on the persona they were taught on,
  but they are never shown to the admin: not in the persona's skills, not in its skill count, not in the
  Skills library. Deleting a persona deletes the personal skills taught on
  it.

**Prompt field** — both the `/admin/personas/new` create
form and the "Edit" `InlinePanel`'s `PersonaEditForm` carry a **Prompt**
textarea (`PersonaPromptField`, the shared `Textarea` primitive, 4 rows,
under Description), with the helper line *"Tone, how this persona
introduces itself, and house rules. Task instructions belong to
skills."* — the persona prompt opens the persona's system prompt, ahead
of its skills' own instructions (`ARCHITECTURE.md` §The Subagents), so
the help text steers admins away from putting task instructions here.
Empty is fine (the default framing is used). In the Edit panel it counts
toward `dirty` like every other field (Escape stops closing the panel
once it's edited).

**Deviation from the original design:** the original design's table-only list has no home
for a read-only attachment list with hover-to-detach — dropping it would
be a real regression, so:
- The **attach/detach capability lives entirely in the Attach panels**:
  an already-attached row (in either `AttachSkillsPanel` or
  `AttachAutomationsPanel`) shows a working **Detach** button in place
  of a static "already attached"/"used by" marker — these two panels
  are the only surface for managing a persona's skill/automation
  attachments. Detaching does not close the panel; a subsequent attach/
  detach reloads the main table's row counts via the same `load()`.
- **"also in"/"used by" facts are shown in both directions** —
  `AttachableRowBody`'s `statusLine()` renders `other_personas`
  (`PersonaAttachableSkill`, computed server-side regardless of the
  current persona's own attachment state): "also in X" once attached to
  this persona too, "used by X" when not — one field, no second
  endpoint.

**Create semantics** (decided in `backend/services/personas.py`, restated
here for the UI's sake): creating a persona creates a shared persona row —
there is no backing group. Skills/automations are attached **after** creation,
from the shared library — the create form has no skill picker. The
create form's helper line reads *"Skills and automations are attached
after creation, from the shared library. Nobody can talk to this persona
until you connect users to it on the Users page."* (it used
to point at granting a role on the Access page).

**Name uniqueness — the 409 shown inline, never a dialog.**
`personas.name` is case-insensitively AND whitespace-insensitively unique
(`ARCHITECTURE.md`'s "Name uniqueness" note under `personas Table`). Both
surfaces that submit a `name` — the "Edit" `InlinePanel`'s
`PersonaEditForm` and the `/admin/personas/new` create route — already
had a generic `catch (e) { setError(e instanceof Error ? e.message :
"...") }` from before the 409 handling; both now special-case `e instanceof
ApiError && e.status === 409` (the same pattern as `UserNewPageInner`/
`DeleteUserModal`/`AuthSourcesChange`, an earlier precedent) so the 409's own
message — naming the colliding persona — renders directly under the
form's fields, in the SAME `<p>` slot the existing blank-name/
missing-model validation errors already use. **Reads `e.detail`, not
`e.message`** — `ApiError.message` is that class's own
`` `API error ${status}: ${detail}` `` wrapper (`packages/api-client/src/
types.ts`), so reading it here rendered `"API error 409: A persona named
'Finance' already exists."` instead of the service's own clean sentence;
`e.detail` is the raw `{detail}` body FastAPI sent. No `ConfirmModal`, no
separate error surface: the panel/page stays open, nothing is cleared,
and the admin corrects the name and resubmits.

**Accessible announcement + focus.** The error `<p>` now
carries `role="alert"` (screen-reader announcement on mount, matching
`WorkflowsPageInner`'s existing precedent for an inline error) and is
focused (`tabIndex={-1}` + a `ref`-driven `.focus()` in a `useEffect`
keyed on the error) the moment it appears — a failed save/create
previously left focus on `<body>` with no announcement, so a keyboard or
screen-reader user had to hunt for what went wrong; now their focus ring
and the announcement both land on the message immediately.

**Deviation from the original design, settled here (
unchanged):** the original design draws an "Upload an icon" affordance. Nothing in
this change's backend accepts an image upload — `PersonaCreate.icon_url` is
a plain URL string (mirrors `skill_groups.persona_icon_url`'s existing
shape). The create form uses a real, working "Icon URL" text input
instead of a non-functional upload button; `PersonaAvatar` falls back to
two-letter initials (hashed onto a small fixed palette of existing brand
tokens — `--color-warm-authority`/`--color-info`/`--color-debug`/
`--color-success`/`--color-attention` — never a raw hex, never an
arbitrary generated hue the way the audit log's person-`UserAvatar` does)
whenever no icon URL is set.

**Resolved read-only/read-write classification** (`ClassificationBadge`,
unchanged) — shown per row inside `AttachSkillsPanel`, coarser
than the skill editor's own per-TOOL `SkillMutatingBadge`/
`declarationTools.ts:resolveClassification`. The persona-level value is
resolved server-side, fail-safe, across every one of a skill's declared
tools: `read-only` only when EVERY tool resolves `mutating=False`;
`read/write` if any tool resolves `True` **or stays unclassified**
(`null` after live `infer_mutating`) — the same "not False ⇒ treat as
mutating" posture as the automation autonomy ceiling gate and dispatch's
own retry-policy check.

**Attach skills panel:** search-by-skill-**or**-tool-name (client-side
substring filter over `display_name` and `tool_names`), a checkbox-style
multi-select (an already-attached row shows Detach instead of a
checkbox — see the deviation above), a running "N selected" count, and
"Attach N skill(s)" that calls `attachSkillToPersona` once per selected id
(attach is idempotent server-side, so this is safe to re-run) and closes
the panel on success.

**Nav:** `Personas` is the Workforce group's first item (before
Automations), using lucide's `Sparkle` icon — the closest match to the
design's four-point-star glyph.

**`useAgentNavigateReload`:** wired on `/admin/personas`
(`PersonasPageInner.tsx`), so an assistant `create_persona` call
(which navigates here on success) refreshes the list even when the
admin was already on the page.

-----

### Admin Portal — Tools section (decision 2026-10-20)

One sidebar item, "Tools" (Server icon, `data-agent-id="nav-tools"`, `activePrefix` `/admin/tools`), in the Access group replaces the former separate "MCP Servers" and "Environments" items. The section is a `SectionTabs` strip (`apps/admin/app/admin/tools/layout.tsx`): **MCP servers** (`/admin/tools/mcp-servers`, everything under it) | **Environments** (`/admin/tools/environments`, everything under it, including the Running sandboxes page, which has no tab of its own). Each tab is a real route; each list page's `PageHeader` is titled after its tab ("MCP servers", "Environments"), as in the other tabbed sections. The third tab, **Built-in** (`/admin/tools/built-in`), is one entry in that layout's `TABS`. The admin API follows the same prefix: `/api/admin/tools/{mcp-servers,local-mcp-servers,api-wrappers,environments}`; the old paths 404 (no alias). The Studio Assistant's `navigate` page `mcp_servers` opens the MCP servers tab.

#### Built-in tab (decision 2026-10-20)

`/admin/tools/built-in` (`BuiltinToolsPageInner.tsx`, `_components/BuiltinToolCard.tsx`). `PageHeader` "Built-in tools" with the line **"Tools that ship with the product and run inside it, with no server to connect. Attach to a persona to make it available."** and, pinned right, an **Enabled/Disabled** pill with a **Disable/Enable** button (the built-in server is enabled by default and attached to no persona; a disabled one shows "The built-in tools are disabled: no persona is offered them until they are enabled again."). One bordered card per tool: the tool name (mono), a **Read-only** pill, **"Used by N personas"** (or "Used by no personas"), its description and one number field per setting. `download_file` has **Maximum file size (MB)** (1-64, default 25; helper text and the inline error "Enter a whole number from 1 to 64." come from the backend's settings schema, and **Save** stays disabled until the value is valid and changed; a refusal from the server shows below the button and keeps the typed value). A line under the header reads "An answer can carry at most 64 MB of files in total." There is no create, edit or delete: the server is defined in code. Personas attach it from their Servers & tools panel like any server (a "Built-in" pill on its row); the MCP servers tab does **not** list it, so this tab is its only page. **Input schema:** each tool card, the always-on ones included, has a collapsed "Input schema" disclosure. It is a button with `aria-expanded` and `aria-controls` that shows the tool's JSON input schema, the one the model sees, read-only and pretty-printed in a monospace block. The attachable tools' schemas come from the server's synthesised manifest (the same read as View tools), with a loading line, an error line, and "This tool is not in the server's manifest, so it has no input schema here." when a tool is missing. The always-on `read_more` card shows its schema from the Built-in response itself (`AlwaysOnToolResponse.input_schema`, the `READ_MORE_SCHEMA` the model is given), since it is not in the manifest. Studio Assistant: `navigate` page `builtin_tools`, `list_builtin_tools`, `update_builtin_tool_settings` (confirm-gated). **Always-on section:** below the tool cards, a muted "Always on" label and one card per always-on tool (`AlwaysOnToolCard.tsx`) — today `read_more`: the tool name (mono), an "Always on" pill, the line "Always on — offered automatically when a tool result was cut" and its description. No settings, no Save, no persona count: it is not attachable, not in a persona's Servers & tools panel and not in a security profile (it only re-reads a result the answer already received).

#### MCP servers tab

The admin surface for native MCP servers, local processes, and API
wrappers, built from `PageHeader`/`FilterRow`/`DataTable`/
`RowMenu`/`InlinePanel` primitives — one table for native, wrapper and local
servers, a Kind `SegmentedControl` filter, a search box. Environments and the
built-in server are not listed here; they have their own tabs.

**Routes:**
- `/admin/tools/mcp-servers` — a single `DataTable` (Server/Kind/Auth/Status/
  Manifest columns + a trailing kebab `RowMenu`, items kind-dependent),
  deep-linked via `?server=<id>` (written by `NativeServerForm`'s/
  `LocalServerForm`'s create-success redirects, and by the skill editor's
  "View in API Wrapper ↗" link) — scrolls the row into view; for a
  wrapper-kind row it also auto-opens "Edit wrapper" (the operations
  list's new home), and for a native row it opens the Edit panel, so a
  server just registered lands on its Authentication section. A local row only gets its row-menu trigger focused.
- `/admin/tools/mcp-servers/new` — the "Add server" route (see below).
- `/admin/tools/mcp-servers/local/[id]/edit` — the local-server edit route (see
  below).

**Dialog → replacement table:**

| Was (dialog / embedded view) | Now |
|---|---|
| `AddServerModal` + `AddServerKindPicker` (pick a kind, then the whole detail pane swapped to a kind-specific create view) | Route page `/admin/tools/mcp-servers/new` — `McpServerNewPageInner.tsx`, with a `PageHeader` and a `StickySaveBar` in `mode="create"` with `onSave`/`onCancel` both omitted — a note-only bar ("Nothing is created until you press Register."): this route's three genuinely different submit shapes mean there is no ONE page-level action for a shared button to trigger. Per the original design: the three kind cards (Native MCP/Local/API Wrapper) stay visible above the form instead of disappearing once picked, so the choice is still legible. Native's fields (`NativeServerForm`: Name and Base URL only — authentication is not chosen at create time) render beside an "After you register" card, whose last item says authentication is set up next, on the server's Edit panel (a deliberate deviation from the original design, whose last item reads "Auth stays changeable"); Local (`LocalServerForm`) and API Wrapper (`WrapperCreateView`, its own two-step OpenAPI/manual picker, reused with `embedded` — see below) render their own larger field sets below the cards. |
| `EditServerModal` (native) | `NativeEditPanel`, a guarded inline editor under the row (kebab → "Edit"): Name and Base URL only (the auth secrets used to be editable here as well, in a second place with a second Save; they are not any more). A separate "Authentication" sub-card (`AuthConfigSection` — Type select + its own "Save Auth" button) renders inside the same `InlinePanel`'s children, per the original design, and is the one place a server's auth is set. |
| `SwitchAuthTypeModal` | Kept as-is — an unchanged `ConfirmModal`, reached from inside `AuthConfigSection` when Type leaves OAuth; destructive (deletes existing employee OAuth connections). |
| `OperationTestModal` | `OperationTestPanel` (plain content, no `ConfirmModal` wrapper) — two callers: the per-operation "Test" button inside `OperationEditor.tsx` (an `InlinePanel` in place, while actively editing a wrapper's operations) and the MCP Servers table's row-level "Test operation" kebab action on a wrapper row, via `WrapperOperationTestPanel` (adds an operation `<select>`, defaulting to the first enabled operation). |
| `RefreshSpecDiffModal` | `RefreshSpecDiffPanel` (plain content, same body: fetch a diff, preview added/removed/changed operations, Apply/Cancel), an `InlinePanel` under a wrapper row (kebab → "Refresh spec"). |
| `EditLocalServerModal` | Route page `/admin/tools/mcp-servers/local/[id]/edit` — `LocalServerEditPageInner.tsx`. Fields/labels match the modal, except the name (the one field is labelled "Name" — the display name, unique across every tool source; the read-only slug line is gone) (Name, Command, Args (one per line), Environment Variables (JSON object), Declared Manifest (JSON object), `DiscoveredToolsSection`, Enabled), plus a `StickySaveBar` (Save disabled until dirty). |
| Native/unknown-kind delete (previously a bare, unconfirmed call — no dialog at all) | `DeleteMcpServerModal`, a real `ConfirmModal` (kebab → "Delete", danger). Local delete stays `RemoveLocalServerModal`; wrapper rows carry no delete action, per the original design. |
| Two bare `window.confirm(...)` calls (an AI-discovery replace guard in `AiAssistantBlock.tsx`, an AI-draft replace guard in `OperationEditor.tsx`) | Both now a `ConfirmModal` (`variant="danger"`) — confirmations stay modal, nothing typed to lose. |

> **Local kind parked (decision 2026-12-10).** While `LOCAL_MCP_SERVERS_PARKED` is set (the desktop app that runs local servers is parked), "Add a server" shows only the Native MCP and API Wrapper cards and its description drops "local process"; the server list's Local filter shows only while a local server exists. Studio reads this from `GET /api/admin/system/features` (`useAdminFeatures`), and treats "not loaded yet" as not offered, so the card never flashes in.

Only ONE row's panel is open at a time (`activePanel`), the same
single-expanded-row convention as `PersonasPageInner`.

**Deviation from the original design:** "Refresh spec" is offered on every wrapper
row's kebab regardless of whether it has a `spec_url` configured —
checking that up front would mean pre-fetching every wrapper just to
build the row menu. The panel itself says so and offers nothing further
("This wrapper has no spec URL configured — nothing to refresh from.")
rather than hiding the menu item conditionally.

**Persona count:** a server attached by at
least one shared persona shows "Attached to N persona(s)" under its base
URL in the Server cell (`McpServerResponse.persona_count`,
`data-agent-id="mcp-server-persona-count-<id>"`); nothing when none.

**Manifest column formatting:** `local`-kind rows show "—" (no manifest
concept); a `justRefreshedIds` set (cleared after 5s) shows "Refreshed
just now" (a `success` `Pill`) immediately after a manual "Refresh
Manifest"; otherwise `manifest_refreshed_at` renders as "Today HH:MM" /
"Yesterday" / "N days ago" / a locale date, or "Never" when null. A
native row whose manifest has been fetched leads with its tool count
(`McpServerResponse.tool_count`): "12 tools · Today 09:14", "1 tool"
in the singular; wrapper and local rows, and a native row
never fetched, are unchanged.

**Row menu:** native: Edit, View tools, Refresh Manifest, Test Connection, then a separator, Disable / Enable and a red Delete. Local: Edit, View tools, a separator, Disable / Enable and a red Remove. Wrapper: Edit wrapper, View tools, Test operation, Refresh spec, then a separator and Disable / Enable (wrappers have no Delete). See "Enable and Disable in a tools list's row menu".

**"View tools" panel:** every kind's row menu has "View
tools", opening `McpServerToolsPanel` in the same `InlinePanel` slot as
the other row panels (one open at a time).
- *Header:* the tool count; for a native row also "Last refreshed …"
  and a "Refresh Manifest" button that runs the page's own refresh (so
  the Manifest column, the "Refreshed just now" pill and the
  removed-tools warning below behave as from the row menu) and then
  reloads the list. A refresh failure shows inline in the panel.
- *One row per tool* (`McpServerToolRow`): the name in monospace, the
  description, a `Pill` — "Read-only" (`success`), "Mutating" (`warn`),
  "Unclassified" (`muted`), the tones the skill editor uses for the same
  classification — and "Used by": each shared skill declaring the tool,
  linked to `/admin/automations/skills?skill=<id>`, or "—". Personal
  skills never appear. "Used by" also
  names each **shared persona attaching the tool** (`ToolOut.attached_by`
  — the whole server, or this tool by name), linked to
  `/admin/personas?persona=<id>`, under its own "personas" label
  (`data-testid="tool-attached-by-<tool>"`); when a tool has both, the
  skills carry a "skills" label and the personas follow after "·
  personas". "—" only when neither. A disclosure button (`aria-expanded`, closed by
  default) shows the tool's input schema as formatted JSON, or "No input
  schema".
- *"View raw JSON"* (`McpServerRawManifest`): a disclosure below the
  list, closed by default. Opening it fetches
  `GET /api/admin/tools/mcp-servers/{id}/manifest` (not before, again on each
  open, and — while it is open — again whenever the row's
  `manifest_refreshed_at` changes, so it never shows a manifest a
  refresh has replaced) and shows the manifest pretty-printed in a scrollable
  monospace block with a "Copy" button; it has its own loading and
  error-with-Retry states and says "No manifest stored" for null.
- *States:* loading; a load error with "Retry"; "No manifest yet." with
  the Refresh Manifest button — only when the row says never fetched
  (`tool_count` null) AND the loaded list is empty, so tools the panel
  has loaded are never hidden behind a stale row; a manifest with no
  tools — "This server publishes no tools."
- *Staying in step with the row:* the panel reloads its list whenever
  the row's `manifest_refreshed_at` or `tool_count` changes (a Refresh
  Manifest from the row menu while the panel is open), keeping the
  current list on screen while it reloads; the header count is always
  the loaded list's length. After its own Refresh button the panel
  reloads whether the refresh call succeeded or failed.
- *Disclosures:* both disclosure buttons carry `aria-expanded`;
  `aria-controls` is set only while the controlled region is open (it is
  unmounted when closed).

**Removed-tools warning:** when a manual "Refresh Manifest"
drops tools that a shared skill declares or a security profile names
(`ManifestRefreshResult.removed_tools_in_use`), an inline `role="status"`
block in the attention tokens (`RemovedToolsInUseWarning`) appears under
that row, above any open panel: "The refresh removed N tool(s) that
are still in use", then one line per tool naming the skills and the
profiles (with each entry's effect) that use it, and a "Dismiss" button.
It stays until dismissed or until that server's next refresh; it is never
a modal, and the refresh itself is not blocked.

**Auth column:** renders a human label from
`McpServerResponse.auth_type`, a closed set (see
[ARCHITECTURE.md — `mcp_servers`](ARCHITECTURE.md#mcp_servers-configuration)): `oauth`
→ "OAuth 2.0", `static_api_key` → "API Key", `none` or NULL → "—". Any
other string would show as the raw value rather than be hidden.

**Static API Key's credential fields (order and visibility):** `AuthConfigSection`'s Static API Key branch, each field
with its own help text that updates live as the admin changes the
selection (see
[ARCHITECTURE.md — Static Credential Auth](ARCHITECTURE.md#static-credential-auth)
for the full design), in this order: a **Scope** select ("Shared — one
key for everyone" / "Per-user — each employee enters their own"); the
**Static API Key** itself — rendered only when Scope is Shared (masked
behind "Change" when a key is stored, an input otherwise; switching back
from Per-user shows it again), since under Per-user it is not the
credential employees use — the Per-user help text says a shared key
stored earlier is removed when Per-user is saved, and that the admin
refreshes such a server by storing their own credential in Test
Connection and then pressing Refresh Manifest; a **Header Scheme** select ("Bearer" / "Basic" / "Custom
header — verbatim, under the header name below"); and — shown only when
Header Scheme is "Custom header" — a **Header Name** text field (blank
falls back to `Authorization` on save). Save sends `static_api_key` only
when one was typed and Scope is Shared. None of these fields render for
`oauth`/`none`.

**The OAuth branch (`OAuthSettingsFields`).** The
whole Authentication card — the static-key half and the OAuth half — is
built on the shared admin primitives (`Field`, `Input`, `Select`,
`PasswordInput`, `Btn` in `app/admin/_components/`); `Field` gained a
`labelAccessory` (the tag beside a label), a `helperId` (the helper line is
the control's `aria-describedby` while no error shows) and `labelFor={null}`
(a masked secret is a `role="group"` named by its label, with its "Change"
button inside). Every OAuth field is **optional**, each with helper text:
Authorize URL and Token URL — "Optional. Leave empty to discover from the
server."; Client ID — "Optional. Leave Client ID empty to register CollHive
automatically, if the server supports it."; Client Secret — optional with an
automatically registered client or a public client the server allows with
PKCE; Scopes — "Optional. Left empty when the server is discovered, CollHive
uses the scopes it publishes; clearing them later stores none." (with the
per-IdP scope-doc links). Save sends an empty field as `""` (and empty
Scopes as `[]`), never `null`. Per field: an empty or cleared **URL** or
**Client ID** is discovered (the Client ID registered) on save; cleared
**Scopes** on a fully configured server are stored as none — discovery runs
only when a URL or the Client ID is empty, and only then fills empty scopes.
An unchanged value is sent back as it is and keeps its provenance.

- **Discovered values for review.** Above the fields, `OAuthProvenance`
  (a read-only `<section aria-label="Discovered OAuth settings">`, a small
  definition list) says where the settings came from — "Discovered from
  {issuer} · {when}" (`oauth_issuer`, `oauth_discovered_at`), or "Entered
  manually — nothing was discovered" — whether PKCE is used, and the
  token-endpoint auth method in words (client secret in the body / as HTTP
  Basic / public client — no secret). Each field whose stored value discovery
  supplied (`oauth_discovered_fields`) carries a small "Discovered" tag
  beside its label (an automatically registered Client ID: "Registered
  automatically") — hidden on a field the admin has edited, until a save.
- **After a save** (and after a Re-discover) the fields show what the server
  stored — the discovered endpoints, the registered client, the scopes — so
  the next save sends those back rather than blanks.
- **Re-discover** (`OAuthRediscover`), under the review block, shown only
  for a server with discovered settings (otherwise a one-line hint: clear
  the authorize and token URLs and save). It calls
  `POST /api/admin/tools/mcp-servers/{id}/rediscover-oauth` and shows the outcome
  **inline, no modal**: each changed value as "{field}: old → new" (or
  "Nothing changed"), "A new client was registered automatically" when the
  issuer moved under a registered client, and — when the server deleted the
  tokens — that every connected employee was signed out. Its button's
  description (`aria-describedby`) is the sign-out warning. While the OAuth
  fields hold unsaved edits the button is **disabled**, described "Save or
  discard your changes first", so it never silently replaces typed values.
  A refusal shows in a `role="alert"` block; `oauth_issuer_changed` adds
  what to do: nothing was changed — enter the Client ID **and the Client
  Secret** issued by the new authorization server (the stored secret is not
  carried over), or clear the Client ID and save to register there.
- **Sign-out warning.** Whenever the form's Authorize URL, Token URL or
  Client ID differs from the saved value — a clear included, since a clear
  re-runs discovery, which can move the issuer (on a hand-configured server
  it always sets one) — or its Scopes differ as a **set** (a reordering is
  no change, as on the server), a warning under the fields says that
  changing the scopes, issuer, token URL or client signs out every employee
  connected to the server — the server deletes their tokens (one rule for a
  save and a Re-discover).
- **Refusals by field.** A refused save carries a structured
  `McpOAuthRefusal {code, field, message}` (ARCHITECTURE.md); the form maps
  on `field` (and `code`), never on the English text, and renders the
  message as that field's `Field` error (the control `aria-invalid`, its
  `aria-describedby` naming the error): discovery and internal-address
  refusals under Authorize URL, https under the URL it names, no
  self-registration and the issuer change under Client ID, a missing secret
  under Client Secret (describing the masked group when the secret is
  stored). On `oauth_issuer_changed` the masked secret is replaced by an
  empty secret input and the error says to re-enter the secret too. A
  refusal with no field, or a plain-string one, stays the general error
  above the form. The redirect URI's copy button is named "Copy redirect
  URI". Every server's auth, static or OAuth, is configured
through `AuthConfigSection` right after creation: the create form has no
auth field, and registering opens the new server's Edit panel.

**Test Connection's "use my credential" affordance:** for a
`credential_scope=per_user` server with no shared key configured, an
admin's own Refresh Manifest/Test Connection has no employee identity to
act as either, so it resolves as the CALLING ADMIN instead — that
admin's own per-user credential, read the same way an employee's would
be (see [ARCHITECTURE.md — Static Credential Auth](ARCHITECTURE.md#static-credential-auth)).
The "Test Connection" `InlinePanel` (kebab → "Test Connection") renders
`OwnAdminCredentialInline` next to `TestResultBadge`, driven entirely by
the last `McpTestResult`: `needs_admin_credential=true` (nothing usable
stored yet) shows the same `CredentialForm` from `@collhive/chat-ui`
inline — one field for Bearer/Custom header, Username + Password for
Basic — submitting calls the SAME `PUT /api/me/tokens/{id}` the employee
integrations panel uses (`client.setMyCredential`, no separate
admin-only endpoint — an admin is just a user) and re-runs Test
Connection on success. Once `reachable` is true, the panel instead shows
"Replace / Remove my credential" — Replace reopens the same form, Remove
calls `client.disconnectMyToken` then re-tests. A shared key configured,
or no test run yet, renders neither.

**"Connect your account" for an OAuth server:** an admin's
Refresh Manifest and Test Connection on an OAuth server run as that
admin's own OAuth token (see [ARCHITECTURE.md — Static Credential Auth](ARCHITECTURE.md#static-credential-auth)).
With none, the page renders `OwnAdminOAuthConnect` — a plain inline
`role="status"` block, no dialog, no typed input: "{server} uses OAuth.
Connect your account to load its tools." with a primary "Connect your
account" button. Where it appears: under the row after a Refresh Manifest
(row menu or the View tools panel's Refresh) was refused with
`code: "needs_admin_oauth_connect"`, with a Dismiss button, until a refresh
succeeds; and inside the Test Connection panel, under `TestResultBadge`,
when the result carries `needs_admin_oauth_connect`. Saving
Authentication as OAuth on a server that has never had a manifest runs
the refresh at once, so a server just registered and set to OAuth shows
the prompt (or its tools, when the admin is already connected). The
button opens a popup — blank in the click so a popup blocker lets it
through, then pointed at the authorize URL from
`POST /api/admin/tools/mcp-servers/{id}/connect-my-account` — the same consent
flow employees go through in chat. When the callback page reports success
(a `collhive-oauth-callback` message from the callback's own origin, for
this server, carrying a one-time claim handle) the page claims it as the
signed-in admin and retries whichever action asked: the
refresh or the test. A popup closed first, a failed consent, or a success
message without a handle keeps the prompt with "The connection was not
completed. Try again."; a refused claim keeps it with the server's own
message ("This connection could not be finished: it was already used, it
expired, or it was started from another account. Start the connection
again."); a blocked popup says to
allow popups for the admin's origin; a retry that fails after connecting
shows its error in the prompt. The prompt also appears when the admin's
stored token is refused by the server (revoked). Each prompt opens its own
popup window, and only an http(s) authorize URL is loaded into it.

**The consent's own pages.** A completed MCP OAuth consent
lands on the backend's done page (`/api/oauth/mcp/{id}/done`), plain
sans-serif text, no chrome. In a popup (web chat, admin) it reads "Signed
in. Returning to CollHive…" and closes itself after half a second; the
desktop app closes its window at once. Anywhere else — a tab nobody
opened, e.g. a forwarded link — it reads "This sign-in wasn't started from
this browser's CollHive window. Nothing was connected. Close this tab." and,
muted below it, "If you were connecting from the CollHive desktop app and it
asks you to connect again, update the app and try again." (that tab also
loses the claim handle from its address bar at once). In
chat, a claim the server refuses (or a consent window that returned no
claim handle) leaves the paused turn's inline Connect button in place with
"Couldn't finish connecting to {server}. {reason}" — never the "cancelled"
decline line, and the server is not marked declined. The callback's error
page is unchanged ("Could not complete connection: …").

**API key authentication on the wrapper forms.** The manual wrapper form's "Auth type" offers *No auth*, *OAuth 2.0* and *API key*; the OpenAPI import form offers the same after discovery. Choosing *API key* shows "Whose key" (*Shared — one key for everyone* / *Per employee — each enters their own*) and, for a shared key, the write-only "API key" field the MCP server form uses (a masked value with a *Change* button once one is stored; the key is never read back and is sent only when typed). A line under the fields says where the key goes: the header's `{token}` placeholder for HTTP, the named environment variable for a command (the import form asks for the header name and value template, default `Authorization` / `Bearer {token}`). Per employee shows no key field; each employee is asked for their own key in chat, as for an MCP server. A save refused because the template has no place for the key shows the server's sentence under the form. Changing a wrapper's auth type or whose key it is, when employees have saved keys or connections for it, shows an inline warning before saving ("removes the keys employees have saved"). A key wrapper whose token injection has no place for the key (saved before key auth existed) opens with a "Needs attention" note. The admin Test of a per-employee or keyless wrapper shows a sentence saying where to store the key, not a raw error. A wrapper that uses a shared key but has none is named: the edit form opens with a "Needs a key" note, and its row in the MCP servers list shows a "Needs a key" pill under "API Key" in the Auth column.

**`WrapperCreateView`'s `embedded` prop:** when the API Wrapper kind
card is picked on `/admin/tools/mcp-servers/new`, `WrapperCreateView` renders
without its own picker-step top "‹ Cancel  API Wrapper" bar — the
route's own kind cards already carry that exact affordance. The two
deeper steps (OpenAPI import / manual definition) keep their own
"‹ Back" bar regardless.

**Focus management for the three async wrapper panels** (Edit wrapper/
Test operation/Refresh spec): `contentReady={!wrapperLoading}` skips
`InlinePanel`'s initial-focus step while the panel's content is still a
loading spinner, re-running it once real content exists; `key={activePanel.kind}`
on each of the three ensures switching from one panel kind to another
on the same row remounts rather than reuses the component instance.

**`useAgentNavigateReload`:** wired on `/admin/tools/mcp-servers`
(`McpServersPageInner.tsx`), so `create_mcp_server`'s
`on_success_ui.navigate` (which always targets `/admin/tools/mcp-servers`,
never the new `/new` or `/local/[id]/edit` routes) refreshes the list
even when the admin was already on the page.

-----

### Admin Portal — Tools, Environments tab (first half; a tab of the Tools section)

Execution environments (ARCHITECTURE §Execution Environments) are defined here, and run in chat.

**Navigation (decision 2026-10-20):** there is no inner tab strip; Running sandboxes (`/admin/tools/environments/sandboxes`) opens from a secondary "Running sandboxes" button in the Environments list header, and from the muted "N running" note on a row, which is a link to it. The sandboxes page has a "‹ Back to Environments" link above its header; the outer Tools "Environments" tab stays current on it. (first made these two tabs.)

**Running sandboxes** (`/admin/tools/environments/sandboxes`):
- **Table:** a `DataTable` of live sessions with these columns:
  - Environment;
  - User (name, muted email);
  - Used by ("Conversation" | "Automation run", never the content);
  - Status ("Running" | "Starting");
  - Started;
  - Last used;
  - Ends: the earlier of the idle and lifetime expiries, "in 12 minutes" or "any moment", with the limit that applies explained beside it;
  - **Stop**, whose accessible name names the environment, the user and the start time.
- **View:** each running row has a **View** link (a real anchor styled as a button, so it opens in a new tab) next to Stop (accessible name: the environment, the user and the start time), and its environment name links to the same page (the Environments list and the environment edit page are reached from the View page's Overview).
- **Recently ended**: a second `DataTable` under the running one, headed "Recently ended" with "Sandboxes that ended in the last 7 days. Older ones keep their page; nothing is deleted.". Columns: Environment (link to the View page), User, Used by, Started, Ended, Why (the end reason in plain words, e.g. "It was idle for too long", "An administrator stopped it"), and a **View** link. Newest first, 25 per page with the table's "1–25 of N" footer. Empty: "No sandbox has ended in the last 7 days.". If rows age out while a later page is open, the table moves back to the last page. It is read like the running list (every 10 s, one read at a time, backing off on errors) and one extra time after a Stop. If the route is missing on an older server the section is simply not shown.
- **Restart background processes** (only on a row whose sandbox has daemons, `has_daemons`, decided by the image the session started on): a secondary button next to View and Stop, accessible name "Restart background processes of the <environment> of <user>, started <time>". A plain `ConfirmModal` (no typed input): "Restart this sandbox's background processes? They stop and start again, so what they held in memory (sign-ins, open pages) is lost and the next call says so. The sandbox, its files and any command running stay." naming the environment, the user and when it started; the server's sentence stays inline when it refuses (the sandbox ended, or has none).
- **Stop:** a plain `ConfirmModal` (no typed input) naming the environment, the user and when it started: "Stop this sandbox? Everything in it is erased; the next call starts a new one.". A server error stays inline in the open modal, and a 404 counts as stopped.
- **Refresh:** every 10 s, one read at a time (the next is scheduled after the previous finishes; a refresh during a read queues exactly one follow-up). It backs off on errors to 60 s, keeping the last good rows. It stops when the route is unavailable, saying "Running sandboxes are not available on this server.".
- **Empty state:** "No sandboxes are running.", shown only after a successful load. A failed first load shows its error instead.

**Activity** (`/admin/activity`, admin only). A nav item right under **Overview** in the ungrouped top group (lucide `Activity`, `data-agent-id="nav-activity"`; Overview stays active only on `/admin` itself). The Studio Assistant can navigate to it (`AdminPage.ACTIVITY`). It renders `GET /api/admin/platform/activity` and is **view only** (no Stop or any other action on a turn), **live only**, and **plain**: numbers and durations, no thresholds, no warning colours. It never shows a conversation title or any content - a conversation is its short id.
- **Totals strip:** connections in use / `max_connections`; turns running, queued and paused; model calls and tool calls in flight; the oldest queued wait.
- **Attribution notice:** when connections cannot be matched to processes (`attribution.available` false - `no_application_names`, or `backend_pids_unmatched` behind a connection pooler) one muted line says so, as information, not an error; per-connection process and each turn's connections held then read "—".
- **Turns:** one row per chat turn - user (name, email under it), personas, conversation short id, state with why it waits - queued: "every chat slot is busy" / "the user's running-turns limit" / "no chat runner is running"; paused: "waiting for the user's answer (tool-call limit)" / "waiting for the user's desktop app", "no heartbeat for N s" when the turn is not live, the current step ("model: <name> · 12 s", "tool: <tool> on <server> · 40 s", else "—"), connections held, runner. When the list is cut (`turns_truncated`), "Showing the first N". Empty: "No chat turns are running or queued."
- **Processes:** one card each - role and label, started, last updated, pool (checked out / size, overflow / max overflow), LISTEN (yes / no / —), chat slots (in use / cap or —), its model and tool calls in flight with holder and elapsed time, connections matched.
- **Connections:** a collapsible section, collapsed by default, its count and the per-state counts in the header; one row per backend - pid, process (or "—"), LISTEN marker, state, time in state, wait event, holder (a turn shows its user and conversation short id, or only the user while the turn has no conversation yet).
- **Other holders:** automation runs, requests and system tasks, grouped by kind and label with counts.
- **Durations** use the admin's `runningFor` ("42 s", "3 min", "1 h 5 min").
- **Refresh:** every 10 s (`SANDBOX_POLL_INTERVAL_MS`, through `usePolledRead`, one read at a time with backoff), paused while the tab is hidden; "Updated N s ago" counts from when the browser received the read. A failed later read keeps the last data on screen.

**Sandbox View** (`/admin/tools/environments/sandboxes/{session id}`, admin only, decisions 2026-10-21): a page, not a modal. Above the header a "‹ Back to Running sandboxes" link; the header is the sandbox's name ("Python sandbox") with a one-line description. The sections are `Card`s in this order:
- **This sandbox has ended** (ended only): a notice at the top saying when it ended and why. Appears in place when the sandbox ends while the page is open; Overview, Activity and Files stay (stored records), Resources and Processes are removed.
- **Overview:** a definition grid. Environment (link), Version (the first 12 characters of the definition hash, mono, and a warn pill "Started on an older version of this environment" when the environment's image definition has changed since), Internet access (On/Off), Idle limit and Lifetime limit ("15 minutes"): a running sandbox's own values when the runner reports them, else the environment's current ones, and every field showing those carries the muted label "environment's current setting" (always the case once ended), Status, Started, Last used, Ends (the earlier expiry, same wording and tooltip as the list; "Ended" with the plain-words reason once ended), User (name, muted email), Used by ("Conversation" | "Automation run", never content).
- **Resources** (running only): three meters, each a "used of limit" reading over a thin bar: CPU ("12.5% of 1 CPU"), Memory ("300 MB of 2.0 GB", noting the workspace and /tmp files count in it), Disk ("5.0 MB of 1.0 GB", the /work workspace only). When the runner cannot be asked, an inline note instead ("The sandbox is no longer running on the runner.", "The sandbox runner could not be asked.", "No sandbox runner is configured on this server.", "The sandbox is starting …"), never an error banner; if only the disk cannot be read it says "Disk use could not be read.".
- **Processes** (running only): a `DataTable` Program (mono; the executable's name when it is a system program, otherwise the fixed label "workspace program" — never a script's file name or a name a process gave itself), PID, Running for ("42 s", "3 min", "1 h 5 min"), CPU (average since start), Memory. Note: "Program names only; command lines are never shown.". Empty: "Nothing is running in this sandbox.".
- **Background processes** (running only, and only when the sandbox has daemons; between Resources and Processes): a card with a list, each daemon with its name (mono), a state pill (Ready, Starting, Restarting, Out of restarts, Stopped), "start N · M restarts · last exit code C" and a Show log / Hide log toggle opening the end of its output (monospace, control characters removed by the server, "No output yet."); below, **Restart background processes** (the same plain confirm as on the list; on success the page re-reads). Note: "Processes this sandbox keeps running beside its commands. A force-stop of a running command restarts them; a command that times out leaves them alone. Every admin sees these logs."
- **Activity:** a `DataTable`, newest first: Time, Tool (mono), Duration ("25 ms", "1.3 s"), Result (OK / Error pill). No arguments or results. Cut at 200 ("Showing the latest 200 calls.").
- **Files in and out:** two tables, "In" (File, Size, Time, Brought in by: "Attached to a message" or `import_attachment`) and "Out" (File, Size, Time). Names and sizes only, no link or download.
- **Refresh:** the whole page is one read every 10 s, one at a time (a refresh during a read queues exactly one follow-up), backing off to 60 s on errors and keeping the last good data (a red alert line above the content). Polling pauses while the browser tab is hidden (an immediate read when it is visible again), and an ended sandbox is read for the last time once 2 minutes have passed since it ended. An unknown sandbox, or an id that is not a UUID, shows "This sandbox was not found. It may have been removed." and stops polling; a missing route (older server) says the page is not available on this server.

**The Environments list:** a muted "N running" sits next to the status badges when N > 0.

- **Navigation:** the "Environments" tab of the Tools section (`/admin/tools/environments`, formerly its own sidebar item).
- **List** (`/admin/tools/environments`):
  - header "Tools", with "Sandboxes that run a persona's tools in a container for the length of a conversation. Attach one to a persona like an MCP server." and the inert note;
  - "New environment" at the top right;
  - `DataTable` columns: Environment (the display name links to edit), Base image (mono), Packages ("N packages"), Tools ("N tools", declared only), Status (an Enabled/Disabled pill plus the image and test badges, reasons as tooltips);
  - row menu: Edit, **View tools** (the shared View tools panel, with this environment's synthesised manifest, opened under its own row; closing it returns focus to the row's menu, and deleting the environment closes it), then a separator, **Disable** (**Enable** on a disabled row; see "Enable and Disable in a tools list's row menu") and a red Delete;
  - empty state: "No environments yet. An environment gives a persona tools that run in a sandbox." with a "New environment" action.
- **Create and edit** (`/new`, `/[id]`; one form, a centred column with max width 960). The cards are:
  1. **Environment:** Display name; Base image (mono; "Any registry; the image must be apt-based (Debian or Ubuntu)."); an Enabled toggle;
  2. **Image and test** (edit only; `EnvironmentImageStatusSlot`):
     - **Badges:** an image badge ("No image" / "Image building" / "Image ready" / "Build failed" / "Image out of date") and a test badge ("Untested" / "Tests passed" / "Tests failed" / "Test out of date"). No image, a failed build or test, and an out-of-date badge each carry a muted one-line reason under it (e.g. "The definition changed since the last test."). A status the portal doesn't know shows as its raw value in a muted pill.
     - **Buttons:** **Build** (hammer) and **Test** (play). They work on the saved definition; Test builds first if needed, then starts a sandbox and checks every tool, exec and the file tools. A clicked button follows its job ("Starting build…" → "Build queued…" → "Building…"), disabled and `aria-busy` while its own job is queued or running.
     - **Polling:** the job is re-read every 2 s, one read at a time, including a job already active on page load or queued by a save. While a test runs, the environment is re-read too (never more than one such read in flight), so a build the test starts itself shows up. A failed read shows "Couldn't check the build: …" and backs off (4, 8, 16 s, then every 30 s). A 404 stops with "This environment or job no longer exists.", and the latest job's pill then reads "Gone" (muted). After 40 minutes polling stops with "Stopped checking the build after 40 minutes; it may still be running." and a **Check again** button.
     - **Latest build:** an outcome pill, "Requested … · took …", the error, and a **Show log** toggle opening a bounded, scrollable, focusable mono "Build log" region scrolled to the end. While the build runs: "The log appears when the build finishes.".
     - **Latest test:** a "Test checks" table (Build / Sandbox / Tool / Exec / Files, the name, "✓ Passed" or "✗ Failed", the detail).
     - **History:** "Show history (N builds, M tests)" opens the last 10 builds and tests (requested, outcome, took, error).
     - **Announcements:** separate polite live regions for build and test, each change announced once (a repeated message is spoken again), and nothing on load.
  3. **Packages:** an `OrderedListEditor` ("Package N", "Add package"; empty: "No extra packages: the base image is used as it is."). While Python or Node.js is checked (item 4), the apt prerequisites it adds are listed read-only above the editor, each with its reason ("python3 - added for Python", "nodejs - added for Node.js");
  4. **Python and Node.js** (decisions 2026-10-23), a `Card` after Packages:
     - **Two checkboxes**, "Python" and "Node.js", both off by default. Checking one reveals its section: a muted "Added for Python: python3, python3-venv (apt)." / "Added for Node.js: nodejs, npm, ca-certificates (apt)." line and an `OrderedListEditor` of packages ("pip package N" / "npm package N", "Add pip package" / "Add npm package"; at most 200 each). A box with an empty list is allowed (Python or Node with no extra packages).
     - **Entries:** a name with an optional version: pip `pandas`, `pandas==2.2.3`, `pandas>=2,<3`; npm `lodash`, `lodash@4.17.21`, `@types/node@^20`. A bare name takes the latest version when the image is built. Each entry is checked as the admin types (from the first save): "'x' is not a pip package. Write a name, optionally with a version ... No extras, markers, URLs, paths or spaces." / "... is not an npm package ... No URLs, git, file or path specs, no spaces.", and "'foo-bar' is listed twice." The server's 422 lands under the same row.
     - **Allow install scripts**, a switch shown only while either box is checked, off by default, with the muted note "Off: npm runs no install scripts and pip installs prebuilt wheels only. On: both may run package code while the image is built." Changing any of these rebuilds the image.
     - **Unchecking** a box whose list is not empty opens a `ConfirmModal` "Turn off Python?" / "Turn off Node.js?": "This clears the pip package list (N packages). It takes effect when you save." with Cancel and "Turn off Python". An empty list unchecks without asking. The API refuses a list whose box is off (422), so the form never sends one.
     - **After a build:** the "Image and test" card (item 2) gains an "Installed packages" block under the latest build: "Python packages (N)" and "npm packages (N)", each as `name version` in mono, the packages asked for and their dependencies. Nothing is shown before a succeeded build of the current definition.
     - **A failed install:** the latest build's error names the package and the reason (parsed from pip/npm: "pip: pandas==3.1.0: no matching version (wheels only: install scripts are off)", "npm: lodash@99.0.0: no matching version", "npm: no-such-pkg: not found in the registry"), with the usual Show log toggle for the full log. The image badge stays "Build failed".
     - **The previous image stays in use**: while the current definition's newest build failed, or is queued or running, and an earlier build succeeded, a muted line under the latest build's error says "The previous image is still in use. New sessions start on the last successful build (<when>) until this one succeeds.", above the Show log toggle; "Installed packages" then lists that earlier build's versions. It is not shown when the latest build is the one in use, or when no build ever succeeded (new sessions are then refused until one does).
  5. **Sessions:** Idle timeout / Maximum lifetime (seconds), Maximum instances, **Helpers per user** and **Helper size (bytes)** ("Scripts the model may keep for each user, per persona, in this environment. When full, saving a new one is refused until it replaces or deletes one. Lowering this never deletes: existing helpers are kept, and new saves are refused until the user is under the count." and "The largest one saved helper script may be. Lowering this keeps existing helpers; replacing one that is over the new size fails until it fits."; whole numbers from 1 to 100 and from 1024 to 262144, defaults 20 and 65536; a server refusal lands under its own input), the "Exec tool" toggle, and **Internet access** (see 5a);
  6. **Tools:** an `OrderedListEditor` of tools. Each row has a name input, a summary ("2 parameters · runs blender · 600s timeout · read-only") and a Show/Hide details toggle; new tools open expanded and stored ones start collapsed. The details are:
     - Description;
     - **Parameters:** a builder with no raw JSON. Each row has name, type (string/integer/number/boolean), required, description, "Allowed values (optional)" (one per line), Pattern (strings), Minimum/Maximum (numbers). **Parameters have no Move up/down** (`OrderedListEditor reorderable={false}`): `input_schema` is JSONB, which re-sorts keys, so an order could not be kept. A stored enum the one-per-line editor cannot hold losslessly (a boolean list, a blank value, spaces at either end, a line break) shows read-only as JSON: "Kept exactly as stored: …";
     - **Command:** a token list, "Program" first and then "Argument N", with "Insert parameter:" buttons that insert `{name}` at the caret, never splitting a `{{`/`}}` escape or an existing placeholder (true/false parameters are not offered; when they are the only ones: `true/false parameters go in an "only when" group`). A muted preview reads "Runs without a shell: …", and a group reads `[only when <p> is given|true: <tokens>]`. Renaming a parameter renames its placeholder, including inside groups and in a group's condition.
     - **"Only when…" groups:**
       - Every argument except the program has an "Only when…" button (aria-label "Include argument N of <tool> only when…"). It turns the argument into a dashed-border group fieldset with an "Only when" select ("Choose a parameter…", then "<name> is given" for optional parameters and "<name> is true" for true/false ones; helper "Optional parameters: included when given. True/false ones: when true.").
       - A group holds one or more arguments ("Group K argument M"), with "Add argument to group" and "Make plain arguments".
       - Errors: "Pick the parameter this group depends on.", "'<p>' is required, so this group would always be included: …", `{x} is a true/false parameter: use it as an "only when" condition, never as a value in an argument.`, `An "only when" group needs at least one argument.`, `Use every parameter in an argument or as an "only when" condition: …`. A group's own errors, and the command's errors when a group sits first, are anchored on its "Only when" select.
     - **"Allow values starting with -"** (string parameters; helper "Off: a value like '-rf' is refused, so it can never pass as an option."). A string default or allowed value starting with `-` without it is refused: "Values starting with '-' need 'Allow values starting with -': a default or allowed value here starts with '-'."
     - Timeout, and the Read-only and Destructive flags.
     - **Live view** (checkbox, off by default; decisions 2026-12-25): "Shows the employee the pictures and status lines this tool sends while it runs. The model is not told. It shows what the sandbox writes, so anything running in the same environment can draw into it. Limits are under the environment's settings." A tool that has it adds "live view" to its collapsed summary. The environment's settings carry its two limits, "Live view: pictures per second" (1 to 30, default 10) and "Live view: largest picture (bytes)" (16384 to 2097152, default 524288), after the helper limits; a refused limit shows under its field.
  5a. **Daemons** (a `Card` after Files, create and edit; decision 2026-12-28): "Long-running processes started with each session's sandbox, kept up between tool calls and stopped with the session. Tools reach them on localhost. Each session has its own, so one may hold that employee's state (sign-ins, open pages). When an employee stops a running command the daemons restart and that state is lost; a command that times out leaves them running. Their memory and processes count inside the sandbox's own: at least 256 MiB and 64 processes must stay free for commands. Saving a change rebuilds the image. At most 4." An ordered editor ("Daemon N", "Add daemon", no reordering; empty: "No daemons."; "Add daemon" disappears at 4). Each row: **Name** (lower case, letters, digits and hyphens; "Another daemon uses this name."), **Command** (a textarea, one argument per line, the program first, no shell), **Ready when** (a select: "it has started" | "a port on localhost accepts a connection" | "a command exits 0"; the port or the check command, and "wait for ready (seconds)" appear with their choice), **Restart** (select: "when it exits (up to 5 failures in a row)" | "never"), **Memory (MiB)** and **Processes** (helpers: "Counted inside the sandbox's own memory." / "…process limit."), **Environment** (`NAME=value` per line, "Plain values, never a secret."). Checked as the admin types; the server's own sentence (including the size refusal "the daemons leave the sandbox too little memory or processes") shows on the card or under the field it names. Saved with the whole definition, like Files.
  5a. **Internet access** (decision 2026-12-29), one three-state segmented control in the Sessions card: **Off**, **Public web** (the default for a workspace that had internet) and **Only these sites**, with the note "Through CollHive's egress proxy: public addresses on ports 80 and 443 only." Choosing **Only these sites** opens a list editor (an `OrderedListEditor`, "Add site", one `Input` per row "Site 1", "Site 2"…, placeholder `portal.example.com`, starting with one empty row) under a help text: "Only these sites can be reached. A host name (portal.example.com) allows that name; *.example.com allows any one name in front of example.com (cdn.example.com, not a.b.example.com and not example.com itself). No ports and no IP addresses. A page often loads fonts or scripts from other sites: the Blocked sites card shows what was refused. At most 64.", and the note "A change applies to the next sandbox; a sandbox that is already running keeps the sites it started with." Each entry is checked **as it is typed** with the server's own rule (trimmed, lower-case, punycode; `*.` only in front; a port, an IP address, a URL or a bad label says why: "A workspace reaches public sites only: use a host name, without a port."), and the form refuses to save an empty list ("Add at least one site, or allow the whole public web."). Save sends what was typed, one entry per row (the server canonicalises, and the form shows its canonical list after the save); **Public web** and **Off** send `null`, which removes it. A name with a character that the two IDNA standards encode differently (ß, a final sigma, a joiner) is refused with a request for its `xn--` form. A server refusal lands under the entry it names (`network_allowlist[i]`) or under the list.
  5b. **Blocked sites** (edit only, only while the workspace has a list; beside the Helper files card): a card "Blocked sites" with the line "Sites a sandbox of this workspace tried to reach that its list refused. Adding one takes effect in the next sandbox." and a table: **Site** (mono), **Times blocked**, **Last seen** (relative, the exact time as the tooltip), and a secondary button **Add to the list** (`aria-label` "Add <host> to the list"), newest first, at most 200 hosts. A host the list already covers shows "On the list" instead of the button. **Add to the list** is the normal audited save of the workspace with that host appended (one `PATCH`); it appends to the list as it is now (read again just before the save, not the one on screen); it does nothing for a host that is not a valid entry and says why in a line under the card ("<host> cannot be added: …"), and says so when the list is full. While the form has unsaved edits the page shows the same "unsaved edits are kept" notice as after an assistant change. Empty state: "No site has been blocked yet. When a sandbox tries to reach a site that is not on the list, it shows up here."
  5c. **Settings** (edit only, right under the status; decision 2026-12-29; shown only when the definition declares some): a `Card` "Settings", "Values the definition asks for. Every call reads the current value, so a change reaches the next call." One field per declared setting, in declared order: a checkbox (boolean), a number field carrying the declared `min` / `max` (integer, number), a select (choice), a text field limited to its `max_length` (text), a textarea with one item per line (list) and, for a secret, write-only "Set value" / "Replace value" / "Clear" with a password field that is emptied after saving and the state "Set" / "Not set" (the value is never shown). Under each: its help, "Default: …" and "Default" or "Changed from the default". A value outside its limits is told under the field in the server's words ("Retries must be at most 10.") and "Save settings" stays off; it saves only what was edited, together. A required setting that is not set shows "Needs setup" beside its field and as a pill on the card header and on the list row (workspaces and services alike). A workspace with daemons says: "Background processes (daemons) read their values when they start, so they pick up a change in the next session; a Stop does not re-read them. Setting, replacing or clearing a secret ends the workspace's live sessions, so none keeps the old value." A service with daemons says the same with "when the service's container next starts", and that a daemon never receives a secret setting. A workspace with a secret setting says it offers no command tool, no file writing and no saved helpers. On a service, the card lists the PUBLISHED version's settings (the draft's while nothing is published), and a short "Declared by the draft" group holds the settings only the draft declares: their values may be set before publishing, and employees' calls ignore them until then; "Needs setup" follows the published version. After an update that reset a value (a workspace's save, or a service's publish or rollback — never a draft edit) the card shows "NAME was reset after the update: <reason>" once, with Dismiss. On a service the card sits above the limits on the Settings tab, and a service's secrets the definition does not declare are listed as "Not declared by the definition" and stay on the Secrets tab. The Studio Assistant's confirm card for a secret shows its length, never the value.
  6a. **Helper files** (edit only, before the model's Helpers; decision 2026-12-27): a card "Helper files" with an "Add file" button. Intro: "Text files a tool of this workspace runs. Saving a change queues an image build: the files are placed read-only under the folder below." followed by "Placed at /opt/collhive/definition. At most 32 files, 256 KB each, 1 MB in all." A table (Path in mono, Size, Executable yes/no, and per row **Edit** and **Delete <path>**); empty: "No helper files.". **Add file** / **Edit** open an editor (**Add file** creates: a path already taken, in any case, is refused with the server's sentence inline and nothing is replaced; **Edit** saves over the file being edited, renaming it when the path changed) under the table: Path (helper "Relative, '/'-separated, at most 4 segments of letters, digits, '.', '_' and '-'."; changing it renames the file), an "Executable" checkbox and a monospace Content editor (the service code editor, no wrapping, no spell check), with **Save file** and **Cancel**. **Delete** opens a plain `ConfirmModal`. A refusal (the server's sentence, naming the file and the rule) shows inline above the table and the editor stays open; a saved change shows a status line saying what happens next (a rebuild). A page change re-reads the environment so its image status follows. "Add file" is disabled at the file limit. The model's own Helpers section stays below, unchanged.
  7. **Helpers** (edit only, after Tools; of 2026-10-21): "Scripts the model saved for itself in this environment. Each is private to one user and one persona; you can read and delete them here." A `DataTable` (25 per page) of every user's helpers. Columns: Owner (name, muted email), Persona, Name (mono), Description, Size ("2.0 KB"), Last used (relative time with the exact time as a tooltip; "Never" until a session ran it), and two buttons per row: **View code** (accessible name "View the code of <name>"; a toggle) and **Delete** ("Delete <name> of <owner>"). **View code** shows the helper's code verbatim in a scrollable mono block under the table. **Delete** opens a plain `ConfirmModal` (no typed input): "Delete <name>? The model will no longer find it in new sessions; a running session keeps its copy until its next call." with the owner and persona beneath; a failure stays inline, and a 404 counts as deleted. Empty: "No helpers saved yet.". A failed read shows the error above the table.
- **Saving:**
  - **A save never rewrites what the admin did not edit.** A stored parameter is kept byte-for-byte unless one of its fields is edited, and then only that keyword is replaced, in place (round-trip tests assert `JSON.stringify` equality).
  - The create page's bar reads "Create environment" with "Nothing is created until you press Create.". The edit page stays put after saving, and open tools stay open.
  - The edit header shows "A persona attaching it gets: <manifest tool names>", with a red Delete (an environment has no slug: its display name is its only name).
- **Validation:**
  - The rules mirror the server's exactly (one client module, `lib/executionEnvironments.ts`, naming its backend sources). Errors show from the first save onwards and update as the admin types; a refused save moves focus to the first invalid input.
  - A server 422 object `{code, field, message}` lands under the input its field path names (parameters are matched by name). A list-shaped or unrecognised 422 shows "The server could not accept this definition. Check the fields and try again.".
  - **Errors not tied to one input** (argv-level "use every parameter", a tool's schema, the package and tool counts) render with `role="alert"`, and the nearest input carries `aria-invalid` plus `aria-describedby` to them. A tool holding an error is forced open; its toggle is disabled ("Fix the problems in this tool before hiding it").
  - Reserved built-in names are refused with "'read_file' is a built-in tool of every environment (…); choose another name.". Number fields accept JSON number literals only (`1e3` yes; `0x10`, `.5` and `01` no).
- **Delete:** a `ConfirmModal` "Delete environment". A 409 keeps it open and shows the server's blocker sentence.
- **Elsewhere:**
  - MCP Servers does **not** list environments (2026-10-28): they are managed only here. A persona's Servers & tools panel, security profiles and the Studio Assistant's server tools still list them.
  - The persona picker shows an "Environment" pill and "Environment · N tools". The persona panel's help text ends "The persona's chat runs with the tools attached here.".

### Admin Portal — Environment files (decisions 2026-11-09)

- **Environment create and edit, a "Files" `Card`** after "Python and Node.js":
  - **Helper:** "Files downloaded when the image is built, each pinned by its SHA-256. A download that doesn't match fails the build. Nothing from these files runs while the image is built."
  - **The list:** an ordered editor ("File N", "Add file"; empty: "No files."). At most 32 files. Each row has:
    - **URL**, `https://` only;
    - **SHA-256**, monospaced, 64 hex characters, with the hint "`sha256sum <file>` prints it";
    - **Path in the image**, with the placeholder `/opt/<name>`;
    - an **Unpack** checkbox, labelled "Unpack (zip or tar archive) into this folder".
  - **Checks:** each row is checked as the admin types, from the first save, with the server's codes in place under the row:
    - "Only https:// addresses."
    - "A SHA-256 is 64 hex characters."
    - "Put files under /opt/ or /usr/local/share/ (not /opt/collhive/)."
    - "Another file uses this path."
  - **Saving:** changing any file rebuilds the image, as packages do.
- **After a build:** the "Image and test" card's latest build lists "Files (N)": each file's name, size and path in mono. A failed build names the file and the reason, for example "files[2]: the download's sha256 is 9f…, expected 3a…" or "files[1]: the archive has a member outside its folder (../etc/passwd)", with the usual Show log.
- **Import / Start from a definition:** the preview's needs list "Downloads N files when the image is built", and each file shows as name · host · path. An update's diff lists files added, removed and changed (a changed hash shows "new version"), and "files reordered".
- **The Studio Assistant's** confirm card shows the files as a list of name · host · path · sha256 (first 12).
- **Daemons in a definition:** the import preview's needs list a "Background processes" row with the daemons' names (a definition with daemons requires definition schema 4), and an update's diff lists daemons added, removed and changed by name. The Studio Assistant's confirm card for `update_environment_daemons` lists the daemons before and after as name: command (restart rule, memory, processes, ready check).

### Enable and Disable in a tools list's row menu

The Services, Environments and MCP servers lists share one row action, **Disable** on an enabled row and **Enable** on a disabled one, placed just above Delete (Remove on a local server), after a separator. `data-agent-id`: `btn-enable-` / `btn-disable-` then `service-<id>`, `environment-<id>` or `mcp-server-<id>`. Built-in tools keep their own page.
- **Same save as the edit page.** A service sends `PATCH {enabled}` (what its Settings tab's Enabled switch saves), an environment `PATCH {enabled}` (what its form's Enabled switch saves), an MCP server its enable or disable endpoint (the built-in tools page's), except a local server, which sends the local edit page's `PATCH {enabled}`. Whatever the edit page refuses, the row refuses with the same sentence, and the audit row is the one that save writes.
- **Enable acts at once.** The row's menu item is inert while it runs. On success the Status pill updates in place and the list reloads.
- **A refusal shows under that row** as a red `role="alert"` line with the server's sentence, a link and **Dismiss**. The link, when the refusal's code maps to one: a service goes to the tab that fixes it (an OAuth refusal to Auth, secrets to Secrets, network to Network, packages and files to Packages, settings values to Settings); an environment with a coded refusal links to its edit page ("Open the environment"). The MCP servers list shows the sentence alone. Any other refusal shows the sentence alone. It stays until dismissed or the next try.
- **Disable asks first**: a confirm dialog, "Disable «name»? Employees lose its tools right away." with Cancel and a red Disable. Cancel changes nothing; Disable saves, and a refusal then shows under the row as above.

### Admin Portal — Tools, Services tab (decisions 2026-10-30 / 31)

Services (ARCHITECTURE §Services) are written and published here. The list says: "Tools you write once, in Python or Node.js, and CollHive runs as each employee in a sandbox. Attach one to a persona like an MCP server." Empty: "No services yet. A service is a tool you write once and CollHive runs as each employee." New service: "Nothing is created until you press Create."; the runtime field says "Fixed once the service is created."

**Header.** The publish state (`data-testid="service-publish-state"`): "Published: v3 (<relative time>)" (exact time in the title), or "Not published - employees cannot use this service yet". An "Unpublished changes" warning pill when something is published and the draft differs; a "Disabled" pill when disabled. **Publish** (`btn-publish-service`) publishes the draft; disabled with a title saying why ("There is no version to publish yet." / "Version N is already published." / "The tools of this version are still being extracted." / "This version failed, so it cannot be published.").

**Publish confirm** "Publish vN": "Publish version N? Every new call from employees moves to it. A call already running finishes on the version it started with. You can roll back by publishing an older version." (first publish: "…Employees can call this service's tools from then on…"), with a Tool changes block ("Added: …", "Removed: …", "Changed: …", or "Same tools as version M."). **Roll back confirm** "Roll back to vN": "…Every new call from employees moves back to it…", button "Roll back".

**Tabs** (`service-tab-*`): Code, Packages, Network, Auth, Settings, Secrets, Versions, Try it, Status.
- **Code:** a plain monospace textarea (no code editor). "Save as new version (vN)". After a save: "Saved as version N. It is a draft: employees keep calling version M until you publish it." (or "…nobody can call this service until you publish a version."; "No change: the code is the same as version N."). While extracting, "Extracting tools..."; an extraction error shows its text and a **Go to line N** button; otherwise the tool list. Non-blocking credential warnings (a line holding a stored secret's value, or an obvious key/token/password literal) are listed with Go to line N.
- **Packages:** "Packages and the base image are part of a version. Saving them queues an image build and a new version, which stays a draft until you publish it." After an image change: "A new image is being built and a new version is queued." with "See the Status tab".
- **Network**: a radio group "Network access" with three choices:
  - **No network**: "This service cannot connect anywhere."
  - **Listed hosts**: the list editor below it, one entry per line: "Where the service may connect: host (ports 80 and 443, public addresses), *.host, host:port or ip:port. Only an entry with an explicit port may be an internal address." A refusal names its line. Saving with no entry says "Add at least one host, or choose No network."
  - **Any public website**: "This service can reach any public website on ports 80 and 443. It cannot have secrets or employee credentials." Disabled, with the reason as helper text, while the service has a secret or an auth mode other than None: "Remove its secrets and set Auth to None first."
  - Typing in the list selects Listed hosts. The button is **Save network access**; saved: "Saved. It applies from the next call; no new version was created."
  - On the Auth tab and the Secrets tab of a service set to Any public website, the controls that would add a credential or a secret are disabled with "This service can reach any public website, so it cannot have [secrets | employee credentials]. Change Network first."
- **Auth:** None / Each employee's own credential (Bearer token, Basic username:password, Custom header) / OAuth. "Changing the mode or the OAuth settings removes the credentials employees have stored for this service; they connect again the next time they use it. Authentication applies from the next call and creates no new version." A stored client secret: "A secret is set. Type a new one to replace it; leave blank to keep it."
- **Settings:** name, Enabled ("Switch off to stop employees' calls; Try it still works."), the call timeout, concurrent calls, idle timeout and maximum lifetime, each with its range as helper text. **Threads per call** (64–512, default 64): "How many processes and threads one call may run. Raise it only for software that needs many, such as a headless browser (256). One call can then use more of this service's container, never another service's."
  - **Storage** card (`service-storage`, decisions 2026-12-14): a **Persistent data folder** toggle ("Gives the service a folder that keeps its files between calls, versions and restarts. One folder for the whole service, shared by every employee's calls. Turning it off keeps the data until you delete it.") and **Size (MB)** (helper: the bounds, "When the folder holds more, it becomes read-only for the service's calls."), saved with the tab. A usage bar (`service-storage-usage`): "X of Y MB used · measured N min ago", or "Not measured yet. Limit Y MB." Warnings: full (`service-storage-full`) "Storage is full: the service can read its data but not write. Raise the size or delete stored data."; no hook (`service-storage-no-forget-hook`) "This service does not delete a removed employee's data. Data of deleted employees stays in its storage until you delete it."; failing erasures (`service-storage-forget-pending`) "N deletions of removed employees' data are pending (last error: …)". **Delete stored data** (danger, beside "Deleting the stored data cannot be undone. The service starts again with an empty folder.") opens a confirm "Delete stored data": "…stored (X of Y MB)? Its running containers are stopped, so a call in progress is lost, and its next call starts with an empty folder. This cannot be undone." (button "Delete stored data", "Deleting…").
  - **Memory:** "Memory (MiB)", with the helper, updated as you type: "1024 to 16384. Each call may use about N MiB with C concurrent calls; up to M concurrent calls fit." Concurrent calls' helper: "1 to M with this memory (each call needs at least 320 MiB). Beyond the limit, calls wait or are refused as busy." Errors: "The memory (MiB) must be a whole number from 1024 to 16384." and the server's refusal naming the numbers, under the field.
  - **A service set above what its memory carries** shows a warning. After migration `0178` that is only a count above 50, past the 16384 MiB cap, for example: "This service is set to 60 concurrent calls, but its 16384 MiB of memory carries 50: calls beyond 50 wait for a free slot, and each may use about 324 MiB. Lower the number to 50 or fewer." When more memory would carry the count, the text adds "or raise the memory to N MiB or more".
- **Secrets:** "Values are encrypted and shown only as "Set" - nobody can read them back, you can only replace or clear them. Your code reads them as context.secrets["NAME"]. A change applies from the next call and creates no new version." It also says values shorter than 4 characters are not scrubbed from output. Each row: a "Set" pill and when, or "Missing" (the code reads it but it is not set), or the note "Not read by the code"; buttons "Set value for X" / "Replace value for X" / "Clear X" (confirm: "Clear X? Calls that read it will fail until you set it again."). Empty: "No secrets yet. Add one below, then read it in your code as context.secrets["NAME"]."
- **Versions:** each version's number, status, when, and who published it ("Published by Ada Admin" or "Published by CollHive (automatic image update)"); per row: changes (the diff against the newest earlier version with different code; "No earlier version with different code."), Publish (or Roll back for an older one), Load into the editor, Try it. An extraction error row is plain text (no live announcement).
- **Try it:** "Runs as you, with your own credential or account - exactly like an employee's call. Nothing is stored: the logs exist only on this screen." Version (default the draft), tool, arguments (JSON), Run. A tool not marked read-only asks first: "This tool is not marked read-only. Try it runs it for real, as you, against the real system." (button "Run it"). Not connected: "To try this as yourself, connect your own account for <name>. Employees get the same prompt." **Live view:** for a tool that streams, Run first asks for the run's live view and then shows the same live view as the employee's chat (label, picture, status line, enlarge action; nothing until the first picture or line, nothing if it cannot be opened) under the Run button while the run is going; it disappears when the run answers, and the last frame is among the files the run sent (`live-view-<tool>.jpg`, not stored). The result, the log lines ("No log lines."; "N more lines were dropped.") and "<n> ms · Ran version N as you". No tools yet: "The draft has no tools yet. Save the code and wait for its tools to be extracted."
  - **Files:** a parameter marked as an attachment gets its own block: the parameter name, "required" or "optional", its description, a file input (aria-label "File for {param}") and the note "Sent to the tool for this run only. CollHive does not store it." A chosen file shows its name, size and Remove ("Remove {name}"). The Arguments JSON skeleton leaves file parameters out; the Input block lists "<attachment:0> - totals.csv (14 B)". Errors: "Choose a file for \"{param}\"." and "That file is larger than 16 MB, the most a service tool can read in one call." Files the tool sent appear under "Files the tool sent", each with its name, size and a Download button ("Download {name}"), then "Not stored: these files exist only on this screen. Download what you need." Outcome `files_refused`: "The tool ran, but a file it sent broke a limit and was not returned."
- **Status:** builds, extraction, and the service's warm containers ("No containers are running.").

**Running sandboxes** lists service containers too: "Warm containers of services. A container ends on its own when it has been idle too long or reaches its maximum lifetime; Stop ends it at once." Stop confirm: "Stop this container? A call running in it is lost; the next call starts a new one."

**Audit.** An automatic publish (a runtime image update) shows "CollHive (automatic)" as its actor.

### Admin Portal — Tools, a service's live view (decisions 2026-12-25)

- **Settings tab, a "Live view" card** after the lifecycle card, for a service whose code the admin wrote (python or node; a stdio MCP service has none). Intro: "A tool with a live view shows the employee a stream of pictures and status lines while it runs. The last picture stays with the answer. The model is not told about it. Off by default, per tool."
- **One switch per tool** of the service (the tool's name is its label). A switch is a LIVE setting, saved at once, applying from the next call, not part of a version. A line under it says where the value comes from: "On because the definition says so.", "Off unless you switch it on." or, once the admin's choice differs, "Set here. The definition says on|off." Switching a tool back to what the definition says clears the choice. A refusal puts the switch back and shows the server's text under it. With no tools yet: "No tools yet: they are read from the code when a version is built."
- **Limits:** "Pictures per second" (1 to 30, default 10) and "Largest picture (bytes)" (16384 to 2097152, default 524288), saved with the tab's "Save settings"; out of range is refused before a request ("The pictures per second must be a whole number from 1 to 30.").
- **Daemon statement.** Only for a service whose draft or published version has daemons (the server says so, `stream_needs_daemon_statement`): a checkbox "No daemon of this service produces or is shown in what is streamed" with "This service keeps daemons, shared by every employee's calls. Confirm this and save the settings before you switch a tool on." While it is not saved, a tool's switch cannot be turned on (it is disabled); turning one off is always allowed.

### Admin Portal — Tools, a service's daemons (decisions 2026-12-15)

- **Status tab, a "Daemons" section**, between the containers and the kept processes, shown only when the published or the draft version declares daemons. It always says: "Daemons are shared by every employee of the service: each runs once in the container, whoever calls."
- **One row per daemon** of the published version: name, command, ready check, memory and process limits, a **state pill** (Starting, Ready, Restarting, Out of restarts, Stopped, Not running, Unknown), restart count and last exit code. A daemon CollHive gave up on gets a separate **Failed** pill and a notice saying when it clears on its own. With the runner unreachable, the states are Unknown with one error line; the declared daemons still show.
- **Log tail:** collapsed by default, monospace, the last lines of the daemon's output, with a **Refresh** button and a short line saying the log is visible to every admin and is not scrubbed of employee data. The section re-reads every 10 s (an open log shows the new tail) only while the Status tab is open and the browser tab visible.
- **Restart daemons** (button below the list): a plain yes/no ConfirmModal (confirm label "Restart"), no typed input. It clears the failed marks and ends the service's live containers; the next call starts fresh ones.
- **Draft:** when the draft's daemons differ from the published ones, a "Draft daemons" block says "The draft declares different daemons. They run once the draft is published." With nothing published: "Nothing is published yet. These daemons run once a version is published." The **Publish** confirm lists the "Daemon changes".
- **Definition update preview:** daemons have their own "Daemons" change list, separate from "Packages".
- **The Assistant** can read a service's daemon status and restart its daemons (confirm-gated, then it opens the Status tab).

### Admin Portal — Tools, import and export a definition (decisions 2026-10-28 and 2026-11-02)

A definition is a workspace or service packaged as a file (ARCHITECTURE §Services, "Definitions"). It is shared through the same components on the Environments and Services tabs (`tools/_components/`).

- **Import definition**, a button on both list pages, opens an inline panel (not a dialog, because the panel has typed inputs). Intro text: "A definition is a zip of definition.yaml, a service's code file and an optional README, or a workspace's bare definition.yaml. Nothing is created until you import, and the record starts disabled (a service also unpublished)."
  - **Definition file:** accepts `.zip`, `.yaml`, `.yml`. Picking a file reads it ("Reading the definition...") and shows the **preview**:
    - a Service or Workspace pill, with the name, version and id;
    - what it needs: packages, network or internet access (a service set to any public website says "Any public website"), the auth mode, secret names, and the workspace's tools (a service's tools are read from its code after the build);
    - the files, each with its size and a short sha256 (the full hash on hover);
    - a service's code, read-only and scrollable.

    A definition this CollHive cannot run shows why, and Import stays off. A refusal shows its message under the file field.
  - **Display name**, prefilled with the definition's name; helper text "What the record is called in CollHive. The definition suggests one."
  - **Import** ("Importing...") opens the new environment or service. A taken name keeps the panel open with the message on the name field.
- **Export definition**, an action on both detail pages, opens an inline panel with:
  - **Definition id**, defaulting to one made from the display name;
  - **Version**, defaulting to the imported version or 1.0.0;
  - for a service, **Code to export**: "Published version" by default ("Current draft (nothing is published)" when nothing is), or any succeeded version. Helper text: "The published version unless you choose another."

  **Download** ("Preparing...") saves `<id>-<version>.zip`. Secret values, the static key and the OAuth client never leave CollHive. A failure says "The export failed."
- **Where it came from.** A record imported from a definition shows "Imported from a file: <id> <version> by <admin>" with the relative time (the exact time on hover):
  - on the environment page, under the header;
  - on the service's Versions tab, on the version the import created.
- **An imported OAuth service** arrives without its client. The service page says "This service has no OAuth client yet. Enter the client id and secret on the Auth tab before enabling it." and the Auth tab carries a "!" mark (announced "needs attention"). Other tabs save normally; enabling and publishing wait for the client.
- The preview's auth line says "Each employee's own credential" or "One shared credential for every employee".

### Admin Portal — System, Sandbox runners tab (decisions 2026-11-04)

**The System page keeps its tab in the address.** `/admin/system?tab=<id>` opens that tab (`platform`, `identity-sso`, `chat-data`, `definition-sources`, `sandbox-runners`; a missing or unknown value opens Platform). Switching tabs rewrites `?tab=` with a history *replace*, so a reload keeps the tab and Back does not step through tabs. On the Sandbox runners tab, `&runner=<id>` opens that runner's edit panel once the list has loaded (an id that is no runner shows just the list). Switching tabs drops `runner`, and so does closing the opened panel (the address goes back to `?tab=sandbox-runners`, so a reload does not reopen it). The page follows the address both ways: a plain `/admin/system` (the sidebar link) shows Platform again, and the Studio Assistant's sandbox runner and definition source tools navigate to `?tab=sandbox-runners` / `?tab=definition-sources`. The refusal text in Import and Use this definition starts at «Name», with no field prefix.

A tab beside Definition sources. Intro: "A sandbox runner is a machine that runs environments and services in containers. Each environment and service chooses one; new ones use the default."

- **The list** (`DataTable`):
  - Name, with a **Default** pill;
  - Address (mono);
  - Enabled or Disabled;
  - Health: "OK · checked 1 min ago", or the error in the error colour with the exact time on hover;
  - In use: "3 environments, 2 services", linking to the environments and services lists filtered to that runner (`?runner=<id>`, filtered on the runner each record resolves to, so followers of the default count for the default; the list shows "Showing only the environments on <runner>. Show all");
  - "Token set" when one is.
- **"Development (in-process)"** is shown read-only when it is the implicit default, with the note "Add a runner to replace it." It disappears as soon as the first runner is added.
- **Row actions:** Check now ("Checking…"), Edit, Make default, Enable / Disable, Delete (confirmed in place).
  - Disable and Delete of a runner in use are refused, with the message naming them ("The «X» runner is in use by «Render env» (environment), so it cannot be deleted. Move them to another runner first.") and the records as links below it (up to 10, "and N more").
  - The default can't be disabled, and can't be deleted while another runner exists: "Make another runner the default first." The last runner can be deleted.
  - **A runner gone for good:** when the refusal offers it (unreleased sandboxes or builds, no record that chose the runner), "Delete anyway" asks again in place: "Delete «X» anyway? CollHive marks the N sandboxes and builds recorded on it as ended, asks the runner to remove them if it still answers, then deletes it. Only do this if the runner is gone for good or you accept ending them." ("End them and delete" / Cancel).
  - Make default is unavailable on a disabled runner ("Enable it first."). After it, the In use counts are reloaded (the followers move with the default).
- **Add runner** opens an inline panel (not a dialog: typed inputs):
  - Display name;
  - Address ("https://… The runner's address; plain http only for a runner on this host.");
  - Access token (write-only; once set, "Token set" with Replace token and Clear token);
  - TLS certificate authority ("Only if the runner's certificate is signed by a private CA. Paste the PEM.").
  - Save checks the runner and shows the result, but saves even if it is unreachable.
- **Runs on**, on the environment page (Environment card) and the service's Settings tab:
  - A select of the enabled runners, "Default (<name>)" first. Helper: "Where this environment's sandboxes run and its image is built." A record's current runner that has been disabled stays shown as "<name> (disabled)" and can't be chosen again. The select is disabled until the runner list loads, and a failed load says so.
  - Changing it opens a confirm: "Move <name> to <runner>? Its running sessions [and kept processes] end now, and its image is built again on <runner> before the next call."
  - When the choice doesn't change where it runs ("Default (Local)" ↔ "Local" while Local is the default), nothing ends and nothing is rebuilt, so the confirm says only what changes: "From now on «X» stays on Local even if the default changes." / "From now on «X» follows the default runner (now Local)."
  - A record whose runner is down shows a warn pill "Runner unreachable" with the check error, readable by keyboard and screen reader (not only on hover).

### Admin Portal — Sandbox sizes (decisions 2026-11-05)

- **Sandbox runners tab:**
  - The add/edit panel gains a **Sandbox size** group, as a small table with rows CPUs, Memory and Work space (`/work`), and columns Default and Maximum.
    - Helper: "What an environment or service on this runner gets when it asks for nothing, and the most it may ask for. Work space is memory-backed and counts against the memory."
    - Memory and work space are entered in GiB (the input steps by 0.5, but any value is accepted and rounded to whole MiB) and stored in MiB. A stored value that is not on a 0.5 step is shown exactly, and only fields the admin changes are checked or sent.
  - The list gains a **Size** column: "1 CPU · 2 GiB (max 4 CPUs · 8 GiB)".
  - **Host:** once checked, the panel shows "Host: 16 CPUs · 64 GiB". A warn note appears when a maximum exceeds it: "Docker refuses a sandbox with more CPUs than the host has."
  - **Refusals:** lowering a maximum, or a default, below what records on the runner need is refused in place, listing them as links (as the in-use refusal does).
- **Environment page** gains a **Size** card, right after the Environment card that holds "Runs on":
  - CPUs, Memory and Work space. Each is empty by default, with the placeholder "Runner default (1)", "Runner default (2 GiB)" and "Runner default (1 GiB)".
  - Helper: "Work space (/work) and /tmp live in memory; at least 768 MiB is left for programs. Changes apply to the next session."
  - A value above the runner's maximum is refused under the field, in words that stand alone: "«Render box» asks for 8 CPUs; the «Local» sandbox runner allows at most 4 CPUs per sandbox. Raise the runner's maximum in System → Sandbox runners, or choose a larger runner." Under the card's fields, the link **Open this runner's settings** opens System → Sandbox runners with that runner's edit panel open (`SandboxRefusalLink`, one component for every place the refusal shows). It is absent when the refusal names no runner (the in-process dev runner has no settings page).
- **Service Settings tab:** a **CPUs** field beside Memory, with the placeholder "Runner default (1)" and the helper "Changes replace the warm container on its next call." Memory's helper names the runner's maximum.
- **The same refusal and link** show in a service's Settings tab (under the Limits card), in the Import panel and in Start from a definition's "Use this definition" (in the red alert, the link after the message).
- **Runs on:** when the chosen runner is too small, its option stays visible with "(too small: max 4 CPUs)" and can't be chosen.
- **Import / Start from a definition:** when the definition carries a size (CPUs, work space, or a memory above today's 2 GiB; a service always states its memory), its summary shows "Asks for 4 CPUs · 8 GiB · 4 GiB work space" and a **Runs on** select (default first). A runner too small for it is shown "(too small)" and can't be chosen. With none big enough, the import is refused naming the numbers.

### Admin Portal — GPU sandboxes (decisions 2026-11-08)

- **Sandbox runners tab:**
  - **The add/edit panel** gains **Dedicated to GPU sandboxes**, a checkbox off by default. When it is checked, a warn note reads: "Runs GPU sandboxes: a sandbox escape through the GPU driver lands on this host. Keep nothing else on it." Saving after checking it (a new runner with it checked, or an existing one newly checked) asks for confirmation in place, with the same text; the panel's Save waits for that answer. Saving a runner already dedicated asks nothing. Clearing it while environments on the runner ask for a GPU is refused in place, listing them as links.
  - **GPUs:** once the runner has been checked, the panel lists the GPUs it reports ("NVIDIA L4 · 24 GiB · in use by «Render env»", or "free"). A GPU whose memory the runner can't read (every Intel GPU: the kernel exposes neither its model nor its memory in sysfs) shows "memory not reported" instead of a size, and its model as the PCI label or "Intel GPU <device id>" ("Intel GPU 0x56a5 · memory not reported"). A runner reporting GPUs without the flag shows: "This runner offers GPUs, but runs GPU sandboxes only when it is dedicated to them."
  - **The list** gains a "GPU" marker on a dedicated runner, with its count ("2 GPUs, 1 free").
- **Environment page, Size card:** a **GPU** select with None (the default), Any, NVIDIA, AMD and Intel.
  - Helper: "A GPU runs only on a runner dedicated to GPU sandboxes. One GPU per session; a session waits for none: it is refused when all are in use."
  - An option the environment's runner can't serve is shown with its reason and can't be chosen ("NVIDIA (Render box reports none)").
- **Runs on:** for an environment asking for a GPU, runners that can't serve it are shown "(no GPU)" or "(not dedicated)" and can't be chosen.
- **Import / Start from a definition:** a definition asking for a GPU shows "Asks for a GPU (NVIDIA)", and only runners that can serve it are choosable.
- **The employee** whose session start is refused for a busy GPU sees the message as any other start refusal: "All 2 GPUs on «Render box» are in use; try again when a session ends." (or "All 2 NVIDIA GPUs on …" for an environment asking for a vendor, and "The only GPU on «Render box» is in use; …" with one). CollHive writes this sentence; it is the one start refusal that names the runner.

### Admin Portal — System, Definition sources tab (decisions 2026-11-03)

A tab beside Chat & Data, Identity & SSO and Platform. The intro reads: "A definition source is a web address that serves a catalogue of importable workspaces and services…".

- **Empty state:** "No definition sources yet", explaining that a source serves an index.json, and that "The public CollHive definitions source will be offered here later."
- **The list:** each source's name, address, Enabled or Disabled, when it was last fetched or the last error, and "Token set" when one is.
- **Row actions:**
  - Refresh;
  - Enable / Disable;
  - Edit, which opens the same inline panel;
  - **Definitions**, which opens an inline panel under the row (below);
  - Delete, confirmed in place.
- **The Definitions panel** (decisions 2026-11-04) lists what the source offered at its last Refresh; opening it fetches nothing. Its header reads "Definitions in <source>" with "As of <relative time>" (the exact time on hover) and a Close button.
  - One row per definition, sorted by kind then name: the name, a **Service** or **Workspace** pill, the id (mono, muted), the newest version this CollHive can run, and the summary.
  - **Versions**: the versions offered, newest first; one this CollHive cannot run is muted with its reason on hover ("Needs a newer CollHive").
  - **In CollHive**: for each record imported from this definition and source, "Imported as <record name> (<version>)" linking to it, followed by a warn pill "Update available: <version>" when there is one. Nothing when it was never imported.
  - **Start from this definition**: opens the Environments or Services page with the Start from a definition panel already on this definition (its preview and Import as today). Disabled, with the reason as helper text, when the source is disabled ("Enable the source to start from its definitions.") or no version can run here ("No version of this definition runs on this CollHive.").
  - The list page opened by Start reads `?start=<source id>:<definition id>`. When that definition is not on offer there (another kind, a disabled source, gone since), the Start from a definition panel opens with the note "That definition is not on offer here (its source may be disabled)." and nothing selected; a malformed value is ignored.
  - The panel follows the row: a Refresh (successful or failed), Enable or Disable re-reads it, so the disabled-source line, the Start buttons and a failed fetch's error are always current.
  - A disabled source's panel adds the line "This source is disabled: its definitions are listed but not offered in Start from a definition."
  - Never fetched: "This source has not been fetched yet." with a Refresh button. A failed last fetch shows the error above whatever is still cached. An empty catalogue: "This source offers no definitions."
  - The Studio Assistant answers "what's in this source?" with `list_source_definitions`. The row's Definitions button (`btn-source-definitions-<source id>`) and each Start link (`btn-start-from-source-definition-<kind>-<definition id>`, since a service and a workspace may share an id) carry `data-agent-id`s; the panel has no URL of its own, like the other System tabs.
- **"Add source"** opens an inline panel, "Add a definition source", with:
  - Display name ("How this source is shown in CollHive.");
  - Address;
  - "Access token (optional)", write-only. Once a token is set, it shows "Token set" with Replace token and Clear token.

### Admin Portal — Tools, Start from a definition and Update available

- **"Start from a definition"**, a button on the Environments and Services list pages beside "Import definition", opens an inline panel with that kind's catalogue across the enabled sources.
  - **Each entry shows** its name and summary, a version select (only versions this CollHive can run), its source, and "Imported as …" when it is already in use.
  - **Refresh** fetches the catalogue again. A source that failed shows its error, and with no source enabled the panel says "No definition sources are enabled." and links to System → Definition sources.
  - **Preview definition** ("Downloading...") shows the import preview.
  - **Use this definition** asks for the display name, as an import does, and opens the new record, disabled (a service also unpublished).
- **Update available.** A record imported from a source that offers a newer version shows "Update available: vX.Y.Z" with **Review update**. The review shows the code diff, or "The code is the same as your draft.", plus the package differences and "Settings (applied only when you ask)".
  - **For a service:**
    - **Create draft from vX** saves a new unpublished version, which the admin then tries and publishes as usual.
    - Each settings group has its own Apply; any that are not applied are listed under "Settings not applied".
  - **For a workspace:** **Apply update** saves the whole definition.
- **Provenance.** It now names the source, e.g. "Imported from <source>: <id> <version> by <admin>", and reads "Updated …" after an update.

### Admin Portal — Tools, a service that runs an existing MCP server (decisions 2026-11-03)

A stdio MCP service (ARCHITECTURE §Services, "Existing stdio MCP servers as services") uses the Services pages with these differences.

- **New service.** The list's intro: "A tool you write once, or an existing MCP server you run unchanged. CollHive runs it as each employee in a sandbox. Creating a service saves a draft; nothing is published until you publish a version."
  - The runtime choice adds **"Existing MCP server (stdio)"**, which is fixed once created like the others.
  - Its source field is "Launch spec (YAML)", with the helper: "The existing MCP server to run: package (one exact version, npm name@1.2.3 or pip name==1.2.3), command (a command the package installs, then its fixed arguments), and optionally env and config_file. You can fill in the credential and the rest on the service's page, as a form."
- **Code tab, Helper files card** (a code service only; below the code and the extraction state; decision 2026-12-27): the same "Helper files" card as the workspace page. Intro: "Text files this code imports. Saving a change writes a new unpublished version: build it, then publish it. The files sit beside the code, read-only, so it can import them." and "Placed at /work (beside the entry file). At most 32 files, 256 KB each, 1 MB in all." A change re-reads the service, so its version and status follow. A stdio MCP service has no such card.
- **Code tab: a form over the launch spec**, with a **Form / YAML** switch. Both views save the same text as a new version ("Save as new version").
  - **Form fields:**
    - "Package, pinned to one exact version";
    - "Program (a command the package installs)";
    - "Argument N" rows, each with "Remove argument N".
  - **Environment card:** rows of "Variable" and "Value (a template)". Each value has an **"Insert a placeholder…"** picker, which lists the employee's own credential, their password and username (for username and password sign-in), "Their connected account's access token", "Their user id", "Their email address", each secret and the config file path. Credentials appear only as placeholders, never as values.
  - **Config file card:**
    - the switch "Write a config file for each call";
    - "File contents (a template)", with its own placeholder picker;
    - "File name", helper "Some servers care about the extension, for example server.json.";
    - "How the server finds the file": "The path is in an environment variable" (then "Variable that holds the path") or "The path is an argument ({{ config_file }})".
  - **Switching views.** The YAML view shows the text the form produces. A version loaded into the editor opens in the YAML view, as stored. The browser cannot read YAML into the form, so going back to the form when the YAML differs from the form's own asks first: "Discard your YAML edits?", "The form cannot read YAML, so it shows the last form state and the YAML you edited (or loaded from a version) is dropped. Stay on the YAML view to keep it.", with "Discard and show the form" (danger) and Cancel, which keeps the YAML.
- **Packages tab:** the card is titled "MCP server package". The package lists are read-only, because they come from the launch spec. The base image and "Allow install scripts" remain, with the helper: "Off: npm runs no install scripts and pip installs prebuilt wheels only. On: both may run package code while the image is built."
- **Tools tab** (stdio services only), intro: "These settings apply from the next call and are not part of a version. The tools themselves belong to a version: a server that changes its tools needs a new version, published, before employees see them."
  - **Read tools as me** ("Reading…") lists the tools with the admin's own credential, for a server that will not start without one. It is offered only while the newest version is unpublished; otherwise the tab says: "The tools of the published version change only through a new version: save a change, read its tools (Read tools as me), then publish it." Not connected: "To read the tools as yourself, connect your own account for <name>. Employees get the same prompt." A failure: "Failed to read the tools", with the server's message.
  - **Empty:** "No tools yet: they are read from the server when a version is built." After a failed version: "The newest version could not list its tools (see the Code tab). If the server needs a credential to start, use Read tools as me."
  - **One row per tool:**
    - a toggle named after the tool. When off: "Switched off: employees are not offered this tool and it cannot run.";
    - the description;
    - **Classification**, one of "As the server says", "Read-only", "Write" or "Destructive". The helper reads: "The server calls it <class>. A write or destructive tool asks the employee first; a read-only one does not (unless asking is set for the tool).";
    - **"Description for the model"**, with the server's description as placeholder and the helper "Replaces the server's own description. Leave it empty to use the server's." It is saved with its own **Save description** button, which shows only when the text differs from the saved one.

    The toggle and the classification save on change. A failed save puts the row back and shows the error under it.
- **Try it, Versions, Network, Auth, Secrets, Settings and Status** are unchanged. Try it can run a tool that is switched off, for the admin only.

### Admin Portal — Tools, keeping a server's process per employee (decisions 2026-11-03)

ARCHITECTURE §Services, "Kept-open processes: the service lifecycle". None of these settings is part of a version.

- **Settings tab, a "Process lifecycle" card.**
  - **A stdio MCP service** offers a segmented choice, "Fresh process per call" or "Keep a process per employee" (a new stdio service starts on the second; an existing one stays on the first). The helper follows the choice:
    - per call: "Every call starts the server and ends it afterwards. Nothing is remembered between calls.";
    - per employee: "Each employee's calls reuse one running server, so only their first call pays the start-up (one to two seconds). The server may remember things between one employee's calls, never between employees."
  - **Three fields:**
    - "Kept process idle time (seconds)", helper "60 to 86400. A kept process ends when its employee has not called it for this long.";
    - "Kept process lifetime (seconds)", helper "300 to 86400. A kept process ends this long after it started, used or not.";
    - "Kept processes", helper "1 to N with this memory (each needs at least 320 MiB). When the container is full, the process unused longest is ended to make room; one that is running a call never is." N follows the Memory field as it is typed.
  - A closing line: "A save here ends the kept processes; each employee's next call starts a new one." (per employee) or "These limits apply when processes are kept per employee." (per call).
  - **A code service** shows the choice fixed, "Fresh process per call", with "A code service starts a fresh process for every call. Only an existing MCP server (stdio) can keep a process per employee."
  - Refusals show under their field, like the other settings (for example too many kept processes for the memory, with the numbers, or an idle time above the lifetime).
- **Status tab, a "Kept processes" section** (shown for a service kept per employee, or while processes from before a switch to per call are still open), intro: "One process per employee, reused by their next calls. A process ends on its own when its employee has not used it for the idle time, at its lifetime, or when a setting, a secret or their credential changes; End ends it at once."
  - Columns: Employee, Email, Version, Started, Last used (with a "Running now" pill while a call runs), Calls, and an **End** button.
  - **End** asks with a plain confirm, titled "End process": "End this employee's process? A call running in it finishes first; their next call starts a new one." A failure shows "Failed to end the process".
  - Empty: "No process is kept open."; a failed load: "The processes could not be loaded."
  - Deactivating or deleting an employee also ends their kept processes, in every service.
- **The call trace** (admin, Detailed View) says whether the call started the process or reused it. Employees see no difference except speed.
- **A call that waits behind the employee's own running call** and times out is refused to the model with "The «name» service is still running your previous call. Try again when it has finished.", distinct from the busy text for a full container.

### Admin Portal — Access (removed)

Removed with roles: `/admin/access` and `/admin/access/new` are 404s inside the shell (the `[...catchAll]` route), the nav item, the `/admin/rbac` redirect and the dashboard's "New role" quick action are gone. Nothing on it survives as its own page: a user's role is the fixed `admin`/`user` value set on the Users page ("Change role", below); persona access is made per user on the Users page ("Personas"); and the workspace chat-policy default is the "Workspace default" section of Security profiles (the Access page's Global Chat Policy tab was its duplicate). The roles rail, role create/edit/delete, the Skills assignments tab and the per-role Chat Policy tab have no replacement — roles, grants and per-role chat policies no longer exist.

### Admin Portal — Bento Grid (Overview / Skills)

Bento grid uses CSS Grid with named areas. Cards span 1, 2, or 3 columns.

```css
.bento-grid {
display: grid;
grid-template-columns: repeat(3, 1fr);
gap: 16px;
}

.card-full { grid-column: 1 / -1; }
.card-wide { grid-column: span 2; }
.card-narrow { grid-column: span 1; }
```

**Overview page card layout — superseded.** The 3-column bento grid above
(and the ad-hoc `StatCard` markup that implemented it) is gone; see
"Admin Portal — Overview" below for the as-built page.

**Skill Management card layout:**

> Historical (pre): skill groups no longer exist — the as-built Skills page is one flat library, see §Admin Portal — Automations: Skills. Group and skill names below are **illustrative**.

```
[ Group: Financial Services — full width ]
[ Check Invoice ] [ Update Ledger ] [ Expense Report ] (nested skill cards)
[ Group: Customer Support — full width ]
[ Summarize Ticket ] [ Check Order Status ] ...
```

-----

### Admin Portal — Overview

`/admin` (`apps/admin/app/admin/page.tsx`; light follows the same tokens every other admin surface
does, there is no separate light design for this page): a `PageHeader`, the
live `PlatformStatusPill` (a real `GET /api/health` poll, `rounded-none`),
the **running version** line (below), a 4-up `MetricCard` row, the full-width **Chat runners** panel (`ChatRunnersPanel`, below), a "Quick actions" row, then two `Card` columns.

```
[ PlatformStatusPill — full width ]
CollHive 0.0.1 · commit 1a2b3c4d5e6f · built 2 Nov 2026          (muted, one line)
[ Users ] [ Active automations ] [ Runs today ] [ Failed runs ]  (MetricCard × 4)
[ Chat runners — full width ]
[ Quick actions: + New user   + New role   + Add server ]
[ Recent activity — wide ]  [ Skills & Groups — narrow ]
                            [ Providers — narrow ]
```

**Running version (first slice, decisions 2026-11-04).** One muted line under the `PlatformStatusPill`, from `GET /api/admin/system/version`, read once when the page loads (`data-testid="overview-version"`):
- a release: "CollHive 0.0.1 · commit 1a2b3c4d5e6f · built 2 Nov 2026". The commit is the first 12 characters in mono, with the full sha on hover; the date is the local date, with the exact UTC time on hover.
- not a release: "CollHive · unreleased build", then "· commit …" when the commit is known (as under `make dev`) and "· built …" when the build time is.
- outside production the environment follows as a muted pill (`development`, `staging`, …); production shows none.
- while loading, nothing; if the call fails, nothing (no error banner: the version is a label, not a status).

**Chat runners panel.** A `Card` titled "Chat runners" with a mono summary on its right (`<slots in use>/<capacity> slots · <n> queued`). Body: with no runner alive, a bold error-coloured line with `role="alert"`, **"No chat runner is running — prompts are waiting"**; then a table (Runner `host:pid`, Slots `used / cap`, Last beat "just now / 12 s ago / 3 min ago", and a pill: `alive` success or `stopped beating` muted - a runner that stopped beating is listed, but does not count); then one line `<n> running · <n> queued · oldest has waited <s>` with a `stalled` warn pill when the oldest queued turn is past `CHAT_QUEUE_STALL_SECONDS`. Refreshed every 10 s from `GET /api/admin/chat-runners`. Counts and ages only - never a prompt. `PlatformStatusPill` goes degraded and reads "Degraded — chat_runner: no chat runner is alive, or chat turns are waiting too long" when the `chat_runner` health check fails.

**Metric row — all four real, one partial, matching the original design exactly:**

- **Users** — `total` from `GET /api/admin/users` (`limit: 1`; only the
  count is needed).
- **Active automations** — the sum of `enabled_instance_count` (an
  `AutomationInstance` counts here only while `enabled`) across every
  admin-authored blueprint (`GET /api/admin/automation-blueprints`) —
  "how many users currently have their own enabled instance of an admin
  blueprint." **Partial, disclosed**: there is no admin-wide visibility
  into a user's own PRIVATE automations (`backend/services/
  automations.py::list_automations` is user-scoped by design), so this
  undercounts the original design's own broader concept.
- **Runs today** / **Failed runs** — `GET /api/admin/automations/runs/
  summary` (`backend/services/automation_runs_admin.py`), the one
  admin-wide read over `automation_runs` — every other endpoint over
  that table is scoped to the calling user's own automation/instance.
  Counts by `AutomationRunStatus` for the current UTC calendar day and
  the last rolling 7 days, across every owner, no per-run payload.
  **Runs today** reads `today.total`; **Failed runs** reads
  `today.failed` (`error + rbac_denied + policy_blocked + autonomy_denied`, computed
  server-side; was `today.error` alone, silently undercounting three of
  the four ways a run can actually fail) — the endpoint's own
  `last_7_days` window isn't surfaced on this page (nothing in the
  original design asks for it) but backs the same `automation_runs_summary`
  Admin Control tool.
- No deltas ("+8 this week") — no endpoint here exposes a
  time-windowed count to compute one honestly.

**"Recent activity"** reuses `GET /api/admin/audit/events` (`limit: 5`). It shows the newest five within that endpoint's default 30-day window, so it is empty when there were no tool calls in the last 30 days.
Each row reads "{skill name or MCP tool} — {actor}" plus a relative
timestamp and a `StatusBadge` carrying the full `audit_tool_calls.status`
vocabulary with its own human label per value ("RBAC Denied", "Skill
Unavailable", "Policy Blocked", …). Row copy is not the original design's own
illustrative narrative ("Priya Nair granted Sales Team access to
google-calendar") — `AuditEventResponse` carries no human-narrative
field, only actor/skill/tool/status.

**"Quick actions"** isn't drawn on the original design — two `Btn`s (`secondary`,
`sm`) straight to the create routes: New user (`/admin/users/new`) and
Add server (`/admin/tools/mcp-servers/new`). (A third, New role, went with the
Access page.)

**The right column's two cards are real data, not the original design's own
"Failed runs"/"Provider health" cards** — no live per-provider health
probe exists, so: "Skills & Personas" (persona/skill counts + the
first personas with their skill counts) and "Providers" (every configured provider with an
enabled/disabled `Pill`, not "operational"/"degraded"/latency).

-----

### Admin Portal — Audit Log Viewer

> **Historical/superseded, not current.** The page has four tabs (Employee
> Tool Calls / Admin Actions / OAuth Events / Explorer), not the single
> table this pseudocode block predates. The Employee Tool Calls tab's
> as-built shape is recorded in **§Admin Portal — Audit Log: Employee Tool
> Calls tab** below; the other three tabs are unchanged from what "Audit
> Log Screen" further down records for them.

```
Page Header
Title: "Audit Log"
Subtitle: "All actions executed through CollHive."
Right: Export button (Ghost), Filter button (Ghost)

Filter Bar
background: rgba(255,255,255,0.03)
border: 1px solid --color-border-dark
padding: --space-4
radius: --radius-lg
Fields: Date range | User | Persona (the `skill_group` audit column) | Status | Search

Table
Columns: TIME | USER | ACTION | SYSTEM | STATUS
TIME: --font-mono, --text-xs
USER: avatar (20px) + name
ACTION: skill name + MCP tool in --color-text-secondary
SYSTEM: provider badge (Jira / Salesforce / etc.)
STATUS: Status Badge component

Row expansion (click):
Reveals full AgentTraceEvent stream inline
Uses Trace Panel component
Detailed View shows full JSONB payload
```

-----

### Chat — modern restyle

The employee chat in the modern style, both themes, designed for dark and light and built in `packages/chat-ui` (web and desktop share it). A restyle, not a redesign: **no behaviour changed**, every control, flow and test id is as before, and anything added after the original designs were drawn (per-persona conversation groups, the "only you" skill marker (a Lock icon and the words "only you" on web and desktop; mobile still renders the 🔒 text), collapsible tool rows, ↻ Retry and the recovery line, file chips, the DEBUG switch, `stream_reset`, the consent and credential prompts) is restyled in place with the same rules.

- **Tokens only.** Every colour is a `--color-*` token or a `color-mix()` wash of one (one exception: the `/` picker and menus carry a plain `box-shadow` of black at low alpha, the shadow tokens being dark-theme values; it is a drop shadow, never a text or fill colour); no `rgba(255,255,255,…)` tints (they vanish on a light ground — the white tint is `--color-text-primary` washed, which flips with the theme). Gold used as text or an icon is `--color-accent-text`, never the fill `--color-warm-authority`; the ink on a solid gold fill is `--color-on-accent` (`--color-ink` flips to cream in light). Muted text (`--color-text-muted`) is not used on the chat surfaces — secondary text is. `--color-slate` is a core token with no light value: panels use `--color-chrome` (sidebar), `--color-surface` (cards) and `--color-surface-elevated` (menus, the `/` picker, dialogs). Borders are `--color-border-dark` (hairlines) and `--color-border-accent` (accent outlines, ≥3:1 in both themes).
- **Square corners** on every chat surface (bubbles, cards, chips, switches, status dots, avatars, buttons), 4/8/12/16/24/32 spacing; the screens in the next section are square too. The shared `ConfirmModal` takes the admin dialog's look (sharp, outlined danger button) through the `--confirm-modal-*` hooks in `packages/chat-ui/src/chat.css`; yes/no confirms stay modal.
- **Persona avatars** — one accent colour for all personas (decision 2026-10-08): a square, an accent wash (opaque over `--color-ink`, so a wash behind it never stacks), initials in `--color-accent-text` (JetBrains Mono), or the uploaded icon. The five-colour name-hash rotation and the non-token `--color-debug` are retired; personas are told apart by initials or icon. An unavailable persona is the same avatar at 40% opacity.
- **Shell.** Sidebar 272px on `--color-chrome`; header 48px (app name in uppercase mono, accent text — it truncates with an ellipsis, down to nothing, so at 390px it never runs into the switches; then the DEBUG and DETAILED switches, the user badge, the ws dot). The DEBUG switch (only with the grant) is the same square switch with `--color-info` as its on colour. The thread, the pinned persona strip and the composer share one centred 880px column.
- **Bubbles, shape A**: square, an 8px straight tail on the speaker's side. The user bubble is an accent wash with an accent border and a tail hanging from its bottom-right corner; the assistant bubble is a 3% text wash with a hairline border and a tail rising from its top-left toward the persona indicator (`chat-ububble` / `chat-abubble` in `chat-bubbles.css`, which `chat.css` imports and the Studio Assistant panel shares — pseudo-elements, so the one place inline styles do not reach; both fills are opaque over `--color-ink`). A reply after a consult has the tail on its first bubble only.
- **Composer.** Square attach, input and send; the input's focus ring is the accent border plus a 2px accent wash, its placeholder is secondary text (`chat.css`); the send button is the accent fill with `--color-on-accent` ink (disabled: a text wash with secondary ink). Attachment thumbnails and file chips are hairline squares; a thumbnail's ✕ is an opaque `--color-surface-elevated` chip. The `/` picker is an elevated panel with hairline row separators, the active row an accent wash with a 2px accent left border.
- **Composer height.** The field grows with the draft, line by line, up to 120px of text - about 6 lines at 13px (`maxHeight` 138 with `box-sizing: border-box`, the padding and border on top), then scrolls with the caret kept in view (`useAutoGrowTextarea`). It re-measures on every change of the text, a skill pick, a suggestion accept and a local-file insert included, and on a width change (re-wrap). An empty field is always one line - the ghost suggestion never grows it - and a send or clear returns it to one line. The Attach / Stop / Send buttons stay bottom-aligned, and a thread scrolled to its end stays pinned to the last message while the field grows. Mobile's `InputBar` (`multiline`, `maxHeight: 120`) already grows natively.
- **Prompt history.** The composer remembers what you sent: your own earlier prompts, across all your conversations, under the persona(s) selected in the composer now (the persona that answered a prompt is the one it belongs to; prompts of an automation run are not listed). Nothing is kept in the browser - the list is read from the server, which only ever returns your own.
  - **Walk (web, desktop), shell-style.** With the `/` picker closed, ArrowUp with the caret on the FIRST line puts the previous prompt in the box and ArrowDown with the caret on the LAST line walks forward; ArrowDown past the newest puts back what you had typed (and its skill chip). With the caret on any other line, or a selection, or a modifier held, the arrows keep their own meaning, so a multi-line message still navigates by line. After ArrowUp the caret is at the start of the recalled prompt (so ArrowUp keeps walking), after ArrowDown at its end. Typing, sending or switching conversation ends the walk. The text goes through `setInputText`, so it is kept per conversation like any typed text. Key precedence: the `/` picker's arrows and Enter first, then the suggestion ghost's Tab / right arrow / Escape, then the walk.
  - **Search.** Ctrl/Cmd+K in the composer (never the browser's own Ctrl+K) or the history button (a clock-arrow icon beside Attach, `aria-keyshortcuts="Control+K Meta+K"`) opens a panel above the composer in the `/` picker's style: a search field with `role="combobox"`, a `role="listbox"` of the newest prompts below it (two lines each, a "Skill: name" line when the prompt ran one), ArrowUp/ArrowDown move the highlight (`aria-activedescendant`, focus stays in the field), typing filters after a 200 ms pause, Enter picks, Escape or a click outside closes and returns focus to the composer. The result count ("3 prompts", "No prompt matches.", "Loading…") is in a polite live region. A pick replaces the composer text and does not send.
  - **Skills.** A recalled prompt that ran a skill gets its chip back only when the caller can still invoke that skill with the current selection (the `/` picker's own rows); otherwise it is plain text. The `/` picker itself is unchanged.
  - **Mobile.** A history button (🕘) beside Attach opens a bottom sheet: a search field and the same list; a tap fills the composer (with the chip when still invocable) and closes the sheet; the count is spoken once a search lands. There are no arrow keys on a phone.
- **Composer text per conversation (part 1).** Each conversation keeps its own unsent text: switching away and back shows that conversation's text, and one with nothing typed shows an empty composer. On web and desktop it is kept in the browser's local user settings (`composerText`, keyed by the signed-in user, then by conversation id - nothing is read or written until the user is known), so it survives a reload in that browser. It is plain text there; keyed by user, so another person on the same browser never sees it; **an explicit sign-out clears that user's kept text** (the header's Sign out). A session that expires keeps it, so the user gets it back after signing in again - not other devices or browsers (the server-side "Save as draft" is part 2). Text typed in **New chat** and left unsent is kept for the next New chat; a send clears the composer as before and carries nothing over (text typed in New chat while its first turn runs moves to the conversation it creates). A send clears that conversation's entry, emptying the field removes it, and deleting a conversation (here or in another tab) drops it. **Load skill** in New chat (or from a conversation with other personas) starts New chat empty and leaves the conversation being left untouched; loaded in place into a conversation with the persona it keeps that conversation's text. On mobile the text is kept per conversation for the life of the app (no local storage there) and cleared on an explicit sign-out (Settings → Sign out). If the browser refuses a write (storage full), the text is kept in memory for the session.
- **Save as draft (part 2).** In an open conversation, the composer text can be saved on the server as that conversation's draft, so it is there on another browser or device.
  - **Saving.** A small "Save as draft" button sits in the composer row next to Send. It shows only in an open conversation whose text is not blank, never in New chat; part 1 already keeps New chat's text in the browser. Ctrl/Cmd+S in the composer does the same on web and desktop. In the composer the shortcut never opens the browser's save-page dialog, even in New chat or with empty text; it saves only in an open conversation with text. On mobile the button is labelled "Draft", and there is no shortcut.
    - A successful save clears the composer: the text is the draft now, and the pill appearing is the confirmation. Screen readers hear "Draft saved. Select the draft to continue editing." The clear happens only for the conversation the save belongs to and only while the composer still holds exactly the saved text (text typed while the save was in flight stays), never after a send, and never for a save a newer one superseded. Focus stays where it is (the caret in the empty field; on mobile the keyboard stays up), the save button hides until something is typed, and saving a loaded draft again empties the composer again.
    - Saving again overwrites the draft: there is one draft per conversation, so at most one pill.
    - A failed save keeps the text (the composer is not cleared) and says "Couldn't save the draft. Your text is still here." A draft over the length limit shows the server's sentence instead: "That draft is too long to save (200,000 characters at most)."
    - When several saves happen quickly, the pill shows the latest one. If their requests reach the server out of order, the server can keep the earlier text, and the next read shows that.
    - Saving works while a turn runs.
  - **The pill.** It sits above the composer, with the attachment thumbnails, and has a dashed border (`1px dashed var(--color-text-secondary)`). Its label is "Draft: " plus the first 40 characters (whole graphemes where the platform supports it, so an emoji is never split), with line breaks collapsed and "…" when cut.
    - **Clicking it** replaces the composer's text with the draft's, without asking.
    - **Its ×** ("Discard draft") deletes the draft at once, and "Draft discarded · Undo" shows in the pill's place for 8 seconds (`DRAFT_UNDO_SECONDS`), announced to screen readers; Undo is a button and saves the discarded text back as the draft (a `PUT`), and the pill returns. The notice belongs to its conversation: a switch or a send drops it. If the Undo's save fails, "Couldn't restore the draft. Its text is back in the composer." shows and the text is appended below anything already typed, after a blank line, and focus moves to the composer; if the employee has switched away meanwhile, the text goes quietly into that conversation's composer, with no sentence. When the notice appears, focus moves to Undo (mobile: the screen reader's focus), and after a successful Undo to the restored pill, which is announced "Draft restored."; after a failed Undo it moves to the composer. These moves happen only when focus was lost with the control that unmounted (on web, focus is on the page body); an employee who has clicked into the composer meanwhile keeps their focus and is never interrupted, and each focus move is made once. The 8 seconds run even while Undo holds the focus the notice moved there itself (Enter works until they end). They pause only while the pointer hovers Undo, while the employee has moved focus onto Undo themselves (Tab), and, on mobile, for as long as a screen reader is on (its focus does not reach the app, so the notice then stays until it is acted on or dropped by a switch or a send); they restart in full when the hold ends.
    - The pill does not show on sidebar rows or in New chat.
  - **Lifetime.** The draft is text only, never files, and has no expiry. It stays until one of these:
    - a message is sent and kept in that conversation, from any device; the pill goes at once on the device that sent. A send the server refuses or takes back leaves the draft, and the pill returns on the next read;
    - a save over it;
    - its ×;
    - the conversation is deleted. A conversation found deleted on its re-read drops its pill.
  - **Other devices.** Another tab or device shows the draft the next time it reads the conversation, which happens on every switch to it. Nothing is pushed live.
- **Reopening the last conversation.** Reloading, or reopening the app, brings the employee back to the conversation they were last in, on every platform.
  - **Where it is kept:** each device remembers its own last conversation. Web and desktop keep it in the browser's local user settings, keyed by user; mobile keeps it in the app's secure store. Nothing is stored on the server, and nothing is pushed to other devices. Signing in as someone else never reopens the previous user's conversation, and an explicit sign-out forgets it (a session that expires keeps it, as for the composer text).
  - **What is remembered:** every switch, a conversation the first send just created, a branch from a run, and the conversation shown after a delete. A blank **New chat** the employee opens is remembered too, so a reload reopens New chat. A conversation deleted **elsewhere** (another tab or device) moves the open page to New chat **without** remembering that: the remembered id is forgotten only if it was the deleted one, so a reload opens the newest conversation, as for a page that was closed, and never overwrites what another tab remembered. A delete done on this page remembers what it shows next.
  - **When it can't be opened:**
    - If the remembered conversation was deleted while the page wasn't looking (its read is a 404 or 403), the most recent conversation opens, as before, and the stale id is forgotten.
    - If it exists but is older than the 50 the sidebar loads, it is fetched directly.
    - Any other read error (a server error, a dropped connection) opens the most recent conversation **without** forgetting or replacing the remembered id, so the next reload tries it again. The next conversation the employee actually picks is remembered as usual.
    - A first visit, with nothing remembered, opens the most recent conversation, exactly as before.
  - **Behaviour on reopen:** reopening marks the conversation seen, as clicking it does. The restore happens after the first render (the page's server HTML and first client render agree), and the most recent conversation is never shown first when something is remembered. The conversation id is not put in the URL.
- **Switching back to a conversation.** A conversation already opened in this session paints at once when the employee switches back to it, with no "Loading conversation…". It shows what they last saw there, including a reply that finished while it was open. The client then re-reads the whole conversation in the background and swaps the result in. While that read is in flight the employee can type and attach, but **Send is held**: the button is disabled, Enter does nothing, and an automation run's ↻ Retry / Continue are held too. The disabled button's title and accessible description read "Refreshing this conversation. You can send when it finishes.". If the read fails, it is retried after 1 s, 2 s and 4 s, then every 10 s, with the paint and the hold kept; after 3 s of failures the reason reads "Can't refresh this conversation. Retrying…". A 404 or 403 is final: the conversation is cleared from the screen, as for a conversation never opened. A conversation never opened in this session, and one this session just created, load exactly as before. The cache holds the last 10 conversations opened (least recently opened dropped first), in memory only. It is cleared on sign-out and when the signed-in user changes, and a deleted conversation (here or in another tab) is dropped. On mobile the same rules apply, with the reason as the send button's accessibility hint.
- **Trace panel.** A hairline box, 28px header, mono 11px rows with lucide line icons (12px, `aria-hidden`; the row text is unchanged) in token colours (accent for routing, success/error for outcomes, `--color-info` for clarification and consults, secondary for tool calls — `--color-trace-*` are retired from chat).
- **Icons.** Line icons from `lucide-react` (1.8 stroke, `aria-hidden`; the button keeps its accessible name): FilePlus (attach; a file with a plus, replacing the paperclip — decision 2026-10-21), ArrowUp (send), Star (pin, filled when pinned), TriangleAlert (consent card), Lock ("only you"). No emoji or symbol glyph stands in for an icon, since hosts without an emoji font draw a missing-glyph box.
- **Settings menu.** An elevated panel (288px) opening with the Theme segmented control (icon and label: System / Dark / Light), a hairline, then Tokens, Automations and Sign out as 34px rows.
- **Contrast.** `apps/web/e2e/chat-contrast.spec.ts` samples every visible text node, in both themes (all ≥4.5:1), on: the new-conversation picker; the expanded persona card (its four sections, the three **+** buttons and an automation with its thread rows, plus Tools); the settings menu; the `/` picker, and with a restricted skill on the active row; a thread with the trace collapsed and expanded; the DEBUG turn with its payload `<details>` open; composer attachment thumbnails; the saved draft pill; a file card from `download_file`; the title-generated system note; the tool-limit pause, the credential prompt and the inline consent card (server frames injected over a proxied `/ws/chat`); a delivery thread (DeliveryThreadStrip and RunDivider); the persona re-pick panel; the persona card's "Couldn't load results."; and the disconnected-socket banner with its Reconnect button. Not probed: the consult divider and the environment start lines (they need a live consult or sandbox), and the desktop shell. The remaining chat screens are in the next section.

### Chat — remaining screens, modern restyle

The sign-in, tokens, automations, automation-detail, teach-skill and states screens, restyled in place in `packages/chat-ui` and `apps/web`, both themes, behaviour unchanged (every test id, accessible name and handler as before). Same rules as above: tokens only, square corners (spinners stay round), secondary text is `--color-text-secondary`; `--color-text-muted` (also ≥4.5:1 in both themes) is kept only where it already was (the password toggle's border and the confirm dialog's close glyph) and is the light value of the composer's dim greys; gold text is `--color-accent-text`.

- **Shared controls.** `chatControlStyles.ts` draws the original design's `.btn` (primary gold with `--color-on-accent` ink; secondary and ghost with a `--color-border-dark` outline; danger OUTLINED in the error colour, never a solid red fill with white text) and `.pill` (10px/600, tinted 1px border, no wash behind it: the dark wash measured 3.9:1). `.chat-field` in `chat.css` is the text field (4% text wash, hairline border, the composer's focus ring).
- **Login and setup.** 400px card on `--color-surface` with a `--color-border-dark` border; fields 40px; the gold Sign in / Sign in with SSO buttons 44px; the dev-bypass note and button are `--color-warm-authority` washes with `--color-border-accent` (the raw `rgba(…)` values are gone). The setup page, signed-out, error boundary and backend-unavailable pages use the same tokens with no hex fallbacks; the error boundary's technical details sit in a field-style box.
- **Connected Integrations** keeps its modal (the full-screen move comes with the other typed-input dialogs): cards on `--color-surface`, status as pills, scopes as secondary chips, Replace/Disconnect as secondary buttons (`CredentialForm` is shared, so its restyle also applies to the admin's `OwnAdminCredentialInline`), the inline "Disconnect this integration?" confirm with an outlined danger button (this closes the white-on-error contrast carried).
- **Automations** list, the inline name prompt (an accent-washed box), the persona picker, rows (pill status, square switch, Open/Run now/Delete), the detail screen (pills, params form, steps, run history) and the new-automation strip: the admin tokens in a centred column, header 48px on `--color-chrome`.
- **The automation composer** (board, canvas, config panel) keeps its own `--color-composer-*` palette, now theme-aware: tokens.css gives each one a light value (core tokens where they exist; the violet logic hue is the one fixed set), and the dim/faint/ghost greys of the dark palette were raised to clear 4.5:1 (they were 4.1 down to 1.7:1) and now step down strictly (dim-2 > dim > faint > ghost); `tokens.contrast.test.ts` gates every composer text token on every composer fill. Gold used as text reads `--color-composer-accent-text` (the dark gold; `--color-accent-text` in light, since the light accent is a fill), and text on a danger fill reads `--color-composer-danger-ink`. Nothing consumes `composerColors` (mobile and Electron read `colors`/`lightColors` only), so the light composer values are web-only; a test asserts every composer token has a light override in both light blocks. The admin portal's blueprint composer renders this same component and follows the admin theme.
- **Teach a skill:** 680px column, fields as `.chat-field`, the tools checklist with read-only / read-write pills, the uppercase Create skill button.
- **Phone-width header.** Below ~420px the brand text truncates before the DEBUG switch; the switches and badge keep their size. The test runs at 320, 390 and 768px in both themes and asserts the stored theme is still on `<html>` after sign-in (ChatScreen starts the sidebar expanded and applies the stored or narrow-screen collapse in an effect, so the first client render matches the server's HTML; reading `innerWidth` in the initialiser used to trigger a hydration mismatch whose recovery dropped `data-theme`).
- **Contrast.** The same probe, in `apps/web/e2e/chat-contrast.spec.ts`, also samples (≥4.5:1, both themes): login, a login error, setup, a setup error, signed-out, Connected Integrations (every row state, an open credential form, the disconnect confirm), the Automations list, persona picker and name prompt, an own automation in the composer (board and canvas, plus the armed add card with the block picker, a dirty draft's EDITING label, the step config panel and the discard confirm), the new-automation strip, an enabled blueprint (params form, detail, a finished run, edit), and Teach a skill; the persona card's personal skill row is in the persona-selected sample, but the probe reads text nodes only, so the lock and pencil icons are not measured (both use `--color-text-secondary`, which passes as text in both themes). Backend-unavailable runs when `E2E_UNAVAILABLE_URL` points at a web app whose backend is down. Not probed: the root error boundary (it cannot be raised from a browser test). `E2E_CONTRAST_REPORT_ONLY=1` reports failures without failing the run.

### Web chat — Conversation persona selection (required)

> Made **required**, which removed the "Automatic" mode and the pinned/scoped distinction. Shared components in `@collhive/chat-ui`/`@collhive/chat-core` — Electron inherits automatically; mobile has its own picker with the same rules (below). Backend: `ARCHITECTURE.md` §Required persona selection.

**"Start a conversation — choose who to talk to" (`PersonaSelector.tsx`).** Shown in place of the plain welcome-message text, exactly when the composer has no conversation selected yet and no turns exist (`selectedId === null && turns.length === 0`); an existing-but-empty conversation keeps the plain message, since its selection is already fixed. Centered column: "Start a conversation" (22px, 600 weight) / **"Choose who to talk to."** (13px, secondary) / the tenant's configured `welcomeMessage` if set (12px, secondary — predates persona selection, not part of the original design) / a responsive card grid, one card per persona from `GET /api/personas` — **only the personas the employee is connected to** (and that are enabled), in the server's order, never re-sorted; **there is no "Automatic" card** / the explainer, **verbatim**: *"Pick one or several — `{appDisplayName}` routes each message to the right skill among the personas you pick."* Each persona card: a `PersonaAvatar` (uploaded icon, or two-letter initials on an accent wash — one accent colour for every persona, see "Chat — modern restyle" below), name, and `"{skill_count} skill(s)"` (the skills the persona offers the caller). A selected card shows a gold border + tint + a ✓ badge (top-right); clicking a card toggles it (multi-select). Selection state (`selectedPersonaIds`, in `useChatEngine`) is client-side only until the first message is actually sent.

- **Zero personas.** The grid and explainer are replaced by one line: *"You're not connected to any persona yet. Ask your administrator to connect you."*
- **Exactly one persona is pre-selected** (`defaultPersonaSelection`, `@collhive/chat-core`) — the caller has no real choice. Re-applied after every "+ New", since `conversation_created` clears the pending selection. With several personas nothing is pre-selected.
- **The composer stays typable while a turn is in flight.** While a turn streams, or is paused for an OAuth consent or a credential (`isTurnInFlight`), the textarea stays enabled so the next message can be drafted. Send and attach stay disabled (`canSend`), plain Enter is ignored (it neither sends nor adds a line break; Shift+Enter still adds one). The textarea is disabled only while the socket isn't open (placeholder *"Connecting…"* while it connects or reconnects) or the conversation is persona-blocked (the notice below). When the turn completes, focus returns to the textarea with the caret at the end, but only if focus is on the page body or already inside the composer row: it never steals focus from elsewhere, and a caret already in the box stays where it is. (`ChatScreen`'s `inputEnabled` vs `composerEnabled`; web + desktop.)
- **A new conversation's first message can't be sent until a persona is selected** (`isPersonaSelectionMissing`): the Send button is disabled and Enter doesn't send (Shift+Enter still adds a line), but typing stays enabled so the user can draft while choosing. The composer placeholder says why: *"Choose who to talk to above…"*, or *"No persona to talk to yet"* when the caller has no persona at all (once the list has loaded). An existing conversation never blocks on this — its selection is fixed server-side.

**Sending the first message** includes the selection as `persona_ids` on the WS frame (`ChatConnection.send`'s 5th argument) — the server validates it against the caller's connected, enabled personas and persists it into `conversation_personas`. The instant `conversation_created` arrives, `selectedPersonaIds` is cleared client-side — from then on the selection lives server-side and is read back via `ConversationDetail.personas`, never re-sent. Clicking "+ New" also clears any leftover pending selection (then re-applies the single-persona pre-selection).

**Server refusals are shown as the turn's error, using the backend's own text** (WS error frame `code: "persona_required"`): a first frame with no selection — *"Choose a persona to start a conversation."* (unreachable from the UI, which blocks the send, but kept for other clients); a turn in an existing conversation with no persona the user can still reach — *"This conversation has no persona to talk to. Pick a persona to continue, or start a new conversation."* when it never had one (an unpinned automation delivery thread), *"This conversation is an automation's run record and is read only. Start a new conversation to talk to one of your personas."* in an automation's monitoring conversation, *"None of this conversation's personas is available to you any more. Pick a persona to continue, or start a new conversation."* when its personas all dropped out. **The composer never lets the user get there:** when the open conversation's selection chips are empty or all `available: false`, the composer (text, send, attach) is disabled and an inline notice replaces the placeholder and shows above it — *"This conversation has no persona to talk to — pick a persona to continue, or start a new conversation."* or *"None of this conversation's personas is available — pick a persona to continue, or start a new conversation."* (`conversationPersonaBlock` in `@collhive/chat-core`; web/desktop `ChatScreen`, mobile `InputBar.blockedNotice`). The server refuses such a turn before storing anything, so no message or error reply piles up.

**Re-pick a persona.** Beside the notice, a small outlined gold button **"Pick a persona"** (`REPICK_ACTION_LABEL`; `data-testid="persona-repick-open"`) — shown only on a dropped-out conversation or an unpinned delivery thread (`blockOffersRepick`), and only while the caller has at least one connected persona to pick. **An automation's monitoring conversation** (`ConversationDetail.is_monitoring`) — its run record — is read only: the composer is disabled with *"This conversation is an automation's run record and is read only — start a new conversation to talk to one of your personas."* (`MONITORING_NOTICE`) and no button. It opens `PersonaRepickPanel` directly above the composer: the same `PersonaSelector` cards over the same list (`GET /api/personas` — the caller's connected, enabled personas), headed **"Pick a persona"** / *"Choose who to continue this conversation with."*, multi-select, nothing pre-selected, then **Cancel** (outlined) and **Continue** (gold; disabled until at least one persona is picked; reads "Saving…" while the request runs). Continue sends `PUT /api/conversations/{id}/personas` (`usePersonaRepick` in `@collhive/chat-core`, shared by web/desktop and mobile); on success the conversation is re-read, its chips flip to available, the first selected persona's Workforce card opens, the notice and panel disappear and the composer re-enables — the earlier turns and their persona pills stay exactly as they were, and the next message is a normal turn in the same conversation. A 409 (the selection became usable again meanwhile, e.g. an admin re-enabled the persona) closes the panel and re-reads the conversation the same way; a 422 keeps the panel open with the server's *"One of the selected personas is not available to you."* in red above the buttons; any other failure shows *"Could not update this conversation's personas. Try again."* Cancel closes the panel and leaves the conversation blocked. Mobile renders the same flow with RN primitives: the button sits at the end of `InputBar`'s notice row (`onRepickPress`, offered per `canOfferRepick` in `personaPickerUtils`, never on a monitoring conversation), and `PersonaRepickPanel` reuses `PersonaPicker` with the re-pick heading, above the input bar. A stale pick of a persona the user is no longer connected to is refused as `invalid_input`, *"One of the selected personas is not available to you."*

**No selection strip above the composer.** The composer sits directly under the thread. Before the first send the picker itself is the feedback (it fills the empty conversation and marks each pick `aria-pressed`); once a conversation exists, its persona is shown by the answer's persona pill and by the open card in the Workforce sidebar. A persona that has become unavailable while the conversation still has others is not marked anywhere (the turn routes among the reachable ones); when none is reachable the disabled composer's notice (above) says so, once.

**Conversation-list persona chips (`ConversationListItem.tsx`).** A conversation carrying a non-empty `ConversationSummary.personas` replaces its plain `"{N} messages"` line with overlapping persona avatars (14px, `margin-left: -4px` on every avatar after the first) followed by `"· {N} messages"`; a conversation with no selection (only one created) keeps the plain line. Read-only — a conversation's selection can't be changed from the list; the only change is the in-conversation re-pick above, offered only while no selected persona is usable. An unavailable chip is dimmed (40% opacity).

**Mobile (`apps/mobile`).** A new conversation's empty state shows `PersonaPicker` — the same "Start a conversation" / "Choose who to talk to." / connected personas as pressable cards (name with a "✓ " prefix when selected, and `"{N} skill(s)"`) / the same explainer, and the same zero-persona line. Same rules via the shared `@collhive/chat-core` helpers: the only persona is pre-selected (also after "New"), and the composer (`InputBar`'s `sendBlockedHint`) disables the send button and the return key and shows the same two placeholders while a new conversation has no selection; typing stays enabled. Mobile has no selection strip.

**e2e coverage** (`apps/web/e2e/`, shared mock LLM): `persona-selection.spec.ts` — one connected persona is pre-selected with no Automatic card and its turn routes; an unconnected persona is offered nowhere (API or picker) until connected; with several selected, the routing enum is exactly the selected personas' skills; a disconnected persona shows "(unavailable)" on its conversation. `route-by-persona.spec.ts` — an admin connects the user to a persona, it is pre-selected, the message routes to its skill and the persona answers; with two connected personas nothing is pre-selected and sending is blocked until one is picked.

**Deviation from the original design:** no `"· N automations"` on a picker card — the card shows only `"{skill_count} skill(s)"` (the Workforce sidebar carries the automations count, see the Workforce sidebar Running section).

-----

### Chat — Handoff

> the chat-UI half of the `consult_persona` handoff (the backend built the first-party tool, its guards, and the `persona_consulted` trace event — see [ARCHITECTURE.md §Handoff](ARCHITECTURE.md#handoff-consult_persona)). Shared components in `@collhive/chat-ui`/`@collhive/chat-core` — Electron inherits automatically. **Behaviour details** (see the individual paragraphs below): a refused second handoff attempt no longer overwrites a completed first one; the divider is a normal-view element, not detailed-view-gated; the chip is a thread-level sibling of the bubble(s), never nested inside one; the divider survives reload; a same-persona-twice reducer test pins the reducer; a locked_off wire-security test covers `skill_selected`/`llm_response_payload`; the divider is genuinely centred, not flush-left; and the persona PILL is a normal-view element too.

**Three surfaces, two gates — do not conflate them.** (1) The **divider chip** (`ConsultDivider.tsx`) and (2) the **persona pill** (`PersonaIndicator`, via `Turn.persona`) are BOTH normal-view elements: the divider is driven by a dedicated `consult` WS frame, the pill by a dedicated `routed` WS frame — `backend/api/chat.py::_send_trace_frame` sends both unconditionally, for every `persona_consulted`/`group_routed` event **regardless of `detailed_view_mode`**. Their payloads are exactly `PersonaConsultedPayload`'s keys (`target_persona_id`, `target_persona_name`, `target_skill_id`, `status`, `tool_calls`) and `RoutedPayload`'s persona fields (`persona_id`, `persona_name`, `persona_icon_url` — the routed `skill_id` stays on the gated trace row) respectively — persona names and opaque ids, never a skill name, which the redaction rule permits showing unconditionally. (3) The **trace line** underneath (`TracePanel.tsx`'s `persona_consulted`/`group_routed` case arms) stays exactly as detailed-view-gated as every other trace row — it reads the ordinary `trace_event` frame, still subject to `_should_stream`/`detailed_view_mode`. A `locked_off` deployment therefore shows the divider on every handoff turn AND the persona pill on **every** assistant turn (the pill is not handoff-scoped — `group_routed` fires on every routed turn; this is a deliberate widening of what a locked-off deployment discloses, persona names only, permitted rule), but never the trace line; a `locked_on`/client-opted-in deployment shows all three. Before that, the pill was still built from the gated `trace_event` frame alone — a `locked_off` deployment showed "consulted Finance" on the divider with a dark, unlabelled pill, since nothing told the reader who was actually answering. This was the handoff milestone's own requirement ("visible — not an invisible transfer") extended to its logical conclusion: the identity of who answers is no less a normal-view fact than the fact that a handoff happened at all.

**Mid-turn divider chip (`ConsultDivider.tsx`).** Renders the original design's centred "consulting `<Persona>`…" pill (the same repeat/exchange glyph, `var(--color-info)`) the instant a `consult` frame with `status="started"` arrives (`useChatEngine.ts` records it as `Turn.consult`, snapshotting `responseText.length` at that moment as the pre/post split point). `MessageBubble.tsx` renders the chip as a **thread-level sibling of the bubble(s)**, never nested inside a bubble's own border (the pre-fix build had nested it inside the single response bubble, which the original design and the handoff milestone's own rule both contradict): when the outer persona streamed text before the handoff (`splitAt > 0`), it renders TWO assistant bubbles — the pre-consult text, then the chip, then a second bubble carrying the post-consult text and everything else (trace panel, tool images, loading/consent states) — the second bubble continues the SAME turn with no second persona pill (I6, below); when `splitAt === 0` (the overwhelmingly common case today — the outer persona's tool round leading up to a `consult_persona` call is never streamed, and neither is the consulted persona's text — only the answering persona's final answer, after the handoff), it renders the chip followed by a single bubble. The split is computed generically rather than hardcoded so a future architecture change that streams pre-consult text is handled for free, without a second implementation. Stays visible once resolved — it is a structural marker of where the handoff happened in the turn, not a spinner that disappears: `"consulting X…"` (live) → `"consulted X"` (success) → `"consult with X incomplete"` (`limit`/`error`) → `"consult with X denied"` (`rbac_denied`, not reachable in practice — see below), where `X` is the payload's `target_persona_name` — the persona the target skill was attributed to. **Interrupted rule:** a `"started"` event with no terminator by the time the turn itself ends (any status other than `pending`) renders as `"consulting X… interrupted"` in `var(--color-attention)` — the one reachable cause today is an OAuth-consent escape mid-consult (`OAuthConsentRequired`/`OAuthTransientError` propagate out of the whole turn with no terminal `persona_consulted` event; the popup flow **replays the turn from scratch** rather than resuming it, so this consult never gets a second chance to resolve). A guard-refused consult (an access denial — no connected persona offers the target skill any more — or the FIRST handoff of a turn hitting the budget — never reachable in practice since the budget is 1, but handled the same way) writes only its own terminal event, never a preceding `"started"` — no `Turn.consult` is ever created for it, so **no divider renders at all** for a handoff that never started; the denial is still visible via the trace line below (when detailed view is on), reading `traceEvents` directly rather than the divider's own state.

**A SECOND, refused handoff never overwrites the first, completed marker (a correctness fix).** `MAX_HANDOFFS_PER_TURN` is checked BEFORE any `"started"` event is written (`backend/agents/groups/base.py::_check_consult_guards`), so the handoff-limit denial fires only on a SECOND consult attempt in the same turn — one that already has a completed FIRST marker sitting in `Turn.consult`. (correcting this paragraph's original wording: the second attempt need not target a DIFFERENT persona from the first — the backend's own pinned sequence, `test_consult_second_attempt_in_one_turn_refused`, is the SAME persona twice, since that test's world has only one grantable target. `started(X) → success(X) → limit(X)` is the real reachable shape, not just `started(Finance) → limit(Legal)`.) The pre-fix reducer applied ANY terminal `persona_consulted` event to whatever marker already existed, so either sequence rendered the divider as "consult with X incomplete" with `toolCalls` reset to 0 — describing the wrong outcome, same-persona or not. Fixed: a terminal event updates the marker only when it targets the SAME target as the current marker — the same persona AND skill (`personaId` + `skillId`, from `target_persona_id`/`target_skill_id`; `groupId` before) — AND that marker is still `"started"` — otherwise (different group, or already terminal) it is dropped, exactly like a guard-refused FIRST attempt (no marker exists yet) is dropped. Both conjuncts are load-bearing: the target match alone protects a different-target refusal, but only `status === "started"` protects a same-persona one (a reducer test pins this — an earlier test used a different persona, which the target-match conjunct alone already satisfies, so it never actually exercised the `status` conjunct). The SAME reduction rule (`applyConsultEvent` in `useChatEngine.ts`) is shared between the live `consult`-frame handler and `hydrateTurns` (the reload paragraph, below), so the two can't drift into different answers for the same event stream.

**Per-turn persona pill.** Reuses the existing `PersonaIndicator` component unchanged, but its data source changed later: `Turn.persona` is now set from the dedicated `routed` WS frame (see "Three surfaces, two gates" above), not from the gated `trace_event` frame — the `trace_event` handler's `group_routed` case arm no longer touches `Turn.persona` at all, to avoid double-applying the same fact from two frames under detailed view. The pill is built straight from the frame's `persona_name`/`persona_icon_url` (`personaFromRouted`) — no lookup through the skill-groups list any more (the engine no longer fetches `GET /api/skill-groups`); it shows the persona the routed skill ran under. I6 ("the relayed answer never shows the consulted persona's pill") still holds structurally: `Supervisor.run` emits exactly one `group_routed` event per turn, before any consult can happen; a nested `PersonaSubagent.run()` for a consult never emits its own `group_routed`, so there is nothing for a `persona_consulted` event, of any status, to overwrite. Pinned in `useChatEngine.consultPersona.test.tsx`.

**Trace line (`TracePanel.tsx`'s `persona_consulted` case arm).** Previously fell through to the raw `persona_consulted` slug; now renders the original design's exact line: `"consult_persona → {target_persona_name} · rbac ok · {N} tool call(s) · your grants apply"` on `status="success"`. A denied consult (`status="rbac_denied"`) renders as just `"consult_persona → {target_persona_name} · rbac denied"` — no tool-call count, no "your grants apply" — since the payload never carries a skill name (the redaction rule) and there is nothing else to show; colored `var(--color-error)`, like every other denial line in the panel. `"error"` renders its own short outcome line, also in the error color; `"limit"` renders `"… · budget reached"` (deliberately neutral: the payload carries no `reason` field, so the line can't say WHICH budget was hit — the per-turn handoff limit or the nested run's own shared tool-call cap — without guessing); `"started"` renders `"… · in progress"` while live. Only visible when `detailedView` is on (unchanged — `TracePanel` is gated exactly as before; this change added a case arm, not a new gate — see the "three surfaces, two gates" paragraph above for how this differs from the divider chip and the pill).

**Reload rebuilds the same divider.** `hydrateTurns` now folds the SAME `applyConsultEvent` reduction over a turn's persisted `persona_consulted` trace events (returned in full by `GET /api/conversations/{id}` regardless of detailed-view mode — there is no gating concern on reload, unlike the live `trace_event` WS frame) to rebuild `Turn.consult`, so a conversation reload shows the identical divider a live turn showed. `splitAt` is always `0` on reload (the pre-consult streaming position isn't part of the persisted record) — matching the value that already dominates in practice live.

**Deliberately not built:** a distinct visual treatment for the divider's "resolved" vs. "live" state beyond the label text/color change above (no spinner, no animation) — the original design draws one static frame and doesn't specify motion, and `TracePanel`'s own "working…" pulse already covers the general "a turn is still in progress" signal.
### Chat — Workforce sidebar

> Shared components in `@collhive/chat-ui`/`@collhive/chat-core` — Electron inherits automatically, zero `apps/` changes needed (mobile is, out of scope). Builds the Personas+Skills half of the original design's left rail; the Running/Deliveries half came later.

**Chat sidebar collapse and narrow windows (`ChatScreen.tsx`, `ConversationsSidebar.tsx`).** The sidebar is a flex column, 272px expanded, or a 28px rail holding only the `›` button. On load it takes the stored `sidebarCollapsed` setting, else collapsed when `window.innerWidth < 768` (`getSidebarCollapsed()`, read in an effect). `‹` / `›` toggle it (`aria-label` "Collapse sidebar" / "Expand sidebar"). On a window 768px or wider the choice is stored; **under 768px (read at the press) it is for this session only and is never stored**, so a phone load starts collapsed by the width rule - unless a choice stored at 768px or wider in the same browser (a landscape phone, a rotated tablet) still applies.
- **Choosing on a narrow window folds the sidebar.** When the window is under 768px wide *at the moment of the choice*, choosing a conversation (a persona card's conversations, a group, the Workforce lists, a history entry, a delivery that opens its conversation, "open thread" in an automation's view) or **+ New** or **Load skill** collapses the sidebar to the rail, so the thread is not covered. Focus moves to the rail's `›`, not the composer, so a phone's keyboard does not cover the thread just opened - except after **Load skill**, which keeps focus in the composer because the employee is about to type. `›` reopens the sidebar.
- **The fold is not stored.** It never writes `sidebarCollapsed`, so a desktop window is unaffected on its next load. At 768px and wider a choice leaves the sidebar exactly as it was. A resize or rotation does not fold or unfold it.
- A conversation removed from another tab (the `conversation_deleted` frame) is not a choice and does not fold it.
- The mobile app's conversations panel already closes on a choice and on New (`ConversationsPanel`).

**Personas section (`ConversationsSidebar.tsx` → `WorkforceSection.tsx`).** (there is no Conversations list below it: every conversation lives in a persona group, see "Chat — conversations by persona" below.) One row per persona the employee is connected to (`GET /api/personas`). **Each card is its own toggle (decision 2026-10-26): any number may be open at once, and none open is valid.** A collapsed row (`aria-expanded=false`, "Expand persona <name>") opens its card; the open card's header (avatar, name, subtitle) is a button (`aria-expanded=true`, "Collapse persona <name>") that closes it. Keyboard focus moves to the replacing button either way. Combined and "Other" groups share the same open set and the same toggle ("Expand group <name>" / "Collapse group <name>"). Sidebar width is 272px expanded (248px in the original design; earlier 200px).

- **Tools (`WorkforceToolsSection.tsx`).** **Shown only when DEBUG is available and on (decision 2026-10-26)** — `me.can_debug && debugView`, the same pair as the chat header's DEBUG switch; otherwise not rendered at all (no DOM, no gap), and turning DEBUG off removes it from an open card at once. A stored `debugView` without the grant shows nothing. This is a declutter, not access control: `GET /api/personas` still returns `servers` (the `/` picker's "+N extra tools" label reads them). Last on the expanded card (it was above Skills before): a `TOOLS` heading that is a toggle button (▸ chevron, rotated 90° when open; `aria-expanded` + `aria-controls`; a 2px `--color-warm-authority` focus ring on keyboard focus), **collapsed by default**. Whether it is expanded is remembered per persona in this browser's local user settings (`expandedPersonaTools`, `@collhive/chat-core`); unreadable storage means collapsed. Expanded, it lists one line per server the persona attaches — the server's display name, then its tools in monospace, comma-separated (`EmployeePersona.servers`, `GET /api/personas`; servers and tools by name). A tool the caller's security profile denies, or their own per-user credential cannot see, is struck through with `(restricted)` and the title "Not available to you" — the persona's run is not offered it. Omitted entirely when the persona attaches nothing. These are what the persona works with on every turn; Skills, above it, are what the employee can add to one turn.
- **Expanded persona (`WorkforcePersonaCard.tsx`).** Avatar + name + `"{N} skills"` — `N` is the count of `GET /api/skills` rows whose `persona_ids` include this persona (**a skill is listed under every connected persona that offers it**, not under its backing group's persona), computed from the same list that's actually rendered below (keeps the number and the rows it labels consistent). `EmployeePersona.skill_count` (used by `PersonaSelector`'s picker cards) is the server-side count of the same set — what the persona offers the caller — so the two agree. While `GET /api/skills` is still in flight, the sub-list shows a neutral `"Loading…"` instead of `"No skills yet."` — the empty-list state is otherwise indistinguishable from "this persona genuinely has none." A Skills sub-list — every skill, the caller's personal ones first (replaced the old "first 3, then `+ N more`" fold with a collapsible section, see "The persona card's sections" below). Its header carries a **+** that opens Teach a skill in the main panel (the sidebar and this card stay put); the Automations section's **+** opens the new-automation screen (`AutomationNewScreen`; its "build your own" bridges into `AutomationsScreen`, the screen the settings menu's "Automations" item opens). Both **+** buttons are always shown on every listed persona (the `selectable` gating was removed: every listed persona is a connection the caller can use), as small secondary-text buttons with no tint (the app never tints the teach affordance; the original design's `.teachbtn` tint only marks what a given page is about). "+ Teach a skill" and "+ New automation" are no longer rows in the Skills list.
- **Collapsed persona (`WorkforcePersonaRow.tsx`).** Avatar + name + `"{N} skills"` + the persona's activity dot (below; it replaced the always-green "Reachable" square, which carried no information since `GET /api/personas` lists only connected, enabled personas). The conversation-chip `available: false` dimming is unrelated and unchanged. Carries `aria-label="Expand persona <name>"`: `PersonaSelector`'s "Start a conversation" picker renders its own button with the same bare persona name, so a plain-name accessible name would be ambiguous between the two.
- **Which persona starts expanded.** The first persona of the currently open (or being-composed) conversation's selection, if any — using a three-state precedence (live picker selection before the first message → the `conversation_created` frame's carried selection while the first turn is in flight → `ConversationDetail.personas` otherwise). None expanded when there's no such selection. Whenever that target changes (switching conversations) its card is **added** to the open set — nothing else closes; a card the user closed stays closed until the target next changes. Not persisted across reloads.
- **The persona card's sections (decisions 2026-10-27; reworked, decisions 2026-11-19).** Top to bottom: the header (avatar, name, subtitle, the dot), then four toggles, each a `WorkforceCollapsibleSection`:
  1. **Recent conversations** — open by default. One list of the persona's group `p:<id>`: the 10 newest (pinned first, as the group is ordered), then the group's paging ("Show all", load more) and its delete-all (right-aligned in the list's first row; there is no inner "Recent conversations" / "Earlier" label). It replaces the old Recent block and History. Automation RESULT threads (a conversation a run delivered into; `automation_run_id` set, a run log excepted) are **not** listed here — they appear under their automation — and neither are **run logs** whose automation is on this card (they are the automation's "Run log" row). A run log whose automation is not on the card (a dormant own automation, listed in "Other conversations") is not affected and stays an ordinary row there. The header count and "Show all" use the group's `delivery_count` and `run_log_count` (`total - delivery_count - run_log_count`), and a page of the group holds its page size of non-delivery conversations, with at most that many of the newest delivery threads interleaved before them riding along (the rest are skipped, never the page's end), so the list is never short however often an automation runs, and the count never lies. The header's **+** (accessible name "New chat with <persona>") starts a new chat with this persona alone selected, through the leave guard like New chat. Empty: "No conversations with this persona yet."
  2. **Automations** — open by default; header count = the automations; **+** ("New automation on <persona>") opens `AutomationNewScreen` on this persona. One block per `persona.automations` entry (the blueprint instances, then the caller's own): **the automation row** — the dot, the name and the next run or "paused" — whose click ALWAYS opens the automation's own page (`AutomationInstanceScreen`: schedule, Pause, Edit, all runs), even when its thread is the conversation already open; and **its result threads, indented below it**: each distinct delivery conversation of its recent runs, newest first, at most 3, labelled with its LAST run's date and status (`✓`, `failed`, `running`, `paused`; "· cut off" when steps were cut), with the conversation's activity dot when it has one. A click opens the thread; the row is shown selected (and `aria-current`) while it is the open conversation. A `single`-mode automation therefore shows one thread row. A recent run that left no thread (for instance it failed before delivering) is a row of its own that opens the automation's page. **After the result threads, an automation that has a run log lists one more row, "Run log"** (the clock-in-circle icon, the conversation's activity dot, `aria-label` "Open the run log of <automation>", `persona.automations[].run_log_conversation_id`): it is outside the 3-row cap, counts toward no total, opens the read-only monitoring conversation and is shown selected (and `aria-current`) while that conversation is open. The persona header's aggregate dot still counts the run log. The row is a plain button: a run log that was pinned loses its pin marker here, and pin, rename and delete are not offered on it while its automation is on the card (as for result threads). The server rules are unchanged (delete-all and the pin-keeping delete still skip run logs). The card matches the group's own monitoring row to the automation by `automation_id`, falling back to `run_log_conversation_id`, so a run log created by a first run appears at once, before the personas list refetches. The separate "Recent runs" section is folded in here; "Show all" for an automation is its page's run history. The rows come from `GET /api/personas/{id}/history` (the caller's own instances of the persona's attached blueprints AND the caller's own automations on it, at most 10 runs of each); the sidebar's run-settled refetches feed it. With no automations the section stays, reading "No automations yet." with its **+**. A failed history read shows "Couldn't load results." with **retry**.
  3. **Skills** — open by default; every skill, personal ones first, with the `invoke with /` hint. Its header **+** ("Teach <persona> a skill") opens Teach a skill on this persona through the leave guard, replacing the old "+ Teach a skill" row. "+ New automation" left this section.
  4. **Tools** — last (reverses 's "Tools before Skills" on purpose), DEBUG only, same gate and own collapse as before.

  The **+** buttons are separate buttons from the toggle (clicking one never collapses or expands its section), always visible (not hover-only, which fails on touch), 20 px, secondary text with no tint, each with an accessible name and a `title`. Each collapsible header is a `<button>` with `aria-expanded`/`aria-controls`, a rotating chevron and the section's count; the list stays mounted and hidden. The choice is kept per persona in this browser's local user settings (`personaCardSections` keys `recent`, `automations`, `skills`; only a change from the default is stored; an unreadable value, or a pre- `runs`/`history` entry, is ignored; `expandedPersonaTools` for Tools as). Cards stay independent toggles, as.

- **The persona's activity dot (decisions 2026-10-27).** On the collapsed row and in the open card's header: the most urgent state among the persona's loaded conversations — Working (pulsing) > Needs your input > Failed > Results ready > Stopped — in the conversation dot's colours and tokens, with a text label naming the state and count ("Working — 2 conversations", "Failed — 1 conversation"); it is the button's accessible description (`aria-describedby`), so the button keeps its name ("Expand persona <name>" on the row, "Collapse persona <name>" on the open card). No dot when none of its conversations has one. It updates live with the conversation dots. Conversations in a combined group count toward no single persona. It still counts the persona's automation result threads (they belong to the persona; a thread row under Automations shows its own dot). **Known limit:** it covers the loaded rows — a group's first page is every pinned conversation plus its 10 newest unpinned non-delivery ones (and up to that many of the newest delivery threads among them), so a running or recent conversation is always included, but an unseen "Results ready"/"Failed"/"Stopped" older than that is not counted until "Show all" pages it in.
- **Skill row (`WorkforceSkillRow.tsx`; the click loads it).** The WHOLE row is one `<button>` that loads the skill, keyboard-reachable, with a hover/focus highlight; the hover-revealed `load ↵` is gone. Its accessible name and `title` say what the click will do: `"Use skill <name> in this conversation"` when the open conversation's selected personas include the card's persona, else `"Start a new chat with skill <name>"` (distinct from the persona row's `"Expand persona <name>"` and `PersonaSelector`'s bare-name button). A personal skill shows the lock icon alone (`PersonalSkillMarker` with `iconOnly`, label and `title` `"Only you"`) and, as a SIBLING of the row button (a button inside a button is invalid), an always-visible, small, muted pencil icon button (lucide `Pencil`, name and `title` `"Edit skill <name>"`; always visible because hover-only fails on touch). The `limited` marker and a second line, `"expects · {hint}"`, stay inside the row button; because its `aria-label` replaces its content for screen readers, the lock ("Only you"), `limited` and the expects line are exposed through the button's `aria-describedby`. The in-place chip names the first selected persona offering the skill (as the `/` picker and the server resolve it), the in-place persona set is the `/` picker's (unavailable personas dropped), and the in-place load folds the sidebar on a narrow window and focuses the composer after the render; the line renders unconditionally whenever the admin set `skills.expects` (`EmployeeSkill.expects`).

**"Load a skill".** The Skills heading reads `SKILLS · invoke with /`. Clicking a skill row (**in place** when the open conversation's selected personas include the card's persona: it does what the `/` picker does - the invoked-skill chip and the `expects ·` hint for the NEXT send, the composer's text kept, focus to the composer, the open conversation and `selectedId` unchanged; allowed while a turn runs, it applies to the next send; the steps below are the other case, no conversation open or one with other personas). With an in-panel screen open the click goes through the "Discard changes?" guard first, then the rule applies to the conversation underneath:

1. Starts a **new** conversation with that skill's persona selected (the persona card the row was under), via the first-turn `persona_ids` mechanism (`session.setSelectedPersonaIds([persona.id])`) — a mid-conversation click does not append to whatever conversation is currently open; a skill load is always a new task.
2. Attaches the skill to the composer as an **invoked skill** — the same chip the `/` picker sets (see "Chat — invoking a skill with `/`" below) — and focuses the empty composer; the first message runs that skill.
3. Shows a dismissible hint line above the composer — `"<skill display name> expects · <expects>"` — only when the skill declared an `expects` hint; nothing renders otherwise. Dismissed via its own `×`, or cleared automatically when the caller switches away from the just-created conversation or starts a genuinely fresh one via `"+ New"`. **Survives a mid-conversation load**: clicking the row while an existing conversation with other personas is open programmatically clears the open selection (step 1) — before the fix, the effect that reacts to that same clearing wiped the hint the instant it was set, so the line only ever appeared when nothing was open yet. The hint set here is now explicitly carried through that one transition.

A skill is never routed to: a loaded (or `/`-picked) skill is **invoked** — the turn carries its id and runs it, for that one turn.

**Deliberately omitted this change, and why (not placeholders — simply absent):**

- **Running** (the original design's per-persona list of live automation instances with next-run-time/paused status) — needs `persona_automations`, an instances API, and an automation-level `next_run_at` that doesn't exist on `AutomationOut` today. **Shipped** — see "Chat — Workforce sidebar: Running" below.
- **Deliveries** (the original design's dated-row list of automation run outputs, above Conversations) — needs `automation_runs`/`automation_run_deliveries` tables and a sidebar query over them. **Shipped** — see below; **since removed**.
- **The `"· N automations"` fragment** on a persona's subtitle (the original design draws `"6 skills · 2 automations"`) — same root cause as the persona-card deviation above: no automation↔persona linkage in the schema yet. The sidebar shows only `"{N} skills"`. **Shipped** — see below.

**`"+ Teach a skill"` shipped** — see "Chat — Teach a skill" immediately below.

-----

### Chat — invoking a skill with `/`

A turn goes to the persona, which works with its own tools; a **skill** is something the employee asks for explicitly. Shared in `@collhive/chat-ui` (web + desktop: `ChatScreen.tsx`, `SkillPicker.tsx`, `SkillPickerRow.tsx`, `InvokedSkillChip.tsx`) over `@collhive/chat-core`'s rules (`skillInvocation.ts`); mobile has its own sheet over the same rules (`SkillPickerSheet.tsx`, `InvokedSkillChip.tsx`).

- **Opening.** Typing `/` at the start of an empty composer opens the picker above it (a `listbox`, max 220px tall, scrolling); the text after the slash filters by display name or name, case-insensitively; a space closes it (the text is a message now). It lists the skills the conversation's selected personas offer (`GET /api/skills`' `persona_ids`), in selection order, each once — under the **first** selected persona offering it, exactly as the server resolves the invocation. "No skill to invoke here." when none match.
- **A row.** The skill's display name, `· {persona}`, `· brings N extra tool(s)` when the skill declares tools the persona does not attach, `· restricted` when the listing marks it so, and its description on a second line. A personal skill (the caller's own, `EmployeeSkill.personal`) carries the **🔒 only you** marker after its name (`PersonalSkillMarker`; accessible name and `title` *"Private skill: only you can see and use it."*). Mobile's `SkillPickerSheet` shows the same text with that `accessibilityLabel`. A personal skill is listed only when its home persona, the persona it was taught on, is selected.
- **Keyboard.** ArrowUp/ArrowDown move the highlight (wrapping; the textarea carries `aria-controls` and `aria-activedescendant`), Enter picks, Escape closes it until the text changes. A mouse-down picks without moving focus out of the composer.
- **The chip.** A pick clears the `/` text and puts a pill above the composer: `/ {skill} · {persona} ×`. The next send carries the skill's id (`skill_id`) and the chip **clears with the send — one turn only**; `×` removes it without sending; switching conversations or "+ New" clears it. A consent/credential retry of that same message re-sends the same invocation.
- **On the wire / in the trace.** No routing call is made for an invoked skill, even with several personas selected; the trace's `group_routed` line reads *"Skill invoked — answering as {persona}"*. A skill no selected persona offers any more ends the turn with the `skill_not_invocable` error ("That skill is not available in this conversation any more. Pick another one, or send your message without a skill.").

### Chat — an answer cut off by the model's output limit (decisions 2026-10-21)

When the model stops on its length limit after writing some text, the text is **kept as the answer** and the bubble says so. Nothing is retried or continued automatically, and the partial is never thrown away.

- **The note** sits under the answer text (`CutOffNote` in `@collhive/chat-ui` and in `apps/mobile`): *"This answer was cut off — the model reached its length limit."* Quiet, 12px italic secondary text (the same family as the recovery and regeneration lines), a polite live region so a screen reader hears it when a streamed answer ends cut off. No colour of its own, so it needs no new contrast pass. It is not an error: the turn is `done`, with no red line.
- **Two inline actions** below it, only on the conversation's **latest** answer: **Continue** (accent text button, 12px, 600) and **↻ Retry** (the control, unchanged, including its "already ran X — retry anyway?" confirm). Both are disabled, not hidden, while a turn is pending. An older cut-off answer keeps the note and loses the buttons. Mobile: the same, as `Pressable`s labelled "Continue this answer" and "Retry this message".
- **Continue** appends to the **same bubble**: the answer so far stays, the bubble goes to its streaming state (no "working..." line, the text just grows), and the closing frame replaces it with the whole combined answer. If the model ends normally the note and both actions go; if it is cut off again they return. It is a model call only: no tool runs. A failure leaves the answer as it was and writes the reason under the note in the error colour (*"The model is temporarily unavailable."*), with Continue still there to try again.
- **↻ Retry** re-runs the prompt as a new attempt under it (as for a failed turn: one user bubble, the new answer below). The partial stays above, with its note and no buttons. The server treats a cut-off answer as unanswered, so Retry is offered on it; once a Continue has finished the answer it is a full answer and Retry is not offered.
- **Reload.** The marker is stored (`messages.cut_off`): a reloaded conversation shows the note and, on the latest answer, Continue and Retry.
- **Automations.** A step whose answer is cut off keeps its partial output (it flows on); the run still reads *ok*. The **Recent runs** row (chat automation view) adds a second line, *"Cut off — one step's answer reached the model's length limit, so it may be incomplete."* (plural for several), and the Workforce persona card's run row ends *"· cut off"*. The monitoring thread's message for the step ends *"⚠ This answer was cut off — the model reached its length limit, so it may be incomplete."*, and a chat delivery message ends *"⚠ A step of this run was cut off — the model reached its length limit — so the content above may be incomplete."* A failed run offers Continue and ↻ Retry (see "Chat — Retry or Continue a failed automation run").
- **Studio Assistant.** The same note under the answer, with no Continue and no Retry. It is shown for the live answer only; a reloaded history shows the text.
- **A consulted persona.** When the persona a colleague consulted is cut off, the persona answering the employee is told so in the consult's result and should say the consulted part may be incomplete.

### Chat — formatted answers (decisions 2026-11-18)

An assistant answer is drawn as Markdown, with CollHive's own styles. The text the model wrote is what is stored; the formatting is only how it is drawn.

- **Elements.** Paragraphs; headings 1 to 4 (a 5 or 6 is drawn as a 4), scaled for a bubble (17 / 15 / 14 / 13 px, 600, the fourth in secondary text) and never page-sized; bold, italic, strikethrough; bulleted, numbered and nested lists; task-list items as read-only checkboxes; blockquote (2px left rule, secondary text); horizontal rule; inline code and fenced code. A single line break inside a paragraph stays a line break, as in the plain text answers were before.
- **Tables.** Bordered cells with a header row (`th scope="col"`, 600, a faint wash), column alignment as written; a table wider than the bubble scrolls sideways **inside its own wrapper** (keyboard-focusable, no landmark role of its own), never the page. Screen readers read it as a table.
- **Code.** Monospace on a faint wash with a 1px border, scrolls sideways (no wrapping, no syntax highlighting); each block has a header row with its language and a **Copy code** button that copies the code exactly.
- **Links.** Only `https:`, `http:` and `mailto:` are links (accent text, underlined, opening in a new tab on web and in the system browser on desktop). Hovering shows the full address. When the link text is not the address itself (or its look-alike Unicode host differs from the one the browser connects to, shown in its `xn--` form), the host follows it in muted type: *Q3 report (example.com)*. An address with user info (`https://a@b.example`) or with bidi / zero-width characters is never a link. Any other scheme, a relative address, an image or HTML is **never** a link, an element or a request: raw HTML shows as the literal text, and an image shows as its alt text (or the bare address).
- **Streaming.** A longer answer is parsed in the background, so its text first shows as written and the formatting appears as soon as the parse is ready, then follows the stream, redrawn at most once per frame; a short answer (up to 2048 characters and 150 lines) is formatted at once. A text that takes the parser more than two seconds (very large or pathological) stays as plain text, and the page never stops responding. Half-written syntax (an open table, fence or `**`) shows as written until it closes; nothing flickers or throws. Text no real answer is made of (thousands of `*`, deeply nested quotes) and answers over 200 000 characters show as plain text.
- **Theme.** Brand tokens only (`--color-text-*`, `--color-border-dark`, `--color-accent-text`, `--font-mono`), so light and dark need no extra rules. Sharp corners, like the rest of the chat.
- **Stays plain text.** The employee's own messages, `ask_user` questions and options, the suggested next prompt, tool confirm arguments, the trace and debug payloads, the summary note, system notes and error bubbles, and a clarifying question (the Supervisor's own words). The cut-off, unreadable and regenerating notes keep their lines; only the answer body changes.
- **Surfaces.** Web and desktop chat (including automation delivery threads) now; the Studio Assistant panel and its prompt too (below); the mobile app follows in a later slice (mobile always shows the host after the link text, having no hover).

### Chat — DEBUG: the context the model was sent

With the DEBUG switch on (a user holding the debug grant; the Studio Assistant's Debug toggle likewise), every model call of an answer shows the context it was sent, in a block of its own where the raw request JSON used to be. It is live only: nothing is saved, so a reloaded conversation shows none. The whole view is one component, `RequestContextBlock` in `packages/chat-ui`, over one formatter in `packages/chat-core` (`requestContext.ts`), used by `MessageBubble` for the employee chat and the Studio Assistant alike. The response block ("LLM response received", raw JSON) is unchanged.

- **One block per model call**, collapsed. Its summary reads **"Context sent · {purpose} · {model} · call {n}"** (a backup call adds "backup {n}"), and **"wrote the answer"** on the call that wrote the final answer. A **Copy context** button in the summary copies the block as plain readable text (Markdown-like headings, not JSON).
- **Sections**, in order: **Model** (display name, provider identifier and provider, purpose, role, call number); **System prompt** (the text as sent; when none was sent or it could not be read, an italic line saying so, never an empty box); **Tools** (collapsed: the count; opened, each tool's name and description, with its **Parameters** schema behind a second disclosure, so a persona with twenty tools stays short; answer tools follow); **History** (earlier messages, each tagged: *Employee*, *Model*, *Model called {tool}* with its arguments, *Result of {tool}*, *Retry feedback for {tool}*); **This message** (the prompt, then the run's own tool calls and results since it); **Sizes** (characters sent, estimated tokens and the model's room left when its window is recorded). A reply or tool result cut in the payload says so and gives its full length.
- **Style.** Mono 10px on the info-wash used by the old block, square corners, brand tokens only (`--color-text-*`, `--color-border-*`, `--color-info`), so both themes need no extra rules. Long texts scroll inside the block (max height 280px).
- **Who sees it.** Unchanged: the DEBUG switch alone, whether Detailed view is on or off.

### Chat — the ⋯ menu under each message

Hovering a message, or tabbing to it, shows a **⋯** menu on its bottom line. Web chat only (the desktop and mobile apps are parked). `MessageMenu` in `packages/chat-ui`, built on the same `OptionsMenu` as the sidebar's conversation menu.

- **Your message:** **Copy**, in a menu even with one item, since more will come. The menu sits under the bubble, right-aligned and clear of the bubble's tail. None when the turn has no user bubble (a delivery thread, a ↻ Retry's attempt, a prompt with no text, an unreadable one).
- **The answer:** **Copy** and **Branch**, on the answer's bottom line, **before** the usage line (menu left, usage line after it), inside the last bubble of an answer that consulted another persona. Only on an answer that is done: none while it is written, paused, waiting or running elsewhere, none on an error or a Stop.
- **Copy** puts the **raw Markdown** of the answer on the clipboard, and for a consulted answer the whole visible answer, before and after the handoff; your message copies its text as typed. It goes through `copyText` and confirms as `CopyButton` does: the ⋯ turns into a check in `--color-ok` for 1.2 s (and a hidden polite live region says "Copied"). A copy the browser refuses shows no confirmation. Copy is left out where the message cannot be decrypted (then an answer keeps only Branch).
- **Branch** forks the conversation at this answer: a new conversation with every message up to and including it, the same persona selection and the attachments of the copied messages, titled "«original title» (branch)", opened at once (the sidebar updates). The original is untouched, nothing marked. Not offered on a clarifying question, on an automation's delivery (those branch by run), on an answer without a stored id yet, or where the server refuses; a refusal or a failure shows one line in the error colour beside the ⋯ ("This answer cannot be branched." / "Could not branch this answer."). The sidebar row of the branch says **"Branched from «the source's current title»"** (the same quiet 11 px line as the automation one; "Branched from an untitled conversation" when the source has no title; nothing once the source is deleted).
- **Improve my prompt** (a sparkles icon button in the composer row, before Save draft; the Studio Assistant's composer has the same button before Send): drawn only when `can_improve_prompt` is true (an admin has set the Prompt improvement model list) and the box holds text. "Improve my prompt" (name and tooltip) asks a model for a rewrite. The **"Suggested prompt"** panel opens above the composer at once: while the call runs it shows a spinner and "Improving your prompt…" with **Keep mine** (the button is disabled with a spinner too, `aria-busy`; the spinners stop under reduced motion) and a second click does nothing; **Esc** or Keep mine then closes the panel and drops the late result. When the call ends the panel shows: the reasons as a short list, the rewrite below it, and **Use** and **Keep mine**. The draft never changes until **Use**; Use replaces it, keeps the old text for **Undo** (a small text button above the composer, until the next send, a switch of conversation or Undo itself) and does not enter the ↑ prompt history. **Esc** closes the panel (loading included; it is listened for only while the panel is shown, so with no panel it stays the `/` picker's and the ghost suggestion's) and returns focus to the box, as does Keep mine; a conversation switch while a call runs closes the panel and drops its result. A draft the chat policy refuses shows the policy's message and no rewrite. A rewrite equal to the draft reads "Your prompt is already clear." with no Use. A failure shows one line in the error colour with **Try again** (offered only then).
- **The Answer check** (an icon button on the answer's bottom line, between the ⋯ menu and the usage line): drawn only when the server says the answer offers a check (the persona that wrote it has an Answer check list). "Check this answer" (shield with a check, `--color-text-secondary`) asks a second model to review the answer. While it runs the icon is a spinner (`role="status"`, "Checking this answer"; still under reduced motion); a check that was running when the page loaded is read again every 3 s. When it ends the icon is the verdict, named on hover and to screen readers ("Answer check: Holds up / Doubts / Likely wrong"): thumbs-up in `--color-success`, warning triangle in `--color-warning`, thumbs-down in `--color-error`; it opens the issue panel (closing again on a second click). The panel lists the issues **most severe first** (a severity chip - critical in the error colour, major in the warning colour, minor secondary - the quoted words in italics, the problem under them); no issues reads "No significant problem was found." for a thumbs-up. Clicking a quote **selects those words in the answer and scrolls to them** (the text is selected, never rewritten); a quote the answer does not contain is shown but is not clickable. The usage line of the check closes the panel. **Esc** closes the panel and returns focus to the icon. A check that could not be done shows one line in the error colour ("The answer could not be checked right now. Try again in a moment.") and the button again. Nothing is drawn under a clarifying question, an automation's delivery or an unfinished answer.
- **Reveal.** The ⋯ is in the tab order but at opacity 0 until the pointer is over the message, focus is inside it, its menu is open, or a copy or branch is in progress; on a device with no hover (`(hover: none)`) it is always shown. 14 px lucide `MoreHorizontal`, `--color-text-secondary`, no background, no border.
- **Keyboard**, as the sidebar menu: a menu button (`aria-haspopup`, `aria-expanded`, name "Message options"); ArrowDown on the trigger opens it and Enter/Space too; focus goes to the first item; Up/Down move (wrapping), Home/End jump; Escape or a choice closes it and returns focus to ⋯; Tab or a click outside closes it. The popup is square, `--color-border-dark`, on `--color-surface-elevated`, the same in both themes.

### Chat — a message that can't be read

A stored message that can no longer be decrypted is shown in place of its prompt or answer as one quiet italic secondary line, "This message can't be read." (chat-core `UNREADABLE_NOTE_TEXT`; chat-ui and mobile `UnreadableNote`, `data-testid="unreadable-note"`). The rest of the conversation opens as usual. An unreadable error reply shows the generic "An error occurred.". An unreadable answer offers no Continue (a cut-off one keeps a plain ↻ Retry under the note when its prompt is readable, without the "This answer was cut off…" sentence), and an unreadable prompt offers no ↻ Retry. A request that still arrives is refused cleanly: Retry with "can't be sent again", Continue with "That answer can't be continued…".

### Chat — older messages summarised (decisions 2026-10-29)

When a long conversation no longer fits a model call, its older messages are summarised and the summary is sent in their place (ARCHITECTURE.md, "Rolling conversation summary"). The thread says so once, quietly.

- **The line.** A centred, italic, small mono line in `--color-text-secondary`, styled like the title-generated note, with a `History` icon: "Earlier messages were summarised to keep this conversation going · Show summary". It sits between the prompt of the turn that first summarised and that turn's answer. It appears live, from the `summarised` frame, whatever the Detailed view setting, and on reload. It is drawn once per conversation and never moves; later updates do not add lines.
- **Show summary.** An underlined text button in `--color-accent-text` (`aria-expanded`) that reads "Show summary" / "Hide summary". Opening it reads the text from the server (it is never kept in the frame). While that read runs it says "Loading the summary…", and "The summary could not be loaded." if it fails. In an automation conversation whose latest run has not been summarised yet it says "No summary of the latest run yet." (the endpoint's 404): the panel never shows the summary of an earlier run. The text shows below the line in a bordered, left-aligned box (max 640 px, `pre-wrap`, `aria-live="polite"`). An open summary is read again whenever a later turn rewrites it.
- **Mobile.** The same line, with a `✨` icon in place of `History`, and Show/Hide summary as a separate pressable row under it (`SummaryNoteRow`).
- **The Studio Assistant** summarises too, but has no line; its trace rows show it in Detailed view.
- **Detailed view.** The trace panel (web, desktop, mobile) labels the summariser's model step "History summarised by <model>" ("History summary failed on <model>" when it failed). On web and desktop the `conversation_summarised` row uses the `History` icon in `--color-text-secondary`, and `conversation_summary_failed` the same icon in `--color-attention`; mobile uses `☰`, in `textMuted` and `attention`. Neither shows the summary text.

### Chat — tool results compacted inside one answer (decisions 2026-10-28)

When a long tool loop fills the model's context, older tool results are replaced by short stubs the model can reopen (ARCHITECTURE.md, "Compacting old tool results inside one answer").

- **The quiet note.** An answer whose run compacted anything gets one line under its text, before the usage line: "Some earlier tool results were compacted to make room." It is 11 px italic in `--color-text-secondary` (mobile: `colors.textMuted`, line height 16), 6 px above, with no control and no live region. It shows in the standard view, Detailed view and DEBUG alike, only once the answer is done, and on reload. A Continue keeps the note of the answer it continues.
- **Detailed view.** Each stubbed result has a trace row: "Compacted the output of `exec` (12.0 KB, already read)" (the name and the size are each left out when unknown, down to "Compacted the output (already read)"), with the `Archive` icon on web and desktop and `▭` on mobile.
- **Admin → Tools → Built-in** lists `read_more` as "Always on — offered automatically when a tool result was cut or compacted".

### Chat — a turn the server runs: Stop, waiting, reattach

> Shared in `@collhive/chat-core` (the engine: `watch`, `turn_state`, `stopTurn`, `waitingLabel`, `STOPPED_ANSWER_NOTE`), `@collhive/chat-ui` (web and desktop: `ChatScreen`, `MessageBubble`, `CutOffNote`) and `apps/mobile` (`InputBar`, `MessageBubble`, `CutOffNote`). Tokens only; web and desktop icons are lucide with `aria-hidden`. Decision 2026-10-22 (maintainer). Wire: [web-chat-events.md](docs/architecture/web-chat-events.md#detached-turns).

**A turn belongs to the server.** Closing the tab, reloading, or losing the connection does not stop a turn: it finishes and its answer is saved. When the conversation is opened again (or the socket reconnects) while the turn is still going, its last bubble is **live again**: the line **"CollHive is working…"** (the app's display name, as for any running turn) or, if it is waiting in the server's queue, **"Waiting to start…"**, with the answer text so far if it has started writing; the frames that follow stream into it and the answer ends it, exactly as in the tab that sent it. A conversation whose turn has already ended shows the answer (or the error and Retry). There is no "reload to check" line for a turn the server can show live; that line remains only for a turn another server copy runs.

**Waiting to start.** A turn waits in the server's queue when every slot of the server is taken, or when the person already has their limit of turns running across their conversations (Admin → System → Chat & Data → **Running turns per user**, default 5). The bubble says **"Waiting to start…"**, **"Waiting for your other conversations to finish"** when it is the person's limit, or **"Waiting for the server to start your turn"** when no chat runner is alive (the prompt is never refused and nothing else runs it; it starts when a runner returns, and Stop takes it out of the queue). Quiet italic secondary text, a polite live region; it is replaced by "CollHive is working…" the moment the turn starts. A paused turn does not count towards the limit.

**Stop replaces Send.** While a turn is running or queued in the open conversation, the composer's round-cornered button (36x36, the same place and size as Send) becomes **Stop**: a lucide `Square` (14px, filled, `aria-hidden`) on web and desktop, the glyph "■" on mobile, a 1px `--color-border-dark` outline on a transparent ground, `aria-label` / `accessibilityLabel` **"Stop"**. The textarea stays typable (the next message can be drafted), but nothing can be sent until the turn ends: Enter does nothing and Send is not shown. Stop is not offered for a turn paused on a consent or a credential (it has ended on the server). It is one press, no confirm.

**What Stop leaves** (Stop keeps everything).
- **While the answer is being written:** the text so far stays as the answer, and the note under it reads **"You stopped this answer"** (the note slot: quiet 12px italic secondary text, polite live region), with **Continue** (finishes it where it stopped, appended to the same bubble) and **↻ Retry** (re-runs the prompt) on the latest answer. Not red, not "cut off".
- **Workspace background processes:** when the Stop reached a call in a workspace sandbox that has daemons (a headless browser, a local database), the runner restarted them and their state is gone: one more quiet line, 11px italic secondary text with no controls, **"Workspace background processes were restarted."**, under the stopped turn's line (or the stopped answer's note). Nothing is shown when the turn never ran in such a sandbox. The next result the model gets says the processes were restarted. The same on reload and on another device.
- **Between or during tool calls, or before the first word:** a neutral line **"You stopped this turn."** (secondary text, not the error red; the same family as the stopped line) with **↻ Retry**, and **Continue** (carry on from the tool calls already made) when any were made. A tool call that was running when Stop was pressed is cancelled and is **not sent again**: the model is told its result is unknown.
- **While it waited in the queue:** the prompt stays, with the same neutral line and **↻ Retry** only (nothing ran, so there is nothing to continue).
After a reload the stopped answer shows the same note, Continue and Retry (the stopped answer is stored as the answer); the stopped turn shows its stored line in the error slot, as the quiet note (the server says it was a stop: `MessageRetryOut.last_error_code = "stopped"`, never the wording). A Stop that arrives after the model has finished is simply too late: the answer appears as usual.

**A paused turn**. A turn that waits for you or for your desktop holds nothing on the server and is shown, in the open conversation, in place of "… is working…":
- **At the soft tool-call limit:** the question above ("The assistant has made N tool calls for this answer. Continue?", **Continue** / **Stop here**), with no time limit.
- **Needing the desktop app:** when a tool runs only on the CollHive desktop app and none is connected, the bubble says **"Needs your desktop — open the CollHive desktop app to continue"** (quiet italic secondary text, a polite live region), with **Stop** (and Send) in the composer and nothing to answer. It continues by itself the moment the desktop app connects. If the desktop app drops while a tool call is running, that call's result is lost and is **not sent again**: the assistant is told, and goes on.
- **Not Retry or Continue:** a paused turn offers its question or Stop, never **↻ Retry** or **Continue**, until it ends; it is never shown as "No answer was received". **Stop** ends it like a stop between tool calls ("You stopped this turn.", with **↻ Retry** and **Continue**); sending a new message does the same first, then runs the new message (Send stays available beside Stop while the only turn is paused). The same on reload, on another device and on the phone. (The sidebar's amber dot for a paused conversation is the next slice.)

**A turn killed by a deploy or a crash.** The tool calls it had made are kept as it goes. Its prompt reads as before ("No answer was received…" with ↻ Retry) and now also offers **Continue**, which carries on from those calls; a call that was running when it died is not sent again, and the model is told the server restarted during it.

**Accessibility.** The waiting line and the stopped notes are polite live regions; Stop is a labelled button reachable in the composer's tab order (Send's place); focus is not moved when it replaces Send or Send comes back.

**A turn on another copy of the server** (the live bus). Nothing looks different: a tab that opens (or reconnects to) a conversation whose turn is running, wherever the server runs it, shows the same live bubble (**"… is working…"**, Stop in Send's place) and follows it to its end; **Stop** pressed on any device or tab stops it, and both show the same stopped answer; the sidebar dots update on every device. A tab that joined **midway** shows the current step (the progress line), then the answer text so far, and the rest streams in (the server tells each chunk where it starts, `text_chunk.offset`). If the server's connection between its copies drops and comes back, every open tab quietly re-reads its conversation and the sidebar (a `resync` frame): no banner, no flicker beyond the refreshed content. If the copy that is running a turn dies, a tab that follows it notices after about 80 seconds without a sign of life and re-reads: the turn then shows as **stopped, with ↻ Retry and Continue** (the tool calls it had made are kept), and Send and Stop work again - never "… is working…" forever. A turn that needs a local tool runs it on the desktop app connected to **any** copy; with none connected anywhere it pauses as before ("Needs your desktop...").

### Chat — suggested next message (decision 2026-10-21)

When the persona's model calls the built-in `suggest_next_prompt`, the answer carries a short, one-line guess at what the employee will say next. It is a suggestion, never an action: accepting it only fills the field, and Enter on an empty composer still does nothing.

- **Web and desktop** (`@collhive/chat-ui`, `ChatScreen.tsx`, `ComposerSuggestionHint.tsx`). While the composer is EMPTY, enabled, and the conversation's latest answer carries a suggestion, the suggestion is the textarea's placeholder (secondary text, the same token as "Message…", so >=4.5:1 in both themes, the rule in the contrast spec above: `chat-contrast.spec.ts` samples the `::placeholder` colour against the field) and a small `Tab` keycap sits between the field and the send button (11px secondary text, 1px `--color-border-dark`, sharp corners). **Tab or the right arrow** (no modifier) puts the text into the field as real text, caret at the end; the keycap and ghost go. **Typing anything** replaces it (the ghost is gone the moment the field is not empty; emptying the field brings it back while the offer is current). **Escape** dismisses the ghost for the rest of that offer (it stays gone, even if the field is emptied, until the next answer brings a new suggestion). Shift+Tab, Ctrl/Alt/Meta combos and composition (IME) keys are left alone, and once the text is filled in Tab is the browser's again. The ghost also stays hidden while no persona is chosen (the "Choose who to talk to above…" placeholder wins) and while files are attached, as on mobile.
- **Screen readers.** The textarea gets `aria-describedby` pointing at a visually-hidden line: "Suggested: {text}. Press Tab to use it, Escape to dismiss." It is removed with the ghost.
- **When it clears.** Sending a message (any send appends a turn, which makes the offer stale), an error, and opening a conversation whose latest message carries none. A reload or switching to a conversation shows the STORED suggestion, but only while that answer is still the conversation's latest message.
- **Mobile** (`apps/mobile/src/components/InputBar.tsx`). No Tab key: while the field is empty (nothing attached, typing possible) a "Use suggestion" button row sits above the input row, showing the text on one truncated line (`accessibilityLabel` "Use suggestion: {text}"). Tapping fills the field and the row disappears; it never sends.
- **Not in automations or consults.** An automation step never sees the tool, nor does a persona consulted by another: only the persona answering the employee can suggest.

### Chat - save what just happened as a skill or an automation (decisions 2026-11-23)

When the persona's model calls the built-in `suggest_save_as`, a small chip sits under the answer: **"Save as a skill"** (a procedure worked out in the conversation) or **"Automate this"** (work that should recur). It is a suggestion, never an action: it creates nothing by itself.

- **Placement** (`packages/chat-ui` `SaveAsChip.tsx`; mobile `SaveAsChip.tsx`). Directly under the answer text, after any card under it (the secrets box) and above the trailing notes and the usage line. One square, 1px `--color-border-accent` chip (on web and desktop on the same warm wash as the secrets box; mobile has no background, like its secrets box): the label (12px, 600, primary text) and a **x** button after a divider. Brand tokens only, both themes.
- **Latest answer only, and never while a turn runs.** Older answers, a pending turn and a failed turn show none, even if the stored message holds one. A reload shows the STORED chip on the latest answer.
- **Click.** Sends the chip's request as the employee's next message, as if typed: it appears in the transcript as theirs, the composer's own text, attachments and invoked skill are left alone, a saved draft survives (the frame carries `keep_draft`, so the server does not delete it either), and the chip goes. The model then uses its skill or automation tools in the chat, with their ask card.
- **x.** "Hide this suggestion": hides the chip for that answer only and clears the stored suggestion, so a reload does not bring it back; the model may offer again on a later answer. If the request to clear it fails, the chip stays and a small red line (`role="alert"`, the reveal box's pattern) under it says "Could not hide the suggestion. Try again."
- **Tooltip and screen readers.** The request is the button's `title` (web, desktop) and its accessible description (`aria-describedby` to a visually hidden line; mobile: `accessibilityHint`). The x has the label "Hide this suggestion".
- **Not in automations or consults.** Only the persona answering the employee can offer it, and only when that persona can actually save that kind (it attaches `create_my_skill` / `create_my_automation`): no chip leads to a dead end. With two or more personas selected, every one of them must offer it, because the click is routed again by the Supervisor.

### Chat — a secret shown once (the reveal box)

When the assistant creates something that comes with a secret (a webhook automation's trigger secret, a webhook delivery's signing secret), the secret is **never in the answer text**: a **reveal box** sits at the end of the answer, under its text (web, desktop, mobile; brand tokens, both themes, an accent border like the tool card).

- **Each secret** is one item: its label ("Webhook secret for {automation}", "Delivery signing secret for {automation}"), small detail lines when there are some (`URL: …`, `Authentication: hmac`, `Signature header: …`), the value **masked** as `••••••••••••`, and three text buttons **Reveal**, **Copy**, **Dismiss**.
- **Reveal** fetches the value and shows it in a selectable monospace field; the button becomes **Hide**, which drops it again. The value is not in the page at all until revealed. **Copy** copies without showing (web, desktop: the clipboard, the button reads **Copied** for two seconds; mobile: `expo-clipboard`, the button reads **Copied** for two seconds; it never opens a share sheet). A failed Reveal or Copy reads **"The secret could not be loaded. It may have expired — rotate it on the Automations screen."**
- **Dismiss asks first**, inline under the item (never a native dialog): **"You won't be able to see this secret again. Rotate it on the Automations screen if you lose it."** with **Dismiss secret** (focused on web) and **Keep**.
- Under the items, one line: **"Shown once. Disappears in 24 h."** (it is held for 24 hours or until dismissed, and Reveal works any number of times in that window).
- **Also under an error or stopped reply**: a secret minted before the turn failed, was stopped or paused is made durable at once and the reply that ends the turn carries it, so the same box sits under that reply.
- **Gone** (every item dismissed, or 24 hours passed, also on a reload): the box becomes one quiet italic line, **"Secret no longer available — rotate it on the Automations screen."**
- **Accessibility:** every button is named with the item ("Reveal Webhook secret for Daily digest"); the masked value is named "{label}: hidden. Use Reveal to show it." and never spoken; a polite live region says "Secret revealed.", "Secret copied to the clipboard." or "Secret dismissed." and never the value; the whole flow works from the keyboard.

### Chat — a question from the model (`ask_user`, decisions 2026-10-29)

When the persona's model calls `ask_user`, the answer bubble shows a **question card** and the turn waits, holding no slot, until the employee answers.

- **The card** (`@collhive/chat-ui` `UserChoicePrompt.tsx` on web and desktop; `apps/mobile` `UserChoicePrompt.tsx`):
  - a real `fieldset` whose `legend` is the question;
  - a **radio group** (single choice) or **checkbox group** (`multiple`), each option's description under its label;
  - with `allow_other` (the default), an **Other** row with a text field;
  - **Submit** and **Skip**.
- **Model text is plain text:** no markdown, no links, and length-capped by the server (unlike the answer body, which is Markdown: see "Chat — formatted answers").
- **Accessibility:**
  - the `fieldset` is focusable (`tabIndex=-1`) and the screen focuses it, not the first option (decision 2026-12-06: see "Chat — the question cards sit under the answer");
  - a polite live region announces the question;
  - native radios and checkboxes, so the keyboard works throughout; Enter in Other submits.
  - Brand tokens only, in both themes.
- **After Submit** the card collapses to **"You chose: …"**; a Skip collapses it to **"No answer, skipped"**. Either is kept on reload. On the device whose answer lost to another device, the optimistic line is withdrawn when the question is announced again.
- **No answer for 24 h:** the turn carries on as if skipped, and the card reads **"No answer, skipped"**.
- **Reload and other devices:** an unanswered card comes back on any device of the same user (through `turn_state` and `watch`). Stop ends the turn, and sending a new message also ends the paused turn first.
- **Detailed view / DEBUG:** a "user_choice" trace line shows the question and the labels picked, telling a Skip ("you skipped") from an expiry ("no answer, skipped"). An Other answer appears only as "typed their own answer (N chars)".
- **Not in automations or consults**, where the model is told to decide itself.

**A secret question** (decisions 2026-12-29, `@collhive/chat-ui` `SecretQuestionPrompt.tsx`): when the assistant needs a password or a one-time code for a tool, the same card asks for it instead of a choice.

- **The card** shows the question, the **label** of what is asked, the **origin** it is for and the tool ("Browser workspace · browser_type"), then one **masked field** (`type=password`, `autocomplete=off`, at most 1024 characters) and **Submit** / **Skip**. A plain line under the field says the assistant will not see what is typed. Submit is off while the field is empty.
- **After Submit** the card collapses to **"You gave: <label>"**, never the value; a Skip reads **"No answer, skipped"**. Both are kept on reload. The field is cleared at once and the value is never stored in the browser.
- **Detailed view / DEBUG:** the trace line names the label, the tool and the origin, never the value or its length.
- **Off by a security profile** ("Allow secret questions" off): the assistant is told it cannot ask, and no card appears.
- **Studio:** a workspace tool's parameter and a service tool's list show a **"Takes a secret"** badge; a workspace that takes secrets locks its **Exec tool** switch off and says "The command tool, file writing and helpers are off because this workspace takes secrets."

### Chat — the question cards sit under the answer (decisions 2026-12-06)

**Order in the assistant bubble** (`MessageBubble` in `@collhive/chat-ui`, so web, desktop and the Studio Assistant, and `apps/mobile`'s own), top to bottom: the progress and recovery lines, the trace, the answer text, then the **reply file list** (the download chips), then every **question-shaped** element: the answered `ask_user` summaries ("You chose: …"), the open `ask_user` card, the **tool approval card**, the **tool-call limit** question, and the consent popup, inline consent and credential form (a turn stopped for the employee), then the secret box and the save-as chip, then the trailing small print: the compacted-results note, the bottom line (the ⋯ menu and the usage line), the error line, the cut-off note, the run-retry controls, "Still working on this — reload to check.". A card appears under whatever text the turn has streamed, or first in the bubble when there is none. The unreadable-answer note stays where the answer would be, above the files. The Studio Assistant's own file list (`AdminMessageBubble`) already sat under the answer and is unchanged; the user bubble is unchanged. Presentation only: nothing stored or sent changes.

**Focus on a pending card** (web, desktop, mobile). The card's **container** takes focus, never its Approve / Continue button, so a screen reader reads its heading first, one Tab reaches the buttons, and a stray Enter cannot approve a tool. On web and desktop the container is the `fieldset` (`tabIndex=-1`, named by its legend or label); on mobile the screen reader's focus (`AccessibilityInfo.setAccessibilityFocus`) goes to the card's heading and the list scrolls to its end.
- **Opening a conversation** whose latest turn is paused on a card (a sidebar select, a deep link, any path that sets the open conversation): the card is scrolled into view and focused, whatever held focus before.
- **A live pause** (the turn pauses while its conversation is open): the card takes focus only if focus is on nothing in particular (the page body). It never takes focus off any control: not the composer or another field, and not a sidebar row, **Stop** or **Undo** (maintainer, 2026-12-06). The card's polite live region and the turn's "Needs your input" dot tell the employee instead. Mobile can only tell a focused text input from nothing (React Native has no signal for other focused controls), so there a live pause is held back only while a text input is focused.
- Once per card (its request id). A screen shown over the thread (settings, automations) is left alone.
- **Pinning.** Moving focus must not unpin the thread's stick-to-bottom (`useStickToBottom`): it focuses with `preventScroll`, scrolls the card to the nearest edge, tells the hook that position is already seen, and gives back the pin the thread had (`focusKeepingPin`). A reader who had scrolled up is moved to the card (they asked to open it), and stays unpinned until they reach the end. Mobile's list has no pin model: it follows the end on every size change.

### Chat — approve a tool before it runs (decisions 2026-11-01 / 02)

When a tool call needs the employee's approval (rules in ARCHITECTURE.md "Confirm before a tool runs"), the answer bubble shows a **tool card** and the turn waits, holding no slot, until the employee answers.

- **The card** (`@collhive/chat-ui` on web and desktop; `apps/mobile`):
  - heading **"Approve this action?"**, then **"{tool} on {server}"**;
  - **"Nothing has run yet. The assistant wants to run this tool."**;
  - the arguments as name / value rows (at most 12, each value cut to 200 characters with "…"), then **"{n} more argument(s) not shown"** when there are more. Values are plain text, never markdown or links;
  - **"No answer within 24 hours counts as Decline."**;
  - **Approve** and **Decline**; after a click the buttons are disabled and the one clicked reads **"Sending…"**.
- **"Approve and don't ask again"** (decisions 2026-11-23; the rule and its limits are ARCHITECTURE.md's "Confirm before a tool runs"): shown **only when the card frame says `dont_ask_again_offered`** (the client never decides), as a third choice. Order and emphasis follow `destructive`, also from the frame:
  - **not destructive:** **Approve and don't ask again** (primary, first), **Approve** (secondary), **Decline**;
  - **destructive:** **Approve** (primary, first), **Approve and don't ask again** (secondary), **Decline**;
  - a hint under the buttons: **"You can undo this in Settings → Tools I'm not asked about."** Only that button sends `dont_ask_again: true`. The Studio Assistant's card is unchanged: two choices.
- **A card that approves tools for an automation** (`create_my_automation` / `update_my_automation` with `approve_tools`) is always shown, whatever the employee's grant or an admin setting, and has **no** "Approve and don't ask again" (the frame's `dont_ask_again_offered` is false). Its arguments list an **approve_tools** row naming each tool as "Server: Tool label". The text of the card is unchanged.
- **Settings → "Tools I'm not asked about"** (web and desktop: a settings-menu item opening a modal, built on `ConfirmModal`; mobile: the same item opening a modal): the intro **"Tools you chose "Approve and don't ask again" for. They run without asking you first."**; one row per grant, the tool and **"on {server}"**, each with **Revoke**; **Revoke all** asks inline ("Revoke all? You'll be asked about these tools again.", Cancel / Revoke all). A grant the workspace currently ignores (`active` false: the security profile forbids it, or an admin set the tool to Ask) is shown muted with **"Your workspace currently asks for this tool anyway."** Empty: **"You haven't chosen "don't ask again" for any tool."**
- **Reload and other devices:** an unanswered card comes back on any device of the same user; the first answer wins. Stop ends the turn, and sending a new message also ends the paused turn first.
- **Detailed view / DEBUG** trace lines: "Tool approved: {tool}", "Tool approved, won't ask again: {tool}", "Tool declined: {tool}", "Tool request expired: {tool}", "Tool request stopped: {tool}", "Tool not approved for this automation step: {tool}".
- Brand tokens only, both themes; native buttons, so the keyboard works throughout.

**Admin: when tools ask.**
- **Each tool row** on its server page (MCP, wrapper, local, environment, service and built-in tools, through the shared tools panel) has **"Ask before running"**: **Default / Ask / Don't ask**, with a status line: "Default: asks", "Default: doesn't ask", "Always asks", "Never asks" (and "Default: follows the workspace setting" right after switching back to Default, until the list reloads).
- **System → Chat & Data → Tool Approval:** **"Ask before a tool runs"** = **Write tools** (default) / **Destructive tools only** / **Never**. Help text: "Applies to every tool left on Default. Write tools asks before anything not marked read-only, tools with no classification included. The employee approves or declines in chat; a tool can also be set to Ask or Don't ask on its server page."

**Employee automation builder, and the automation's page.** An AI step of the employee's own automation (free prompt, shared skill or personal skill) may call a tool that **makes changes** (a write) or **asks before running** only if its owner approved it for that step: nobody can answer a card while it runs on its own.
- After a save, or on opening an automation that still needs it, the builder shows **"Needs tool approval"** with the step's real position ("Step 3") above the composer. The automation's page (`AutomationInstanceScreen`: an own automation, or the employee's own instance of an admin template) shows the same hint above its Steps and opens the same dialog.
- A step card or canvas node that can write shows a marker line per state: **"Writes, needs approval: Mail.send"** and **"Writes, approved: Mail.draft"** (the "N tools blocked - writes (read-only)" marker remains for every step while the workspace has writes switched off; the canvas glyph shows "blocked" only then; an enabler's instance of an admin template shows the same two lines, and the admin's own composer shows the "Writes" badge instead).
- The dialog **"Approve tools for this step"**: "These tools make changes, or ask for approval before they run. Nobody can approve them while this automation runs on its own, so approve the ones this step may use. A tool you leave unapproved is skipped, and the run says so." One checkbox row per tool, "{label} on {server}", then "(makes changes)" or "(asks before running)"; **Approve selected** and **Not now**.
- While the workspace switch is off the dialog adds a status line (`role="status"`): "Your workspace does not allow automations to write right now, so these approvals do nothing until an admin turns that back on."
- A webhook-triggered automation adds a warning (`role="alert"`): "This automation starts from a webhook, so content from outside can drive these tools. Approve only what you are sure about."
- **"Tool approvals"** is always available on an AI step that has a tool that writes or asks, approved or not: the automation's page lists "Tool approvals, Step N" above its Steps, and the composer's step panel has a "Tool approvals" button ("Tool approvals (needs approval)" while something is pending). It opens the same dialog with the current state, so a ticked tool can be unticked and **Approve selected** withdraws it (this is how an approval the upgrade backfill granted is seen and revoked).
- Approvals also end when the skill the step uses is edited, or when a tool leaves the step's reach (the persona's attachment changes); the step then shows "Needs tool approval" again.
- Editing a step (its prompt or settings) clears that step's approvals; the hint "Needs tool approval" comes back after the save and the dialog opens again.
- **"Needs tool approval"** also shows on the automations list row (attention colour, under the schedule line) and on the persona card's Automations row (a small "needs approval" tag; the row's accessible name ends ", needs tool approval").
- Errors: "Could not check which tools need your approval." and "Could not save the approval. Try again."

**Admin: Allow automations to write.** System -> Chat & Data -> Tool Approval has a switch **"Allow automations to write"** (on by default) under "Ask before a tool runs": "On: an employee can approve a write tool for a step of their own automation, and the step may then use it while it runs on its own. Off: every automation is read-only again; approvals already given are kept but do nothing until you turn this back on. Security profiles, access and the employee's tool view still apply to every call."

**Admin: Phone and desktop notifications.** System -> Chat & Data has a switch **"Phone and desktop notifications"** (on by default) after "Allow automations to write": "On: an employee can turn on notifications for a device from the chat's settings menu. A notification names the persona or automation and the conversation title, never the message, and is sent only when no device of theirs has that conversation open. It goes through the browser's own push service (Google, Apple, Mozilla or Microsoft), so this server needs outbound HTTPS to it. Off: the Notifications item is hidden and nothing is sent; devices already registered are kept and work again when you turn this back on." Saved with the tab's Save, like its neighbours.


### Notifications (phone and desktop, web chat)

Decision 2026-12-30 (maintainer). The employee chat tells a device when an answer is ready, when a turn waits for the employee, or when an automation delivered or failed, even with the chat closed. It is **per device**, off until the employee turns it on, and in addition to the sidebar dot. Where it is built: the web chat only (the parked desktop and mobile apps have no item). How it works: ARCHITECTURE.md "Phone and desktop notifications".

- **Where:** the settings menu (the user badge), an item **"Notifications"** between "Tools I'm not asked about" and "Automations", opening a modal built on `ConfirmModal` (Escape, focus trap, focus restore; closed with the X). **Hidden** when the workspace switch is off (`/api/me` `push_notifications_enabled`) and on a platform with no push device.
- **Silenced while it is open anywhere** (decision 2026-12-30): a conversation that is open and visible in any chat window of the employee - on a phone, a laptop tab, with notifications on that device or not - sends no notification about it to any of their devices. A window that is hidden, shows another conversation, or has been closed (or silent for 150 s) does not silence it. The sidebar dot is unaffected.
- **The panel, in order:** the intro **"Get a notification on this device when CollHive needs you and the chat isn't in front of you. It says who and which conversation, never what was written."**; a switch **"Notify me on this device"** (`role="switch"`, the label next to it is its label); when on, a group **"Tell me when"** with three checkboxes, each saved at once, all ticked when a device first turns on: **Answers ready** ("An answer finished, or could not be completed."), **Waiting for me** ("A tool needs your approval, or a question needs your answer."), **Automations** ("An automation delivered, or failed."); then **"This device: {label}"** (e.g. "Safari on iPhone"). Turning the switch on asks the browser's permission first; turning it off removes the device from the server and the browser.
- **States where it cannot work** (no switch, only the reason; each has a `data-testid`): **blocked** ("Notifications are blocked for CollHive in this browser. Allow them in the browser's site settings, then open this panel again."), **no Push API** ("This browser can't receive notifications from CollHive. Try a current Chrome, Edge, Firefox or Safari, or open the chat on your phone's Home Screen."), **iPhone or iPad, app not on the Home Screen** ("On an iPhone or iPad, notifications work once CollHive is on your Home Screen. Tap Share, then Add to Home Screen, and open it from there."). A prompt dismissed without an answer turns nothing on and says **"Notifications weren't allowed, so nothing was turned on. You can try again."**; a prompt answered Block switches the panel to the blocked state. A failure is a `role="alert"` line under the controls ("Could not turn notifications on. Try again.", "Could not save. Try again.", "Could not turn notifications off. Try again."), the switch and boxes keep their last saved value. If the workspace switched notifications off while the panel was open: "Your workspace has turned notifications off."
- **The notification itself.** Title: the persona or automation name plus what happened: "{persona}: your answer is ready", "{persona}: your answer could not be completed", "{persona} is waiting for your approval", "{persona} has a question for you", "{automation} delivered", "{automation} failed". Body: the conversation's title. Never message text, tool names or errors. A new one for the same conversation replaces the old (same tag) and alerts again. Tapping focuses an open chat on that conversation, or opens `/?conversation=<id>`.
- **Not sent** to a device that has the conversation open and visible, for any kind, and not for a stopped turn.
- Brand tokens only, both themes; native controls, so the keyboard works throughout.

### Chat — Workforce sidebar: Running

> Shared components in `@collhive/chat-ui`/`@collhive/chat-core` — Electron inherits automatically, zero `apps/` changes needed. Closes the three items the first sidebar deliberately omitted (Running, Deliveries, the `"· N automations"` subtitle fragment) now that `persona_automations` and (`automation_runs`/`automation_run_deliveries`, the instance-based `AutomationOut`) have landed.

**Backend, additive (`backend/schemas/employee.py`, `backend/schemas/automations.py`).** `EmployeePersona` gains `automations: list[EmployeePersonaAutomation]` (`id` = the caller's own `automation_instances.id`, `display_name`, `next_run_at`, `enabled`, `status`) — resolved by `backend.services.employee_personas.list_accessible_personas` from `persona_automations` joined against the CALLER's own automations (`backend.services.automations.list_automations`, already instance-aware and ownership-scoped); a blueprint attached to a persona the caller hasn't enabled themselves contributes nothing. A new read endpoint, `GET /api/automations/deliveries?limit=` (`backend.services.automation_deliveries.list_recent_deliveries`), returns the caller's own chat-bound `automation_run_deliveries` rows newest-first — `id`, `conversation_id`, `persona_id` (the delivering blueprint's first attached persona, or `null`), `display_name`, `run_at`, `message_count` (THAT run's own messages in THAT conversation — `messages.automation_run_id = run.id`, never the conversation's lifetime total, which would overcount a reused `single`-mode thread). Both reads are ownership-scoped identically to every other `/api/automations`/`/api/personas` read — another user's data is never returned, not merely filtered client-side. Deliberately does NOT touch `backend/schemas/personas.py` (the ADMIN persona schemas is changing concurrently) — `EmployeePersonaAutomation` is a distinct shape on the employee-facing schema module.

**Automation rows (`WorkforceAutomationsSection.tsx` → `WorkforceRunningRow.tsx`), in the EXPANDED persona's Automations section** (made the former "Running" / "Automations running" list that section; its thread rows are described under "The persona card's sections") — one row per `persona.automations` entry: a liveness dot + name + either the next run or `"paused"`. The next run is a small clock icon (lucide `Clock`, 10 px) plus a compact label in the viewer's locale and zone, by local calendar day: today `"09:00"`, within the next 6 days `"Mon 09:00"`, further out `"24 Nov"` (with the year only when not this year); an instant at or before now (an overdue run) reads `"due"`, with no time. 12-hour locales drop the leading zero (`"Mon 4:00 AM"`). The label's `title` is `"Next run: <long Intl date and time>"` (e.g. `Monday, 24 November 2026 at 09:00`; the punctuation is the locale's), or `"Next run: due since <that>"` when overdue; the row's `aria-label` is `"Open automation <name>, next run <that>"` (`due since` when overdue). The formatting is `formatNextRunLabel` in `scheduleFormat.ts`. `"paused"` has no icon. A ROW shows the next run only when `enabled && status === "active" && next_run_at` is set (green dot); every other combination — disabled, erroring, awaiting reconsent, or actively enabled with no due schedule (e.g. a webhook-only trigger with nothing currently queued) — renders as `"paused"` (attention dot). This is a deliberate two-state simplification of `AutomationStatus`'s four-value lifecycle for this compact row; a future slice can split it further if a real webhook-triggered persona automation makes the collapse actually ambiguous in practice. Clicking a row calls `onOpenAutomation`, which ALWAYS opens the automation instance view (the automation's page) for that automation (for an own automation the detail resolves the private route). Before, it opened the row's most recent delivery thread when it had one, so a click was a visible no-op when that thread was already on screen; the threads are now rows of their own under the automation. The list also carries the caller's OWN automations that belong to the persona — the same row (dot, schedule time or `"paused"`, click-through), after the blueprint instances; a dormant one is on no card. The section is no longer omitted when the persona has zero automations — it stays, reading "No automations yet.", because its header **+** is the way to create one.

**The `"· N automations"` subtitle fragment** (`workforceSubtitle.ts`, shared by `WorkforcePersonaCard.tsx` and `WorkforcePersonaRow.tsx`) — `"{N} skills · {M} automations"`, pluralizing/zeroing as follows: `0` → `"no automations"`, `1` → `"1 automation"`, `2+` → `"{M} automations"`. `M` is `persona.automations.length` — the caller's own reachable/enabled count, the same source the Running sub-list itself renders from, so the two can never disagree (mirrors `skill_count`'s own two-gate alignment).

**Deliveries section: removed (decision 2026-12-04).** The sidebar no longer draws a Deliveries section above Conversations (`DeliveriesSection.tsx`, `DeliveryRow.tsx` and the sidebar's `deliveries` prop are gone). A delivery thread is reached from the persona card's Automations list (its thread rows, see "The persona card's sections") and as an ordinary row in the conversation groups (`backend/services/conversation_groups.py`). Nothing else changed: the thread, `DeliveryThreadStrip`, the run divider and follow-up turns stay, and `useDeliveries` / `GET /api/automations/deliveries` stay, feeding only the strip. (The section's own spec is in git history.)

**Tests:** sociable vitest (`ConversationsSidebar.workforceRunning.test.tsx`) — Running rows per persona incl. a paused one, the card scoping (collapsed personas show no Running rows), the click-through callback, the subtitle's pluralization/zero-case (mutation-proved: `formatWorkforceSubtitle` reduced to the skills-only string goes red on the "N automations" assertions), and the Running empty-state omission. Backend: `test_employee_personas.py` (the `automations` field — ownership mutation-proved: removing the caller-owned guard in `list_accessible_personas` crashes with `AttributeError` on another user's attached automation, confirming the guard's necessity) and `test_automation_deliveries_api.py` (ownership mutation-proved: removing the `AutomationInstance.user_id` filter in `list_recent_deliveries` returns another user's delivery). e2e: `delivery-thread.spec.ts` and `persona-card-automations.spec.ts` (`apps/web/e2e/`, on the shared mock-LLM harness) seed a delivery directly via SQL (`fixtures/seedDelivery.ts` — no REST endpoint mints a completed run/delivery; see that fixture's own docstring) and open its thread from the persona card's Automations list (a real `GET /api/conversations/{id}` round trip).

**`"+ Teach a skill"` shipped** — see "Chat — Teach a skill" immediately below.

-----

### Chat — Renaming an automation

Shared `@collhive/chat-ui`, so web and desktop get it together; the mobile app has no Automations screen, and gets the new names through the conversation titles and the Running rows and delivery threads the server already sends.

- **Where.** A **Rename** button in the Automations list row's actions (beside Run now / Delete), a pencil beside the name in the composer toolbar, and a pencil beside the name on the automation page (`AutomationInstanceScreen`, for an employee's own automation and for their instance of an admin blueprint). All three open the same inline field (`AutomationNameEditor`) in place of the name.
- **Behaviour, as a conversation rename.** Enter saves, Esc cancels, a blur saves when the text changed and cancels when not. The text is trimmed, the field stops at 255 characters, Save is disabled while the text is empty and a line says "A name can't be empty." The new name is applied at once and rolled back if the server refuses; the field stays open with the reason under it: a name another of the employee's automations already has (case and surrounding spaces ignored; the line names it), a name that is too long, or "Couldn't rename. Check your connection and try again." Sidebar rows (Running, Deliveries) refetch on success, so the new name shows without a reload; the run-log and delivery conversations are retitled by the server, unless the employee had named them.
- **An instance of an admin blueprint** is renamed for this employee only; nobody else's name, and the library's, change. While the employee's own name is set, the page shows **Use the shared name**, which drops it so the shared name (and any later admin rename of it) shows again; typing the shared name does the same. Turning a shared automation off keeps the name; **removing it (deleting the instance) and enabling it again drops the employee's own name**, because the instance row is recreated. (Disabling and re-enabling is a soft disable here, which keeps the instance.)
- **Admin library.** The blueprint row's `⋯` menu gains **Rename** (between Edit and Delete): an inline editor band above the table (the admin portal has no typed-input dialogs) with one Name field, Save and Cancel; its text says it renames the automation for every employee who has not given it a name of their own. A refusal shows under the field and keeps the band open.
- **Starter flow.** A typed name that is already taken is refused (409), shown under the name field. Leaving it empty creates "Untitled automation", numbered "Untitled automation 2", "3", ... when taken.

### Chat — Delivery threads

> Shared components in `@collhive/chat-ui`/`@collhive/chat-core` — Electron and web both inherit with zero `apps/` changes. Gives a delivery conversation — opened from the persona card's thread row (the Deliveries row was the original entry point) — the strip, divider, and follow-up affordances the original design draws; extends the runner (`backend/automations/graph_runner.py`) so a FAILED run gets a per-run delivery thread too, stating the refusal reason, symmetrically with a successful run's own delivery. The automation creation and instance-detail screens (Board mode, run history) are described in their own section below.

**Runner: a failed run now gets its own per-run delivery thread (`_deliver_run_failure_message`, `graph_runner.py`).** Before this change, every failure branch in `run_graph`'s error matrix (`OAuthConsentRequired`, `_UnattendedRunNeedsAttention` [policy_blocked/clarification], `AutonomyCeilingError`, `RBACDeniedError`, `SkillUnavailableError`, `UndeclaredToolError`, `AutomationGraphUnsupportedError`, `AutomationLoopListRefError`, `AutomationLoopAllIterationsFailedError`, `LLMTransientError`, the generic `except Exception`) delivered its owner-facing notice to the MONITORING conversation only — a failed run never reached its own `delivery/chat` step, so it never created a delivery conversation or wrote an `automation_run_deliveries` row, leaving it invisible to both the deliveries list (the thread strip's data) and `list_conversations`'s delivery join (a real, then-standing gap: `test_manual_run_clarification_does_not_spawn_delivery_conversation` explicitly asserted the OLD behavior — see that test's own docstring for the exact prior assertion this change replaces). Now, whenever the automation has a `delivery/chat` step to attribute a thread to (`automation_run_deliveries.step_id` is NOT NULL — nothing to key a thread on otherwise, so a delivery/webhook-only or monitoring-only automation's failure stays monitoring-only, unchanged), every failure branch ALSO creates a brand-new conversation, pins the automation's own persona onto it (see below), delivers the SAME already-sanitized, reason-specific text, and records the delivery — giving a failed run "one delivery thread per run," symmetric with a successful `per_run` delivery. The four refusal reasons a thread can state, unchanged wording from the pre-existing monitoring-only messages: **RBAC denied** (none of the owner's personas offers the pinned skill — names the skill and asks the owner to get connected to a persona that offers it, never leaks which internal check fired), **policy blocked** (the Chat Policy guard refused the prompt), **clarification needed** (an ai_step asked a question an unattended run can't answer), and **generic error** (`AUTOMATION_GENERIC_ERROR_MESSAGE`, the same two-tier-sanitized string every other unhandled-exception branch already used — never the raw exception). See `ARCHITECTURE.md` §Automations for the exact status/branch mapping (`AutomationRunStatus`) and the mutation-proved backend tests.

**Runner: the delivery persona is the first offering persona in the owner's picker order (`_pin_delivery_persona`/`get_pinnable_persona`, `backend/automations/runner.py`/`_automations_engine.py`; re-keyed, first-in-order).** At creation, a delivery (or failure) conversation gets a persona selection via `conversation_personas` (the same mechanism the chat picker's first frame writes): the **first** of the owner's connected, enabled personas — in the order the owner's persona picker lists them — that is attached to the automation (`persona_automations`); with none it is left unpinned (unrelated to the delivery list's own cosmetic-avatar "first attachment wins" convention). A pinned thread lets a follow-up route to that persona through the ordinary chat engine, with **no new frontend wiring**: `ChatScreen`'s composer machinery already reads `ConversationDetail.personas`. **An unpinned delivery thread has no selection**, so its composer is disabled with the *"This conversation has no persona to talk to — pick a persona to continue, or start a new conversation."* notice and the **"Pick a persona"** re-pick above; a follow-up that reaches the server anyway is refused with `persona_required`. Wrapped in a SAVEPOINT, like every other bookkeeping write in this module — a pin failure must never fail the delivery itself.

**A structural gap this change closed, found only by running the e2e spec live, not by unit/integration tests:** `hydrateTurns` (`useChatEngine.ts`) built a `Turn` only starting from a `role: "user"` message — silently dropping ANY assistant message with no preceding user message in the same conversation. A delivery (or monitoring) conversation's very first message is EXACTLY this shape (`_deliver_message` persists it directly; the ai_step's rendered PROMPT lands on the MONITORING conversation instead — see `ARCHITECTURE.md`'s Automations section), so before this fix, opening a fresh delivery thread with no follow-up yet rendered as a completely empty conversation — the delivered content was invisible. `hydrateTurns` now treats a leading (or any run-of) assistant-only message as its own turn (`userText: ""`), and `MessageBubble.tsx` omits the user bubble entirely when there's nothing to show (`userText` empty and no attachments) rather than rendering an empty gold pill — matching the original design, where a delivery thread's first message is the assistant bubble alone.

**The delivery-thread strip (`DeliveryThreadStrip.tsx`), shown above the message column whenever the open conversation IS a delivery.** Matched against the already-fetched deliveries list (`useDeliveries`) by `conversation_id` — no separate fetch; every field the strip needs (`display_name`, `run_at`, `status`, `token_usage`) already rides on `AutomationDeliveryOut` (extended this change with `run_id`/`automation_id`/`instance_id`/`status`/`token_usage` — additive fields only, see `ARCHITECTURE.md`). Renders the persona pill (when the automation has one attached), `"{display_name} · delivery thread · run {weekday day month HH:MM} · {status}{ · N.Nk tokens}"`, and a `"view automation ›"` bridge. `status` renders as a short human word (`success → "ok"`, `rbac_denied → "rbac denied"`, etc. — never the raw snake_case value), colored `--color-success` only for `"success"`, `--color-error` for everything else. Token usage (`{input_tokens+output_tokens}`, `"N.Nk tokens"` above 1000, plain `"N tokens"` below) is omitted entirely when the run dispatched no ai_step (`token_usage` is `null`) — never a misleading `"0 tokens"`. **`useDeliveries` is called with the server's MAX limit, not its default (`ChatScreen.tsx`'s own `AUTOMATION_DELIVERIES_MAX_LIMIT` local, mirroring the backend constant of the same name):** this strip's `conversation_id` match is a `.find()` over that fetched list, so at the server default (20) the lookup silently misses for anything older than the caller's 20 most recent deliveries — fetching the max page narrows, but does not eliminate, that miss (a caller with more than 100 lifetime deliveries can still fall off); a dedicated "one delivery by conversation/instance id" read is the real fix and is out of scope for this change.

**The strip collapses (decision 2026-12-30).** A chevron button at the end of the strip (a real `<button>`, `aria-expanded`, `aria-label` "Collapse run details" / "Expand run details", brand tokens only) folds it to one line: the persona's icon, the automation name (ellipsis when long) and a status dot coloured by `runStatusColorToken` — its accessible name carries the status ("Status: ok", "Status: error"), so a failed run stays visible. Expanded, the strip is as described above plus the chevron. **One choice for every automation chat, kept in this browser** (`deliveryStripCollapsed` in `localUserSettings`; never on the server): collapse it in one chat and it is collapsed in all of them on this device until it is expanded again. **Before a choice is made** it follows the window width — collapsed below 768 px (`NARROW_WINDOW_MAX_PX`, the same breakpoint that folds the sidebar), expanded above, updating live on a resize or a rotation; once someone chooses, the choice applies at any width. The strip mounts only once the conversation and its delivery have loaded in the browser, so storage and width are read when it first renders — a phone never sees it expanded and then fold. The chevron keeps focus when it toggles, has a 32 px tap target, and a collapsed strip shows a short status word ("error", "running"…) beside the dot for every status but success, so a failure is not told only by colour. Tests: `DeliveryThreadStrip.test.tsx`, `localUserSettings.test.ts`, e2e `delivery-thread.spec.ts` (phone width starts collapsed; an expand survives a reload; desktop starts expanded).

**The in-thread run divider is `RunDivider.tsx`, unmodified by this change** — the existing divider (persisted per `automation_run_id` boundary in `turns`) already draws the "run · {date} {time}" line the original design shows mid-thread; the strip above carries the persona/status/token information the original design's divider does NOT — the two are deliberately complementary, not duplicative.

**The bridge (updated — see the "Chat — automation creation + instance detail" section below for the destination itself):**
- **Thread → automation** — the strip's `"view automation ›"` button deep-links straight to the automation instance view for the delivering automation (`currentDelivery.automation_id` — the blueprint's own id), replacing the original placeholder (the generic Automations screen).
- **Instance → latest thread** — removed: a Running row's name always opens the automation's page, and its threads are rows under it on the persona card.

-----


### Chat — Scrolling (decisions 2026-11-19)

The thread (web and desktop, `@collhive/chat-ui`; mobile has its own) follows one stick-to-bottom model on its scroller.

- **Opening a conversation shows its end straight away.** A sidebar click, a reload, the first load and a cached one alike: the thread is at the bottom in its first painted frame (set in a layout effect, never animated, no frame of the top). It stays pinned to the end while early content grows (images, attachments, Markdown), by observing the content's height.
- **At the bottom, new content follows.** A send, streamed text, a trace row and a note all keep the end in view. It follows without animation, so a stream is never a chain of smooth scrolls; only the employee's own send makes one smooth jump to the end (instant under `prefers-reduced-motion`). "At the bottom" means within 4 px of the end.
- **Scrolled up, nothing moves.** A reader who scrolled up is never pulled down by a chunk, a row or a note. Scrolling back to the bottom follows again.
- **Back to chat** from a screen keeps the position that was there (the end if it was at the end); opening a different conversation goes to its end.

### Installed apps — the chat and Studio on a home screen

The chat and Studio are installable web apps (each has a web app manifest, icons and a small service worker). Chrome and Edge on Android and desktop, and Safari on iOS (Share → Add to Home Screen) and macOS offer to install them; each then opens in its own window with no address bar.

- **Two apps, two names, two icons.** The chat installs as **CollHive**, opening at `/`; Studio installs as **CollHive Studio** (short name "Studio"), opening at `/admin`. They are on separate subdomains, so each installs on its own. Both manifests use scope `/`: Studio's sign-in returns to `/auth/callback`, outside `/admin`, and a narrower scope would send that return out of the app. The icons are drawn from the CollHive mark by `scripts/make-app-icons.mjs` and committed: the chat's is the white mark on the ink ground, **Studio's is the whole mark in ink on the gold ground**, so the two are never confused on a home screen. Colours come from `@collhive/brand`.
- **The offline page.** With no network, opening or reloading a page shows a static page: the app's name, "is offline", a short line and a **Retry** button. It uses the brand colours inline, loads nothing and shows no user data. A page that is already open is not replaced when the connection drops; only a navigation is.
- **Never stored on the device.** The worker keeps only the app's own hashed script and style files (`/_next/static/…`) and the offline page. API responses, the WebSocket, page HTML, `/auth/*`, anything sent with an `Authorization` header, anything from another origin and file downloads go straight to the network and are never kept: conversations are encrypted per user on the server, and a copy on the device would undo that. Signing out (or an expired session) deletes every cache the worker made; the worker itself stays registered.
- **Updates.** A new release's worker replaces the old one on the next navigation and deletes the old release's caches. A page that is already the new build (the first load after a release) shows nothing. A page left open from the old build shows a quiet "Updated. Reload" note and is never reloaded by itself, so unsaved edits and a running turn are safe: the employee clicks Reload, or the next navigation loads the new build.
- **Standalone layout.** The page extends under the notch and the home bar (`viewport-fit=cover`) and keeps its content inside the safe area: the chat's `<body>` (header, sidebar, composer, drawers) and Studio's frame and assistant panel pad by `env(safe-area-inset-*)`. Links that leave the app's origin open in the browser (`target="_blank" rel="noopener"`).
- **The worker is installed after sign-in.** It is not registered on the chat's sign-in pages (`/login`, `/setup`, `/signed-out`): it installs on the page the employee lands on, so it never competes with a sign-in form. Install the app from that page.
- **Signing in inside the app.** Local sign-in, the dev-admin button and OIDC are same-window redirects that return to a path inside the scope; none opens a new window. On iPhone an installed app has its own cookies, separate from Safari's, so the employee signs in once inside the app.
- **Connector sign-in (OAuth).** A connector's consent still opens a pop-up window and reads its result from the window that opened it. Chrome and Edge keep that link in an installed app; Safari on iOS has not been verified there, so the maintainer's device check includes it.

### Chat — Dashboard

> Decided on the maintainer's issue (2026-12-24). Shared in `@collhive/chat-ui` (`DashboardScreen`, `DashboardSection`, `DashboardRow`, `DashboardEntry`; the `dashboard` kind of `ChatPanel`) with its model and read in `@collhive/chat-core` (`deriveDashboard`, `useDashboard`). Web only for now (the native apps are parked).

Activity used to be split across the sidebar one persona at a time. The **Dashboard** is one picture across all of the employee's personas: a **Dashboard** entry at the top of the sidebar, above the personas, opens it in the main panel like the other in-panel screens (`← Back to chat`, Escape, the leave guard). **The landing screen does not change** - the dashboard opens only from its entry.

| Section | What it lists |
| --- | --- |
| **Needs you** | Conversations whose latest turn is paused (an Approve / Decline card, the tool-call limit, a persona's question, anything else waiting for input) or failed; automations that are *Needs tool approval*, in *Error*, or *Waiting for reconsent*. |
| **Running now** | Chat turns in progress and automation runs in progress, each with its persona. |
| **Results ready** | **Unseen finished chat answers only** (the green dot). An automation's result thread is not tracked as unseen (the server keeps no seen state for it), so delivery threads appear under **Recently**, not here. |
| **Coming up** | The next scheduled automation runs from now to 7 days ahead (a past-due time is not listed), soonest first. |
| **Recently** | The last 5 conversations (an automation's run log is not one) and the last 5 automation runs with their status; a run's tokens show only when the employee's Show usage settings include tokens. |

- **Counts and "Show all".** Every heading carries its section's total. A section shows up to 5 items, newest first (Coming up: soonest first), and "Show all (n)" expands it ("Show fewer" folds it back). An empty section says so in one line ("Nothing needs you", "Nothing is running", "No new results", "Nothing scheduled in the next 7 days"). Recently is always the five plus five.
- **Rows** reuse the sidebar's pieces: the activity dot, the persona avatar(s) and name, a status pill (the same `.pill` the automation rows use), the time. A row's title opens the **conversation** or the **automation page**; every item does one of the two.
- **Badge.** The Dashboard entry shows the live count of the **Needs you** items (nothing at zero), with a screen-reader label ("2 items need you").
- **Quick actions** - only where the conversation's own control exists, over the same chat socket:
  - **Stop** on a running chat turn sends the conversation's own `stop` frame (the button is named "Stop <title>"). **Automation runs get no Stop** - there is none anywhere, and the Dashboard adds none: a running run's row only opens the automation page. The server names the conversation on the closing frame of a Stop it stores, and a client ignores a closing frame of a conversation it is not showing, so stopping another conversation never ends the open one.
  - **Approve / Decline** on a paused tool confirm render the conversation's own card (`ToolConfirmPrompt`: the same tool, server and arguments, "Approve and don't ask again" when the card offers it) and send the same `tool_confirm_reply`; the server's ownership and claim checks, the 24-hour expiry and the audit are unchanged. The card goes when the turn resumes (the dot frame follows).
  - A persona's question, a credential prompt, a tool-limit pause and an automation's tool approval open their own page instead.
- **Live.** No polling. Only the user-channel frames that change what it shows - `conversation_activity`, `conversation_added`, `conversation_deleted`, `conversation_seen` and `automation_run_state` (an automation run started or finished) - plus a resync and a change made on an automation screen start one read of `GET /api/dashboard`, **throttled** to one per 400 ms (a turn's end moves several dots at once). A due read waits only while the open chat's answer is finishing (the composer cannot send yet; a turn paused on the employee does not count) and for at most 2 seconds: the read costs the backend the CPU the turn's closing frames need, and must not delay the moment the composer can send again, but a long turn never freezes the Dashboard or its badge. A rename or generated title patches the row in place. Opening the Dashboard reads it and the persona list again, so the automation states and next-run times are fresh; those come from the persona list.
- **Cards.** The Approve card does not announce itself to a screen reader on open (a list of cards would be a burst of announcements); it is answerable only while the chat connection is open and comes back enabled when it returns.
- **Counts are totals, up to a bound.** Needs you / Running now / Results ready and the badge count every conversation of the employee with a dot those sections show (a stopped one is in none of them), up to 200. When the employee has more than that, the headings, the "Show all (n)" link and the badge print the number with a plus - **"200+"** - meaning "at least"; Coming up and Recently are never cut by it. A cut section with no rows does not say "Nothing needs you" (and so on) - it says "None among your most recent conversations".
- **Look.** Brand tokens only, both themes; rows wrap and ellipsize, the panel never scrolls sideways at phone width.

### Chat — screens open in the main panel

Teach a skill, Automations, new automation and an automation's detail (a card's Skills **+**, its Automations **+**, an automation's name, a thread-less run row, the delivery strip's "view automation", or a blueprint just enabled) are not full-window destinations. They open **inside the chat column**: the conversation sidebar (with Workforce, expanded or collapsed to its rail) and the chat top bar (app name, DEBUG/DETAILED switches, user badge and settings menu, WebSocket dot) stay mounted and usable; only the area under the top bar (thread, banners, composer) is swapped for the screen. On Electron the top bar remains the window drag region and the screens' own headers are not drag regions.

- **Back.** Each screen keeps its `← Back to chat` line. It returns to the conversation that was open, with its scroll position and composer draft intact: the conversation is kept mounted and only hidden while a screen is open, so a turn still streaming keeps streaming and has landed when the employee comes back.
- **Other entry points while a screen is open.** Clicking a conversation closes the screen and shows it; New chat, a card's Recent conversations **+** (a new chat with that persona), another Skills or Automations **+**, an automation's name or thread row, a skill load and the settings menu's Automations all switch the same way.
- **Unsaved edits are confirmed.** The "Teach a skill" form (any field or tool choice differing from what it opened with), the automation composer (its draft is dirty; its own discard confirm still answers its Back and Escape), and an instance's Edit form with changed values count as unsaved. Leaving by any other way (a conversation, New chat, another screen, a settings-menu item, Sign out) shows a "Discard changes?" confirm with **Discard** (go where they clicked) and **Keep editing** (stay). Escape goes through the same guard: on an instance's Edit form with changed values it asks "Discard changes?" (an untouched form still just cancels). With nothing unsaved the switch is immediate. A card's Automations **+** has nothing to lose.
- **Width.** The screens keep their own `maxWidth` and now share the row with the sidebar: no horizontal scroll at 1280 px with the sidebar expanded or collapsed. At phone width (under 768 px) opening a screen from the sidebar folds the sidebar to its rail, as choosing a conversation does.
- **Seen marking.** While a screen is open the conversation under it counts as not on screen: a turn that ends there lights its dot, and the conversation is marked seen when the employee comes back to it.
- **Sidebar freshness.** A change made on a screen (create, pause/resume, delete, an Edit saved) refetches the persona list and the deliveries list at once, so the automation rows follow while the screen is still open. A run that settles while a screen is open refetches the deliveries list, the conversation list and the expanded card's automation threads at once; leaving a screen refetches the persona list.

### Chat — automation creation + instance detail

> Shared components in `@collhive/chat-ui`/`@collhive/chat-core` — Electron and web both inherit with zero `apps/` changes (both shells mount the same `ChatScreen`, and every "screen" here — Automations, Teach-a-skill, and now these two — is a client-state-driven screen that opens in the chat column's main panel, not a router route; the sidebar and the top bar stay, see "Screens open in the main panel" below). Replaces the earlier temporary "click → generic Automations screen" target for both the Workforce sidebar's Running row and the `DeliveryThreadStrip` bridge (see above), and closes the Deliveries refetch race (the refetch that used to race the run it was surfacing).

**`AutomationNewScreen.tsx` — the new-automation (Automations **+**) entrypoint's own destination**, reached from any expanded persona's Automations **+** (the strip lists every blueprint the caller can see, regardless of which persona's card opened it; but "build your own" creates the automation ON the card's persona, shown read-only as `on <persona>` in this screen's header):
- **The blueprint strip (`AutomationBlueprintStrip.tsx`)** — one pill per `GET /api/automations/blueprints` row:  a published blueprint appears only when a persona the employee is connected to offers it (the persona attach-automations link), plus any blueprint they already have an instance of. The strip is reached from any Workforce persona card's Automations **+** and lists every blueprint the employee's connected personas offer, not only that card's. An instance whose offering persona is later disconnected or disabled stays as an `"(enabled)"` pill that still deep-links to its instance, with the reason `"none of your personas offers this automation"`; its runs stop (the instance view shows the error *"…none of your personas offers this automation any more — ask your administrator to connect you to a persona that offers it, then resume this automation."*) until the employee is connected again and resumes it. A non-`enableable` pill stays visible, its `enableable_reason` (new field this change — `"no longer offered by your admin"` / `"uses a step that's been disabled"` / `"uses a skill offered by the '<persona>' persona, which you're not connected to"` / `"uses a skill offered by the '<persona>' persona, which is currently disabled"` / `"uses a skill that's been disabled"` / `"uses a skill that none of your personas offers"` / `"none of your personas offers this automation"` / `"runs as the '<persona>' persona, which does not offer one of the skills its steps use"` (a blueprint whose steps run as the offering persona — persona named, never the skill) — a later change re-worded the skill-access reason around persona connections) exposed via `aria-describedby` on a visually-hidden sibling span — **not** a `title` tooltip: a native `disabled` button is unfocusable, so a tooltip-only reason would be unreachable by keyboard/AT. The pill is only truly inert (`aria-disabled`, no-op click) when it is BOTH `!enableable` AND `!enabled_for_me` — an `enabled_for_me` pill ALWAYS stays clickable and deep-links to the automation instance view (`onOpenExisting`) regardless of `enableable`, since that is the only route back to an instance that keeps running after it stops being enableable — mirrors `BlueprintOut.enableable`'s own "flag, don't exclude" posture, now actually reachable end to end.
- **A template that writes.** The enable form opens with a bordered note *"This automation can make changes"* listing, per step ("Step 2: Mail.send"), the tools the caller's own run of that step could call that write, and *"You approve these tools for your own copy after you enable it. Until you do, it still runs, but its changes are refused."* (`AutomationEnableWritesNote`). After **Enable**, the same **"Approve tools for this step"** dialog as an own automation's opens for each step that has tools to approve (with the webhook warning for a webhook-triggered template); **Approve selected** or **Not now** both go on to the automation's page. The approval is the enabler's own, for their own instance; nobody else's, and never the admin's. An enabled template's pill reads *"Daily Digest (enabled) · Needs tool approval"* while a step has a write tool they have not approved (right after an admin edited the step, for example); its page shows the same "Needs tool approval" hint and "Tool approvals, Step N" entries as an own automation's, and the persona card's Automations row shows its "needs approval" tag. Editing their own settings of an AI step on the instance page clears that step's approvals too.
- **The enable flow (`AutomationParamsForm.tsx`)**, opened by clicking a pill — a generic, block-agnostic form: one text field per `parameter_schema` property on every non-delivery, non-trigger step (pre-filled from the blueprint's own default `params`), plus the **schedule editor** (see "Schedule editor" below) when the blueprint has a `scheduled` trigger step. Submitting calls `POST .../blueprints/{id}/enable` with exactly what the form shows — the `normalize_trigger_schedule_override` mutual-exclusivity rule, and every other overlay computation, happens server-side; this form never hand-builds one. A required-but-empty field surfaces the backend's own 400 message verbatim (a known rough edge — no per-field inline validation yet).
- **"build your own"** bridges into the EXISTING `AutomationsScreen`'s own "+ New" starter-creation flow (`initialShowNew` prop, new this change) for a PRIVATE automation, carrying the card's persona (`initialPersonaId` — the screen then skips its persona question and creates on it; opened from the settings menu it asks for the persona FIRST) — "one composer, two hosts" holds here too: this screen is not a second composer implementation, just a second door into the same one.
- On success, navigates straight to the automation instance view for the newly-created instance.

**`AutomationInstanceScreen.tsx` — instance detail**, reached from the Running row or the `DeliveryThreadStrip` bridge above or straight from enabling a blueprint. Works uniformly for the caller's own PRIVATE automation and their own instance of a SHARED blueprint (a Running row can reach either; `DeliveryThreadStrip`'s bridge too, since a private automation delivers too) — which one gates which API surface every action below uses, resolved once per open via whether the automation's id appears in `GET /api/automations/blueprints` (true only for a shared blueprint):
- **Read** — `GET /api/automations/blueprints/{id}/instance` (new this change — see below) for a blueprint instance, the pre-existing `GET /api/automations/{id}` for a private automation. The general route was tried first and found to 404 EVERY enabler of a shared blueprint outright (it scopes on `automation.user_id == caller`, which a shared blueprint's `NULL` user_id can never satisfy) — caught live by this change's own e2e spec, not by a unit test, and is exactly why the new read exists; see `ARCHITECTURE.md` §Automations for the endpoint.
- **Header** — name, status pill (`active` / the raw status word), Pause/Resume (an `error` status shows a dedicated "Resume" calling the resume endpoint instead of the enabled-toggle), Edit, Delete (confirm-before-hard-delete, inline). Pause/Resume/Delete/Run-now each call the instance-scoped route (`updateInstance`/`resumeInstance`/`deleteInstance`/`runInstance`) for a blueprint instance, or the general route (`updateAutomation`/`resumeAutomation`/`deleteAutomation`/`runAutomation`) for a private one — never the wrong one (mutation-proved).
- **Edit** — for a blueprint instance, toggles an inline `AutomationParamsForm` bound to `PATCH .../instance` (params + schedule only — a shared blueprint's GRAPH is never per-instance-editable). For a private automation, opens that automation's composer (`OwnAutomationComposer`) directly — `onEditPrivate` sets the `automations` panel state's `openAutomationId`, which seeds `AutomationsScreen`'s `initialOpenAutomationId`, so the list is skipped and the composer keeps its own data loading and block catalog. The composer's back button reads "← <the automation's name>" (not "Automations"); Back (← and Escape, after the composer's own discard confirm) returns to the automation's page, remounted so a saved change shows. While the list that supplies the row is still loading, the panel shows only a composer-style "Loading…" (the list never flashes); if the load ends without that automation (deleted, or a failed fetch) it goes back to the page, and Escape does the same meanwhile; the leave guard still asks on any other way out of a dirty draft. The settings menu's Automations still opens the list and "build your own" the list's name prompt.
- **Steps (`AutomationStepsSummary.tsx`)** — a read-only, flat per-role list (TRIGGER / ACTION / DELIVERY), matching the original design's own Board rendering exactly. Deliberately NOT `AutomationBoard` (the admin/private composer's card-grid, "+"-picker-bearing component) — that component has no read-only mode today and retrofitting one was out of this change's scope; this is a purpose-built summary instead. The original design's AI-step "skill" pill is not rendered — the user-facing `GET /api/automations/blocks` shape (`AutomationBlockOut`) doesn't expose a step's `source` (only the admin-facing block shape does), and no reliable proxy exists — a scope gap, not a guess.
- **View run log.** A text link at the right of the "Recent runs" heading, shown only when the automation has a run log (`AutomationOut.run_log_conversation_id`). It opens that read-only monitoring conversation through `onOpenThread`, i.e. the leave guard (unsaved Edit changes prompt first).
- **Recent runs (`AutomationRunHistoryRow.tsx`)**, from the new `GET /api/automations/{id}/runs` (below) — one row per `automation_runs` row (never per `automation_run_deliveries` — see the `/runs` note below), date/time, status word, token usage, and `"open thread ›"` when the run produced one; a run with no thread shows its sanitized `error` text instead. "Run now" polls (`pollAutomationRunUntilTerminal`, `@collhive/chat-core`) until a NEW terminal run appears before refetching this list AND bubbling a `deliveries`/`conversations` refetch up to `ChatScreen` — below.

**Closed: the Deliveries/Running refetch no longer races the run it exists to surface.** Before this change, `AutomationsScreen`'s "Run now" called `onRunSettled()` the instant `POST .../run`'s 202 resolved — but the `automation_run_deliveries` row it exists to surface is written later, inside the run's own detached background execution, so the refetch routinely found nothing new. `onRunSettled` now carries the automation id and an ISO timestamp captured just before the run was issued; both `ChatScreen.tsx` (for `AutomationsScreen`'s own Run-now) and `AutomationInstanceScreen`'s own Run-now poll `pollAutomationRunUntilTerminal` — `GET /api/automations/{id}/runs`, at most once a second, up to 30s — until a run that started at-or-after that timestamp reaches a terminal status, and refetch Deliveries/conversations only then. Mutation-proved: dropping the `startedAfter` comparison makes the poll resolve on the very first (stale) run it happens to see.

**Backend, additive:**
- **`GET /api/automations/{id}/runs`** (new) — the caller's own run history for an automation's instance, newest first, ownership-scoped via `load_own_instance` (works identically for a private automation or a shared-blueprint instance — unlike the mutating `/blueprints/{id}/instance*` routes, a plain read has no "orphan a private blueprint's only instance" hazard to guard against, so it is NOT restricted to one kind or the other). `AutomationRunOut.conversation_id` resolves to the MOST RECENT (`automation_run_deliveries.created_at`) delivery for that run — the case (a run that delivers successfully and then fails later in the same graph writes TWO delivery rows for the SAME run) resolves to the LATER one, since that is where the run's own final status/reason actually lives. `automation_runs.status` itself is already the single "worst status" for a run — nothing to merge — so this endpoint inherently renders "one row per run," for free.
- **`GET /api/automations/blueprints/{id}/instance`** (new) — the plain-read instance-scoped twin the mutating routes never needed until this change did; see the bug this fixes, above.
- **`BlueprintOut.enableable_reason`** (new, nullable) — the blueprint strip's `aria-describedby` text (not a tooltip — see above).
- **`EmployeePersonaAutomation.blueprint_id`** (new) — lets a Running-row click-through address the instance-scoped surface (keyed by blueprint id, not instance id) without a second round trip to resolve which blueprint an instance belongs to.

**Deliberate scope gaps (recorded, not silently dropped):**
- No outbound webhook-delivery target-URL field in the enable/edit forms (chat delivery only) — the original designs don't show one either.
- No per-credential webhook display in this change — landed separately, below (the webhook-credentials UI).
- The Steps summary's "skill" pill (see above).

**Tests:** sociable vitest — `AutomationBlueprintStrip.test.tsx` (enableable gating mutation-proved: a disabled pill's click never fires `onSelect`), `AutomationParamsForm.test.tsx`, `AutomationNewScreen.test.tsx` (enable flow end to end against a mocked client), `AutomationRunHistoryRow.test.tsx`, `AutomationStepsSummary.test.tsx`, `AutomationInstanceScreen.test.tsx` (pause/resume/delete/run-now/edit routing to the RIGHT API surface for each of blueprint-instance vs. private automation — mutation-proved for pause; the getInstance-vs-getAutomation read split — mutation-proved; ownership scoping of the run-history fetch), `pollAutomationRun.test.ts` (`@collhive/chat-core` — the `startedAfter` comparison mutation-proved), plus updates to `ChatScreen.deliveryThread.test.tsx`/`ChatScreen.workforceRefetch.test.tsx` for the new bridge targets and the poll-before-refetch shape. Backend: `test_automation_run_history_api.py` (new — ownership mutation-proved, the double-delivery "most recent" resolution), `test_automation_blueprints_api.py` additions (`enableable_reason`, `GET .../instance` — including the exact regression this route fixes, asserted against the general route's own 404). e2e: `automation-view.spec.ts` (`apps/web/e2e/`, shared mock-LLM harness) — seeds a published blueprint via the SAME default blocks `AutomationsScreen`'s own starter flow uses (a `free_prompt` ai_step needs no skill/RBAC seeding and resolves its model from the `supervisor` model list, the same setting the harness already points at the mock), then drives the full flow live: blueprint strip → enable → instance view → Run now (a REAL run through the real graph runner) → the run appears in history with a working thread link → the delivery-thread strip shows it too. Run live against real servers before merge, not just typechecked (the `getInstance`-vs-`getAutomation` bug above was found exactly this way).

**Tests:** sociable vitest — `DeliveryThreadStrip.test.tsx` (status word/color mutation-proved, token formatting, persona-pill omission, the "view automation" click), `ChatScreen.deliveryThread.test.tsx` (the strip's ownership-scoped match — mutation-proved that it renders ONLY for the matching conversation, not merely "a delivery exists somewhere" — and the one bridge left, "view automation", plus a Running row's name opening the automation page with or without a delivery), `useChatEngine.hydrateTurns.deliveryThread.test.tsx` (an assistant-only leading message becomes a turn — mutation-proved — mixed history with a later real follow-up pair, and an error-flagged delivery-only message), `MessageBubble.deliveryOnly.test.tsx` (no empty user bubble — mutation-proved). Backend: new/updated tests in `backend/tests/unit/test_graph_runner.py` (one failure-thread test per refusal reason, mutation-proved by forcing `delivery_chat_step_id` to `None`) and `backend/tests/integration/test_automation_manual_run.py` (two failing runs → two distinct failure threads — "per run, not per automation" — and ownership: another user's failure thread 404s). e2e: `delivery-thread.spec.ts` (`apps/web/e2e/`, on the shared mock-LLM harness, `fixtures/seedDelivery.ts` extended with a `pinPersona` option) — seeded run → persona card's thread row → thread shows the strip + divider + delivered message → a conversational follow-up gets a real reply back (pinned mode, no routing call). Run live against real servers before merge, not just typechecked.

-----

### Schedule editor

> Shared component `ScheduleEditor.tsx` in `@collhive/chat-ui`, used by web, Electron and the admin blueprint composer. Mobile has no automations screen and is out of scope. No natural-language "describe it" box; native inputs only, no new dependency, no design (decision 2026-11-17).

**Where it appears.** (1) The enable flow and the instance "Edit" form (`AutomationParamsForm`), replacing the former raw cron field; (2) the docked step config panel (`AutomationStepConfigPanel`) for a `scheduled` trigger step, which is the composer both the employee's own automation and the admin blueprint composer mount, so one component serves both (it takes a `tone` of `chat` for the full-screen forms or `composer` for the docked panel: same layout, the `--color-text-*` or `--color-composer-*` tokens, square corners, both themes). The automation card subtitle, the automations list row and the Steps summary show the backend's `schedule_summary` ("Mondays at 09:00 (America/New_York)"): every trigger-role step with a `cron` on a response carries it (the response has no block subtype), computed by the same pure `describe_cron` the preview uses (no extra request). It is null for an `interval_seconds` schedule (which wins over `cron`, as in the scheduler), which keeps its "every N" text, and the card, the list row ("Cron {expr} · {zone}") and the Steps summary ("Scheduled · cron {expr} · {zone}") fall back to the raw cron text, zone UTC when unset, when it is null. While a schedule is being edited in the composer the card shows the raw text until the next save. Where an enable/edit form meets a step with an `interval_seconds` (with or without a cron), it shows "This automation repeats every 1 hour." (largest whole unit) and no editor, and an untouched save keeps the interval.

**Layout, top to bottom.**
- **Repeat** (a labelled select): Daily, Weekly, Monthly, Custom (cron), and, only on surfaces that already edited `interval_seconds` (the composer's step panel, not the enable/edit form), "Every N minutes or hours" (a number and a minutes/hours select, minimum 1 minute; it saves `interval_seconds` and no cron).
- **Daily**: a native `<input type="time">`.
- **Weekly**: seven day chips Mon to Sun as toggle buttons (`aria-pressed`, full day name as the accessible name), two shortcut buttons, **Weekdays** and **Weekends**, and the time. No day picked blocks Save ("Pick at least one day.").
- **Monthly**: day of the month 1 to 31 and the time, with the note that months without that day are skipped (day 31 does not run in April).
- **Custom**: a raw 5-field cron text field with a one-line hint of the field order.
- **Timezone**: a text input with a searchable list (a native `datalist` over `Intl.supportedValuesOf("timeZone")`, plus UTC; a short built-in list if `Intl.supportedValuesOf` is unavailable). A NEW schedule defaults to the viewer's zone (`Intl.DateTimeFormat().resolvedOptions().timeZone`); an existing schedule keeps its own, and a saved cron with no zone reads as UTC, as the scheduler does.
- **Preview**: the backend's plain-English `summary` (bold; day ranges and lists are named Monday first, 1-5 is "Weekdays", 6 and 0 "Weekends", 0 and 7 "Sundays"), then the next 3 runs in the viewer's local time (`Intl.DateTimeFormat`); when the schedule's zone differs from the viewer's, each run is followed by the same instant in the schedule's zone with its abbreviation. The browser never describes a schedule or computes a run time: the preview is `POST /api/automations/schedule/preview`, debounced 300 ms, and an answer for a value that has since changed is dropped. The backend's `error` shows inline under the fields (`role="alert"`, tied to the cron and timezone inputs with `aria-describedby` / `aria-invalid`). The second, schedule-zone line appears only when the two zones differ in UTC offset at that run's time (UTC and Etc/UTC show one line). A blank timezone is UTC everywhere: previewed, emitted and saved. Blank time: "Pick a time."; blank or out-of-range day of month: "Enter a day of the month from 1 to 31."; an over-long cron (the preview answers 422): "The cron expression is too long (at most 128 characters)." and Save is blocked. A preview that has not answered in 10 s shows the "could not check" note and does not block Save.
- **Random time in a window**: on every cron mode (Daily, Weekly, Monthly, Custom; not "Every N minutes or hours") a checkbox "Run at a random time in a window" (off by default) opens "Up to [N] [minutes|hours] after the time above" (1 minute to 12 hours; outside that, "The window must be from 1 minute to 12 hours." and Save is blocked) and the line "Each run picks a fresh random time in the window, so it does not land on the same clock time every day." The editor owns `jitter_seconds` with the other schedule keys (`withoutScheduleKeys`) and emits it only while ticked (also when the mode switches back from "Every N minutes" to a cron mode). A spread that is not whole minutes (90 s, set through the chat tool) shows rounded to minutes but is written back unchanged until the amount or unit is edited; a timezone or time edit never rewrites it. The live echo is the backend's own summary ("Every day between 09:00 and 11:00 (America/New_York)"), and the list below it is titled "Next windows - each run happens at a random time inside its window", each line "Tue 25 Nov, between 09:00 and 11:00 (America/New_York)" in the schedule's own zone (a window across midnight reads "between 23:00 and 01:00"); a spread schedule shows windows, never a run time. A spread that reaches the next run (an hourly cron with 2 hours) shows the backend's refusal naming the largest spread allowed. The card subtitle, the list row and the Steps summary show the same window summary, and the list row also shows the concrete `next_run_at` once it is picked; while a draft is being edited their raw-cron fallback gains ", at a random time up to 2 h after", so it never reads as one fixed time. Tests: `ScheduleEditor.test.tsx`, `AutomationStepsSummary.test.tsx`, `automationBoardLogic.test.ts`, `apps/web/e2e/schedule-window.spec.ts`.

**Presets are cron.** Every preset saves a 5-field `cron` plus `timezone`. Re-opening a saved schedule lands on the matching preset: `parseCronToPreset` recognises exactly the shapes `presetToCron` writes (daily `M H * * *`, weekly `M H * * <days>` with ranges or lists, `7` read as Sunday, monthly `M H D * *`); anything else (steps, a month field, names, a day of month together with a weekday) stays Custom with the raw text kept. The editor starts an empty schedule as Daily 09:00 in the default zone and writes it out at once, so what it shows is what gets saved.

**Save is gated on the preview.** Save (the form's Enable/Save button, or the composer toolbar's Save, whose tooltip then says why) is disabled while the schedule is empty or invalid, and while the preview for the CURRENT value has not come back valid. In the composer the verdict is kept per scheduled trigger step after its editor unmounts, but only a DEFINITE invalid verdict (a blank field, the backend's refusal) keeps blocking Save once the step is deselected; a preview still in flight blocks only while the step is open. A preview that fails for any reason other than a 422 refusal (network, 401/403/426/429, 5xx or the 10 s timeout) says nothing about the schedule: it shows a note and does not block: the server validates again on save and answers 422.

**Accessibility.** Every input has a visible label; day chips and shortcuts are real buttons with `aria-pressed`; the preview is an `aria-live="polite"` region; everything is keyboard usable.

**Tests:** `scheduleCron.test.ts` (round trips), `ScheduleEditor.test.tsx` (mode switches write the right cron, Weekdays shortcut, zone default for new vs existing, debounced preview, an error blocking Save, local and schedule-zone formatting), plus Playwright (`apps/web/e2e/automation-view.spec.ts`, `apps/admin/e2e/admin-composer-ui.spec.ts`) setting Weekly through the editor and asserting the saved `cron` + `timezone` and the shown summary.

-----

### Chat — own automations on a persona (decision 2026-10-20)

> Shared components in `@collhive/chat-ui` — web and Electron inherit. Mobile has no automation creation or listing.

An employee's own automation belongs to ONE persona, fixed at create; there is no change-persona action anywhere. The persona is shown read-only wherever the automation appears.

- **Create from a card.** The Automations **+** on persona A's Workforce card opens the new-automation screen with `on A` in its header (`AutomationNewScreen`); "build your own" opens the Automations screen straight at its name prompt (`initialShowNew` + `initialPersonaId`), headed `Runs as A`, and the automation is created on A. No persona question is asked.
- **Create from the Automations screen.** `"+ New"` asks for the persona FIRST (`AutomationPersonaPicker`): a list of the caller's connected, usable personas (`GET /api/personas`), then the name prompt with the choice read-only. With no connected persona it says so.
- **List grouped by persona.** The Automations screen groups rows under persona headings in the picker order (`automationGrouping.ts`). An automation whose persona the owner can no longer reach sits under that persona's heading, after the reachable ones, and its row reads **"Paused: can't reach <persona>"** with Run, Resume and enable disabled. A refused toggle, resume or run shows the server's message above the list. A row whose personal skill was deleted reads "This skill was deleted. Replace or remove this step."
- **Composer (`OwnAutomationComposer`).** The toolbar shows `Runs as <persona>`. The block picker offers only what the persona can run (the persona-scoped catalogue) plus a **"YOUR SKILLS · DO"** group after the actions: the owner's personal skills on that persona, each with the 🔒 only you marker (`PersonalSkillMarker`). Picking one adds a step titled with the skill's name and the marker, with the same `prompt` editor as other AI steps. Everywhere a step is named (cards, panel, fan-in, container select, branch chips, feeds-into, issues list) a personal step reads as its skill, or "Deleted skill".
- **Issue markers.** A step whose skill the persona stopped offering, or whose personal skill was deleted, shows the composer's usual issue marker on its card (named by the message) and the message in its panel. The deleted text is exactly "This skill was deleted. Replace or remove this step." Standing issues come from one validate call per loaded version and never block a save.
- **Write preview.** A personal step follows chat's write rules, so its write-capable tools read **"This step can make changes: <tools>"** in a neutral tone with no danger glyph, never "blocked — writes". Other steps keep the blocked wording.
- **Instance view.** `AutomationInstanceScreen` shows `Runs as <persona>` (or the dormant line, with Pause/Resume and Run now disabled) and lists personal steps by skill name with the marker, or the deleted-skill text.
- **Running list.** Own automations on the persona appear on its card exactly like blueprint instances (see the Running sub-list above).
- **Skill delete.** The personal-skill delete confirmation warns "Used by N of your automations." (see "Delete" above).
- **Admin.** Deleting a persona in the admin portal adds "This also deletes N employee automations." to the confirmation, a number only.

-----

### Chat — per-credential webhook rows on the instance view

> Decision 2026-09-05. Shared component in `@collhive/chat-ui` — Electron and web both inherit with zero `apps/` changes, same as every other `AutomationInstanceScreen` addition. There was no design for this section, so it is drawn in the SAME bordered-rows style as the screen's own "Steps"/"Recent runs" sections — see `WebhookCredentialsSection.tsx`.

The backend mints a per-`trigger/webhook`-step credential and returned it as a `webhooks[]` list (`AutomationOut.webhooks`), but nothing on the instance view read it yet — a blueprint/automation with more than one webhook trigger had no way to see, copy, or rotate any credential past the one the enable/create response happened to reveal. This change closes that gap:

- **`WebhookCredentialsSection`** — one row per `webhooks[]` entry: step name, URL (with a `CopyButton`), auth mode, and (hmac only) the signature header. Rendered on `AutomationInstanceScreen` between the Steps summary and Recent runs, for BOTH a shared blueprint's own instance and a private automation — the same component either way, since both already merge onto the identical `AutomationOut` shape. Empty state ("No webhook trigger on this automation.") when `webhooks` is `[]` — a scheduled-only automation renders no section body, not a blank box.
- **Per-row Rotate**, confirm-then-commit (mirrors the private single-credential list-row UI's own "Rotate secret? …" confirm step, `AutomationRow.tsx`) — calls `rotateInstanceWebhookSecret`/`rotateWebhookSecret` with THIS row's own `rotate_token` (never a hardcoded "first row"; — `WebhookCredentialOut.rotate_token` is always non-null, `step_id` when present else the row's own internal id, so even a legacy `step_id IS NULL` row rotates unambiguously and the backend's ambiguous-rotate 409 is unreachable from this UI). The confirm step is built on the shared `ConfirmModal` primitive — `role="dialog"` with `aria-modal`/`aria-labelledby`/`aria-describedby`, no separate live region (the dialog role plus its own initial-focus/focus-trap/focus-restore handling covers what the -era bespoke `role="alertdialog"` + live region shape existed to provide before `ConfirmModal` existed) — and gets focus when it opens; Rotate/Copy buttons carry a per-row accessible name (`Rotate webhook for <step name>`, `Copy URL for <step name>`); focus returns to the row's own Rotate button when the confirm/reveal transition closes (each is structurally different JSX at that position, so the DOM node is recreated, not reused — an explicit `useEffect`-driven refocus is required or focus silently drops to `<body>`).
- **One-time reveal, never persisted, and independent PER ROW** — the rotated secret is shown through the SAME `WebhookSecretReveal` panel `AutomationsScreen.tsx`'s private single-credential rotate already used, held only in `WebhookCredentialsSection`'s own local state, keyed by row (a single shared slot, the original shape, silently lost row A's still-undismissed plaintext forever the instant row B was rotated too; a map keyed by row lets concurrent independent reveals coexist with no data loss, without needing the queue-plus-serialization shape the two sibling one-time-reveal implementations use for their own, differently-shaped problem). `AutomationInstanceScreen` stores a secret-STRIPPED copy of the rotate response in its own longer-lived `automation` state, so an unrelated re-render (e.g. "Run now" completing) can never resurrect a plaintext secret that was already dismissed (mutation-proved via a mock of `WebhookCredentialsSection` that captures the exact `webhooks` prop `AutomationInstanceScreen` renders it with, since the real component never reads `.secret` off that prop at all).

**The four compat singular fields are retired, not just superseded.** `AutomationOut.webhook_url`/`webhook_secret`/`webhook_auth_type`/`webhook_signature_header` — kept by an earlier backend change only until "the UI reads the list directly" — are gone from the OpenAPI schema entirely now that it does. Every remaining client-side reader moved onto `webhooks[]`: `AutomationRow.tsx`'s list-row webhook-URL display (now `webhooks[0]`), `AutomationsScreen.tsx`'s row-level rotate handler, `useAutomationDraft.ts`'s composer-save reveal queue (now reveals EVERY newly-minted entry, not just the first — a save can mint more than one new webhook-trigger credential at once, a latent gap the singular field could never have exposed), and `automationBoardLogic.deriveCardSubtitle`'s Board-card webhook subtitle (now matched to its OWN step by `step_id`, not "the first entry regardless of which step this card is").

**Tests:** sociable vitest — `WebhookCredentialsSection.test.tsx` (a row per entry; rotate wiring proved per-row by clicking the SECOND of two rows and asserting the exact `rotate_token` passed — mutation-proved; a legacy null-`step_id` row rotates with its OWN `rotate_token`; the reveal-once panel, and that it stays gone after Done even across a re-render with the same props — mutation-proved; rotating a SECOND row while the first's reveal is still on screen does not lose the first's secret — mutation-proved; the ambiguous-rotate 409 surfaced with its real backend reason, not a generic fallback; the confirm prompt is a ConfirmModal dialog naming the step and gets focus on open; focus returns to the row's own Rotate button after Cancel/Done; the empty state; per-row accessible names), `AutomationInstanceScreen.test.tsx` additions (renders the section from `automation.webhooks`; a BLUEPRINT instance rotates via `rotateInstanceWebhookSecret` and a PRIVATE automation via `rotateWebhookSecret` — never the other; the revealed secret is gone after Done), `AutomationInstanceScreen.secretStripping.test.tsx` (new — mocks `WebhookCredentialsSection` to capture the exact `webhooks` prop across renders and asserts the post-rotate one never carries the plaintext secret; mutation-proved by deleting the strip), `useAutomationDraft.test.ts` addition (a save minting TWO new webhook-trigger credentials at once reveals BOTH, not just the first; mutation-proved against a `.slice(0, 1)` regression), `apiError.test.ts` additions (the new object-`detail`-with-`.message` branch), plus fixes to every pre-existing test that constructed a `webhooks`-bearing `AutomationOut` fixture using the retired singular fields (`AutomationsScreen.test.tsx`, `AutomationBoard.test.tsx`, `useAutomationDraft.test.ts`). Backend: the removed fields' absence from every mint/rotate/get/list response is asserted directly (`test_automation_per_trigger_webhooks.py`) — mutation-proved by reinstating one singular field on the schema and confirming that assertion goes red; further tests assert `webhooks` is present on PATCH/resume responses for both the private and instance-scoped surfaces (`test_automation_webhooks.py`, `test_automation_per_trigger_webhooks.py`) — mutation-proved; the `rotate_token` is asserted to make a legacy row's ambiguous-409 unreachable (`test_automation_per_trigger_webhooks.py`). e2e: `automation-view.spec.ts` extended with a two-webhook-trigger-step blueprint — both rows render on enable, rotating one leaves the other's URL/secret untouched, confirmed by the OTHER credential's own `secret_hash` being byte-identical before/after in the database (the original assertion checked only the non-secret URL and the always-null `secret` field, neither of which could ever fail even if the wrong row had been rotated).

-----

### Chat — per-user static credential prompt

> Shared components in `@collhive/chat-core`/`@collhive/chat-ui` — Electron and web both inherit with zero `apps/` changes, same pattern as every other `MessageBubble` addition. Mirrors the existing OAuth consent UI's shape (a `Turn` status + a component rendered inside `MessageBubble` in place of the response) with no popup step, since there is no authorize-URL to redirect to. No mobile counterpart yet — `apps/mobile`'s own `MessageBubble.tsx` renders neither this nor `needs_credential`; see `ARCHITECTURE.md` §Static Credential Auth for the full design.

A tool call on a `credential_scope=per_user` MCP server with no credential stored for the caller yet sends a `needs_credential` WS frame (`mcp_server_id`, `mcp_server_name`, `credential_scheme`) — the credential-entry counterpart to `needs_consent`. `useChatEngine` sets the turn's `status` to `"needs_credential"` and holds back sending and attaching (the textarea stays typable), same as `needs_consent` does, but with none of the popup/declined-consent bookkeeping (`handleNeedsCredential` is a plain state set — there is nowhere to redirect to yet).

**`CredentialForm`** renders inline in `MessageBubble`, in the same slot `InlineConsentMessage`/`ConsentPopupStatus` occupy for OAuth: one field (labelled "Credential", reusing `PasswordInput`) for `bearer`/`header` schemes; two fields ("Username" + `PasswordInput`-based "Password") for `basic`, combined client-side into `"<username>:<password>"` on submit — the employee never sees or types base64 (`build_static_auth_header` does that server-side). Required-field validation is inline, above the action row, matching `TeachSkillScreen`'s own inline-error convention rather than a toast. Two actions: **Connect** (submits) and **Dismiss** (cancels the turn with `"Connection cancelled."`, mirroring the existing but previously-inert `InlineConsentMessage.onDismiss` — is the first caller to actually wire a dismiss action through).

**Submit → retry.** `submitCredential` calls `PUT /api/me/tokens/{mcp_server_id}` (the new `setMyCredential` api-client method) and, on success, retries the turn's original message — the same "resolve, then replay" shape `handleInlineConnect` uses after a successful OAuth popup. A failed submit (e.g. the server rejected an empty/invalid credential) renders the backend's error message inline and leaves the form open, rather than clearing the turn.

**Managing a stored per-user credential** goes through the SAME integrations panel (`TokensPanel`) OAuth connections already use — a per-user static credential lives in the identical `oauth_tokens` row shape, so `GET /api/me/tokens`/`DELETE /api/me/tokens/{id}` already list and disconnect it. `TokensPanel` tells such a row apart from a real OAuth connection via `MeTokenOut.is_static_credential`/`credential_scheme` and renders a **Replace** button next to Disconnect for it — clicking Replace opens the same `CredentialForm` inline (one field, or username+password for `basic`, exactly as it renders in the chat turn), and submitting calls `PUT /api/me/tokens/{id}` (`useMyTokens.setCredential`) then refetches the list, so the row's metadata (e.g. "last refreshed") updates in place. A real OAuth row never shows Replace — there's nothing to type in for it. Disconnect remains the only removal path.

**Tests:** `CredentialForm.test.tsx` (sociable vitest — field shape per scheme, bearer/header submit the typed value verbatim, basic combines `username:password`, both required-field validations, a failed submit's error renders, Dismiss never calls `onSubmit`). Backend: `test_failed_turn_persistence.py`'s `test_needs_credential_persists_no_assistant_message` (mirrors the existing `needs_consent` case) and the full real-dispatch proof in `test_mcp_static_credentials.py` (see `ARCHITECTURE.md`). No e2e spec yet for the credential-entry round trip through a live chat turn — a deliberate gap, not silently skipped.

-----

### Chat — model recovery and ↻ Retry

> Shared components in `@collhive/chat-core` / `@collhive/chat-ui` — web and desktop inherit; mobile (`apps/mobile`) renders the same states in React Native — see **Mobile** below. Follows the chat style: muted italic status lines, link-style actions in `var(--color-warm-authority)`, no modals.

**Environment start line.** While an execution-environment sandbox starts for the pending turn, a muted italic 12px line in `--color-text-muted` sits under the recovery line, one per environment in arrival order: "Starting «<environment>» environment…".

**Live view.** A tool call whose live view is on (a service tool, or an environment's declared tool) can show the employee what it is doing while it runs. **Nothing is drawn until the first picture or status line arrives**; a call that never sends one, a view that cannot be opened (the call has no viewers left, or it is not the employee's) and a failed connection all look the same as a call with no live view: no placeholder, no error, no toast. Once something arrives, under the running tool (below the environment start line) sit a small uppercase "Live view" label (`--color-text-secondary`), the latest picture (at most 360 × 240 px, a 1 px `--color-border-dark` border, alt text "Live view of <tool>"), and the latest status line (12 px, `--color-text-secondary`, in a polite live region that exists from the start so the line is announced as it changes). Only the newest picture is kept: each one replaces the one before, never stacked. The picture is a button (keyboard reachable, `aria-expanded`, "Enlarge the live view of <tool>" / "Make smaller the live view of <tool>") that toggles it in place up to the width of the answer and 720 px high; there is no dialog. When the call ends the live view disappears and, if the call sent a picture, its **last frame** appears with the answer's other files as an ordinary image card named `live-view-<tool>.jpg` (the model is not told about it). Live only: **a page reload, or a dropped connection that resyncs, during a call shows no live view for that call**; the last frame still arrives with the answer. An automation run shows no live view; its last frame is delivered with its output like any file.
- It disappears when the sandbox is ready.
- On a failed start it becomes plain employee copy from the backend, in the same style, until the turn ends: "The «<name>» environment is busy right now: too many sandboxes are running. Try again in a few minutes." for a ceiling, otherwise "The «<name>» environment couldn't start. If this keeps happening, contact your administrator.". The fallback when the message is empty is "The «<name>» environment couldn't start.". It never shows runner or Docker details.
- Lines are keyed by environment id, so two environments with the same display name each get their own line.
- It shows whatever the Detailed view setting, never for a reused session, and never on reload.
- **Accessibility:** web has a polite live region present for the whole pending turn, so a start and a failure are each announced once. Mobile uses Android `accessibilityLiveRegion` and an iOS `announceForAccessibility` once per environment and state. A rehydrated turn announces nothing.
- Shared by web and desktop (chat-ui `EnvironmentStartLines`); mobile has its own `EnvironmentStartLines`.

**Progress line.** In the standard view (Detailed view off), a running turn's bubble says what the turn is doing, in place of the fixed "… is working…": **"Choosing who should answer…"** (the Supervisor picks between two or more personas), **"Thinking…"** (a model call, no tool running), **"Using <server>…"** (a tool call the access checks allowed; the MCP server's or environment's display name only, never the tool, its arguments or its result), **"Reading the results…"** (a tool returned, or failed, and the model is reading it) and **"Asking <persona>…"** (a consult). Until the first step arrives it reads "<app name> is working…". It is one line, the latest step, muted italic like the line it replaces, and not announced to screen readers (it would chatter). It shows exactly where "… is working…" showed — pending, no answer text, not waiting to start, not paused, not regenerating — and also gives way to the recovery line and to an environment start: while either shows, the progress line is hidden (they say more; after one retry the recovery line stays until the answer streams). It disappears as soon as answer text streams. With Detailed view on, the bubble shows the trace panel as before and no progress line. A tab that opens or reloads the conversation midway shows the current step. It comes from the always-sent `progress` frame, never from trace events; nothing is stored.

**Chained personas (several answers to one message).** With two or more personas selected, the answer may come as several bubbles, one per persona that answered, in order, each under its own persona pill, streaming like any answer, and each can be copied, branched and has its own usage. The employee's message is drawn once, above the first bubble. Between two bubbles, while the router picks the next persona, the new (still empty) bubble's running line reads **"Choosing the next persona…"** (the `routing_next` progress; muted italic like the other progress lines, hidden with Detailed view on); if the router finds nothing more to ask, that pending bubble disappears and the answers already written stay. Stop ends the whole chain and keeps the bubbles already written; a pause (tool approval, a question, the tool-call limit) shows in the bubble of the persona that paused, and after the answer that persona carries on. A failed step shows its error with ↻ Retry under that step's bubble; Retry re-runs that step only. A reload shows the same bubbles (a later bubble is never mistaken for a retry). The admin sets how many personas may answer one message under System → Chat & Data → "Personas per turn" (below).

**The turn's dot.** The conversation's latest reply carries the sidebar's activity dot next to the persona pill, in both views: "Working" (pulsing) while the turn runs, then its outcome — "Results ready", "Needs your input" (a pause for consent, a credential, the desktop or the tool-call limit), "Failed" (an error, or a turn on another device that stopped sending signs of life — the dot turns at the same moment as "This answer stopped"), "Stopped". Same labels, tokens, `role="img"` text label and reduced-motion rule as the sidebar (`turnActivity` in `@collhive/chat-core`). Older replies show no dot.

**Recovery line.** While a turn is pending, the model's own recovery shows in the bubble in place of the progress line, whatever the Detailed view setting: **"Model busy — retrying…"** when it retries after a transient error (`llm_retrying`), **"Switched to the backup model"** when it moves to the next backup of the setting's list (`llm_fallback`, once per hop — walks the whole expanded list; the later event wins). Muted italic, 12 px. Once the answer (or the error) arrives the line stays as a quieter 11 px note above it — "Model was busy — retried" / "Switched to the backup model". It comes from the always-sent `recovery` frame, and on reload from the stored trace. **With the turn's details shown** (Detailed view on — and allowed by the workspace's Detailed view mode — or, on web, the debug view), a switch names the backup by its display name: **"Switched to the backup model (Mistral Large)"** — the last hop's model, live and in the note, and after a reload; with details off it stays generic, and under `locked_off` the server sends the name only to a turn with the debug grant. Detailed view keeps its full trace rows as before, plus one row per backup the walk passed over (`llm_fallback_skipped`): "↷ Skipped <name> (backup N, model disabled / provider disabled / can't read the attachments / unavailable)" — a skip changes nothing in the recovery line. Those rows name every model by its display name, and each step's line names the model(s) that answered — see "Agent Trace Panel (Detailed View)".

**Last seen alive.** A turn this client is **not** streaming (after a reload, on another device or tab), still running elsewhere, shows **"Still working on another device or tab — last seen alive 20 s ago"** with no ↻ Retry. Once the server reports it stopped, or locally once the age passes 120 s (`HEARTBEAT_STALE_MS`, which mirrors `CHAT_TURN_HEARTBEAT_STALE_SECONDS`), it shows **"This answer stopped — last seen alive 14 min ago"** in the error colour, with ↻ Retry.
- The age ticks locally from the server-computed `heartbeat_age_ms`.
- **Refresh:** there is no timer. A turn running on another device, tab or backend copy is followed live over the server's bus (it has an `active_turn`, so it shows as "… is working…", not as this line); this line is only what a read shows when the stored state is all there is. The one catch-up is **on app focus** (`PlatformAdapter.onAppFocus`; mobile uses AppState; the window's `focus` elsewhere): the open conversation is read again, never over this client's own in-flight or paused turn (`isTurnInFlight`).
- **Attempts:** a running ↻ Retry attempt under a failed prompt gets its own attempt turn showing the line, and while it runs no ↻ Retry is offered anywhere. A send clears older lines.
- A prompt from before the heartbeat existed (no heartbeat) keeps "Still working on this — reload to check.".
- **Accessibility:** the ticking text is `aria-hidden`; a hidden polite copy announces only the state, once per change. On mobile: the Android live region, and iOS `announceForAccessibility` once per state.

**Retry countdown.** Each retry's `recovery` frame carries `wait_ms`, `attempt` and `max_attempts`, so the pending line counts down. chat-core keeps `Turn.retryWait` `{attempt, maxAttempts, waitMs, deadline, modelName?}`, where the deadline is the frame's receipt time plus `wait_ms`. A later frame replaces it. Streamed text marks it ended: the countdown stops, but the line keeps its facts and what was announced. A backup switch, the answer or an error clears it, and it is never restored on reload. A frame names its turn (`turn_id`), and the client drops one naming another turn; the background title's model sends no `recovery` frame at all. One shared formatter (`chat-core/duration.ts`) writes durations as "45 s", "1 min 20 s", "1 min", "1 h 2 min" or "2 h", rounding seconds up.
- **Details off:** **"Model busy — retrying in 1 min 20 s"**, ticking each second. It never names the model. At 0, or once the answer starts, the line falls back to "Model busy — retrying…".
- **Details shown:** **"Retrying Claude Sonnet (rate limited, 429) — attempt 2 of 3, waiting 17 s (Retry-After) — retrying in 12 s"**. The trailing countdown disappears at 0 and once the answer starts; the rest of the line stays.
  - The reason is `error_kind` when present ("overloaded"). Otherwise it is the kind the status names, followed by the code: "rate limited, 429", "unavailable, 503", "timeout, 504", "overloaded, 529". A bare code is shown for an unmapped status, and "network error" when neither is present. This applies to older stored rows too.
  - The wait source reads "(Retry-After)", "(quota resets)", "(backoff)" or "(fixed)".
  - Before this attempt's trace row arrives, the line shows the frame's numbers without a reason. With no model name (details turned on mid-wait, before a frame that carries one), it reads "Retrying — attempt 2 of 3, waiting 17 s", never a placeholder name.
- **Detailed-view trace lines** (web, desktop, Studio Assistant, mobile):
  - `llm_retrying` adds the provider's rate-limit headers after " · ", e.g. "· remaining 0 requests, resets in 12 s". A reset reads as a time (`chat-core` `formatResetWhen`): under an hour away "resets in 12 min" (under a minute "in 45 s"); further away, in the viewer's local time, "resets at 00:00 (15 Oct)" ("at 17:30 today"; another year adds it); already past, "reset at 22:00 (13 Oct)"; several families are labelled ("requests reset at …"); a value nobody could parse is shown as sent. A wait for an exhausted quota reads "waiting 30 s (quota resets)", and a skipped model "Quota resets in 9 h 30 min — over <model>'s limit; switched to <backup>". These headers never appear in the bubble line.
  - An over-cap switch reads **"Provider asked to wait 2 h — over Gemini 2.5 Pro's limit; switched to Mistral Large (backup 1)"**.
- **Accessibility:** the line stays an `aria-live="polite"` region, but **only the attempt text is announced**, never each tick: the ticking text is `aria-hidden`, and a visually hidden copy carries the stable text. That text comes from the `recovery` frame alone, so it changes only when a new retry's frame arrives — not when its trace row follows, not at 0, and not when the answer starts. Details off: **"Model busy — retrying in 5 s (attempt 2 of 3)"** (the attempt is included so two retries with the same fixed wait are each announced; the visible countdown leaves it out). Details shown: **"Retrying Claude Sonnet — attempt 2 of 3, waiting 17 s"** (the frame's facts; the reason and wait source appear only in the visible line). On mobile, the ticking `Text` is hidden from accessibility; Android uses a clipped, transparent live-region copy, and iOS calls `announceForAccessibility` once per new attempt, never per tick, never as the answer starts, and never for the after-turn note.

**↻ Retry.** A small link-style **↻ Retry** under the error line of a failed turn whose error is retryable (the `error` frame's `retryable`; a frame without it counts as not retryable), and under the "Connected to X. Ask again to continue." line of a turn paused for consent or a credential and not resumed automatically. Shown on the **latest turn only**, so an old prompt can't be re-fired; shown but **disabled** (45 % opacity, tooltip "Wait for the current answer to finish") while any turn is pending. Clicking re-sends the same prompt as a new attempt — same text, same stored attachments, same persona selection, same invoked `/` skill — rendered as a new assistant bubble under the same prompt: the failed turn stays above as the record, and the user bubble is not drawn a second time.

**With kept tool calls.** When the server kept the failed turn's tool calls, **Continue** sits before ↻ Retry — see "Chat — Continue a failed turn" below.

**Accessibility.** The ↻ glyph is hidden from assistive tech (the button reads "Retry"); the confirm question and the recovery line are polite live regions (`aria-live`; `accessibilityLiveRegion` on Android, and on iOS — where that prop does nothing — `AccessibilityInfo.announceForAccessibility` with the same text, for the live recovery line only, never the after-the-fact note); focus moves to the confirm's Retry when it opens — to Cancel while a pending turn disables Retry, including one that starts while the confirm is open — and back to ↻ Retry on Cancel (web).

**Inline write confirm.** When the failed turn had already dispatched an explicitly mutating tool (`wrote_tools`), the first click replaces the control, inline in the bubble, with: "This turn already ran `create_order (Inventory)` — retry anyway?" followed by **Retry** and **Cancel** (muted). Retry re-sends; Cancel puts ↻ Retry back and sends nothing. No modal. With no write dispatched, Retry is immediate.

**Reload and reconnect.** A reloaded conversation shows a prompt once, with each attempt's reply beneath it (the error, then the answer). Whether its latest prompt offers ↻ Retry is the **server's** decision (`MessageOut.retry`), made by the same rule a retry is enforced with — the client never guesses. A failure a retry cannot fix (an input, access or configuration error — its code is recorded with the attempt) shows no Retry after a reload either, exactly as live; and a reloaded Retry re-sends the `/` skill the prompt invoked, even after a pause or a dropped connection: when allowed, the prompt's last bubble offers ↻ Retry (a prompt with no reply at all reads "No answer was received for this message."), and the write confirm names the tools the server found its attempts dispatched. When the server cannot tell (an older turn's record, an attempt that was never audited), the confirm is generic: **"This turn may already have run tools — retry anyway?"** with Retry / Cancel. When the prompt **may still be running** on another connection (another tab or device sent it a moment ago and nothing is recorded yet), its bubble shows neither Retry nor "no answer", only a muted italic **"Still working on this — reload to check."** — chosen over a blank bubble so the employee knows to wait and where the answer will come from. After the connection drops and comes back, the open conversation is re-read, so a turn lost with the connection shows the same way, warning included.

**Mobile.** `apps/mobile` drives the same chat-core engine (`retryTurn`, `canOfferRetry`, `buildHydratedTurns`, the reconnect re-read), so its states, rules and copy are the ones above; only the rendering is its own (`MessageBubble` + `RetryControl` in `apps/mobile/src/components/`). Differences, all from the platform: there is no hover tooltip, so a disabled ↻ Retry tells assistive tech instead — `accessibilityState={{ disabled: true }}` and the hint "Wait for the current answer to finish" — and dims to the same 45 %; each action is a `Pressable` with `accessibilityRole="button"` and a spoken label (**"Retry this message"**, **"Retry anyway"**, **"Cancel"**) and an 8 pt `hitSlop` for a finger; the inline write confirm puts its question on one line and Retry / Cancel on a row beneath it, rather than wrapping them in one line, for a narrow screen. Still inline in the bubble — never a native `Alert` or modal. Colours are `@collhive/brand/colors` (`warmAuthority` for Retry, `textMuted` for Cancel and the recovery line), tool names in the monospace face mobile already uses. "Reload to check" on mobile means tapping the open conversation again in the history drawer, which re-reads it in place (not while a turn of its own is running, and a re-read that a send overtakes is dropped — the same guard as the reconnect re-read — so it never replaces the live turn); before the runner workers that tap blanked the conversation.


### Chat — Regenerating a dropped answer

> Same family as the recovery line above — same placement in the bubble, same muted italic style, same live-region rules — on web and desktop (`@collhive/chat-ui`'s `MessageBubble`) and mobile (`apps/mobile`'s RN `MessageBubble`). One copy for all three, in `@collhive/chat-core`'s `regenerationNote`.

**When.** An answer that fails after part of it was shown is written again once, tools-free (ARCHITECTURE.md §The Subagents). The `stream_reset` frame discards the streamed text (chat-core empties `responseText` and sets `Turn.regenerating` / `Turn.regenerationReason`), so the partial answer never sits next to the regenerated one.

**The note.** Until the regenerated text starts streaming, the note stands in place of the discarded text (and of "… is working…"): **"↻ Connection dropped — regenerating the answer (backup model)…"** — or "(same model)" when the persona has no backup — for a dropped connection, **"↻ The model failed mid-answer — regenerating…"** for a model error. Once the regenerated text streams, and after the answer, a quiet note stays above it: **"Regenerated after a dropped connection"** / **"Regenerated after a model error"**. A reload rebuilds the quiet note from the stored `llm_stream_regenerated` trace row.

**A model that ran out of output room** (`model_output_limit`, every model of the list, one retry each, hit its output limit before writing anything): the turn ends like any retryable failure, the error line "The model ran out of room before it could answer. Try again." with ↻ Retry under it. No mention of admin settings — the employee can only try again; the admin's remedy is the model's Max output tokens (Providers → Models).

**A failed regeneration** (`answer_interrupted`) shows no note: the turn ends like any retryable failure — the error line and ↻ Retry, under whatever the regeneration had streamed.

**Accessibility.** The note is a polite live region (`aria-live="polite"`; `accessibilityLiveRegion="polite"` on Android); on iOS the live note is announced once (`AccessibilityInfo.announceForAccessibility`), never the quiet one.

-----

### Chat — Continue a failed turn (decisions 2026-10-21)

> Shared components in `@collhive/chat-core` / `@collhive/chat-ui` (web and desktop) and `apps/mobile`'s own `ContinueControl`. Builds on ↻ Retry and Continue. Tokens only; icons are lucide with `aria-hidden`, never text glyphs.

**When it shows.** A turn failed part-way: the model made at least one tool call, then a later model call failed with an error a second try could fix (the same codes ↻ Retry is offered for, incl. "ran out of room"). The server kept those calls, and says so (`error` frame `can_continue`; after a reload `MessageOut.retry.can_continue`). The failed turn then shows, under its error line and on the **latest turn only**, two inline actions in a row: **Continue** first, **↻ Retry** second. A turn that made no tool call shows **↻ Retry** alone, as before. No Continue after the employee sent anything else, after the prompt was answered, or while another attempt of it may still be running.

**Continue** (accent text button, 12px, 600, lucide `StepForward` 12px beside the word, `aria-hidden`; the button's name is "Continue"; tooltip "Carry on from the tool calls already made") carries on from where the turn stopped. It does **not** run the earlier tool calls again, so it never asks "This turn already ran ... — retry anyway?". The new attempt appears as a new bubble under the same prompt exactly like a Retry (no second user bubble, the failed turn stays above as the record) and streams as any answer does. **↻ Retry** keeps starting clean, with its write confirm. Both are disabled, not hidden, while any turn is pending ("Wait for the current answer to finish").

**What the model does.** It is given the request, every call the failed attempt made with the result it was sent, and a note that the previous attempt stopped and it should carry on; it may call more tools and then answers. A result that was cut for length is shown cut; the model is told the rest is gone. The persona, skill and model setting are the failed attempt's own; access is checked on every new call as always. The earlier calls count toward the answer's tool-call limits, so repeated Continues do not get around them.

**Failing again.** A Continue that fails shows its own error line and, when it made or kept calls, Continue and Retry again (continuing from the earlier calls plus the new ones). A Continue the server refuses (the prompt changed meanwhile, another tab, nothing kept) shows "That turn can't be continued. Only your latest message, while its failed attempt kept its tool calls, can be — use Retry to start it again." with no actions.

**Reload.** The calls are stored (encrypted) with the failed turn, so a reloaded conversation still offers Continue next to Retry on the latest prompt. Once the prompt is answered the stored calls are dropped and neither is offered.

**Accessibility.** The icon is decoration; the error line stays as before; both actions are buttons in one wrapping row. Mobile: `Pressable`s with `accessibilityRole="button"`, labelled "Continue from the tool calls already made" and "Retry this message", disabled state and hint as for Retry; no icon (mobile draws no lucide glyphs), the word only; same order.

### Chat — Retry or Continue a failed automation run (decisions 2026-10-21)

> Shared components in `@collhive/chat-core` / `@collhive/chat-ui` (web and desktop: `AutomationRunRedoControls`, reusing `ContinueControl` and `RetryControl`) and `apps/mobile`'s own copies. The same two buttons as a failed chat turn, with the same meaning. Tokens only; icons are lucide with `aria-hidden`.

**Where.** Two places, for a run that failed with an error a second try could fix, within the last 7 days (the server decides and says so: `can_retry`, `can_continue`, `wrote`): the failed run's row in the automation's **Recent runs** (a line under the row, indented like its error text), and the failed run's **delivery thread**, under its failure message. Not on the monitoring thread, not on a successful or running run, not on a run the owner does not own. After 7 days (the stored input, outputs and tool calls are purged) neither button shows, and a stale click reads "This run is more than 7 days old, so it can no longer be retried or continued."

**↻ Retry** re-runs the whole run **as the automation is now** with the **original input** (a webhook run's request is replayed from its encrypted copy; a scheduled or manual run needs none), as a new run in the history linked to the failed one. When the failed run already wrote (a delivery went out, or a mutating tool ran) it first asks inline, exactly like chat: "This run already ran `chat delivery`, `create_order (Inventory)` — retry anyway?" (Retry / Cancel; "This run may already have run tools — retry anyway?" when the writes cannot be named).

**Continue** keeps the steps that finished (nothing is run or delivered again), resumes the failed AI step from the tool calls it already made (none dispatched again, as in "Continue a failed turn"), then runs the rest of the graph. It repeats nothing, so it never asks. It shows only when the failed step made at least one tool call **and the automation (or your instance of the blueprint) has not been edited since the failed run**; after an edit only Retry shows, and Continue if pressed anyway reads "The automation was edited since this run, so it can only be retried." Continue sits before ↻ Retry, as in chat.

**While it runs.** Both buttons (on every failed run of that automation) are disabled until the new run settles; the history then refetches and the new run appears, linked. The buttons live on the **latest attempt** only: once a Retry or Continue has started, the failed run it came from shows neither. A run that fails again offers the buttons again (Continue continues from the earlier calls plus the new ones). A refusal (already running, too many runs in progress, edited, expired) reads as one red line under the history, or under the message in the thread. A successful retry or continue clears the automation's *error* state like any successful run.

**Accessibility.** As for chat: the icons are decoration, the buttons are named "Continue" and "Retry", the confirm's question is a polite live region, focus moves into the confirm and back. Mobile (delivery thread only: it has no run history): `Pressable`s labelled "Continue the run from the tool calls already made" and "Retry this run", the word only.

### Chat — Continue past the soft tool-call limit

> Same placement and family as the recovery and regeneration lines above — inline in the assistant's bubble, on web and desktop (`@collhive/chat-ui`'s `ToolLimitPrompt` in `MessageBubble`) and mobile (`apps/mobile`'s RN `ToolLimitPrompt`). One copy of the wording for all three, in `@collhive/chat-core`'s `toolLimit` (`toolLimitPromptText`, `TOOL_LIMIT_CONTINUE_LABEL`, `TOOL_LIMIT_STOP_LABEL`, `describeToolLimitPaused`).

**When.** A persona can set a soft tool-call limit ("Ask to continue after", its Models panel). When the assistant is about to make the tool call beyond it — at most once per answer — the turn pauses (the `tool_limit_prompt` frame) and the bubble asks: **"The assistant has made N tool calls for this answer. Continue?"** with two buttons, **Continue** and **Stop here**. It is never a modal and has no typed input.

**The turn waits for you, with no time limit**. While it asks, the turn is **paused**: the server holds no task for it, and the question is stored with it, so it is still there after a reload, on another device, or after the server restarted. The composer keeps **Send** beside **Stop** (web, desktop and mobile): typing a new message and sending it counts as Stop — the paused turn ends as stopped, then the message runs. Any other running turn still shows Stop alone. **Continue** resumes the turn: it runs on to the hard limit (or with no limit at all when the persona has none) without asking again. **Stop here** resumes it to write the answer from what was gathered, which says it was not finished. The first answer, from any device, wins. The prompt disappears on either answer, and when the turn ends. Automations never ask.

**Detailed view** adds one row for the outcome: **"Paused after N tool calls — you chose to continue"** or **"… — you stopped here"** (older turns may read **"… — no answer, stopped"**); a stop at the hard limit reads **"Stopped after the N-step limit"**, N being the effective limit (the lowest set one across the conversation's personas; with none set there is no such stop).

**Accessibility.** A labelled group ("Continue with more tool calls?"), its question a polite live region (`aria-live="polite"`; `accessibilityLiveRegion="polite"` on Android, announced once on iOS). Focus lands on the group itself, never on **Continue** (decision 2026-12-06: see "Chat — the question cards sit under the answer"), so a keystroke in the composer never answers by surprise; Tab reaches **Continue** and **Stop here**. If the employee is typing, the live region tells them.

-----

### Chat — Files in and out of an environment

> Web and desktop (`@collhive/chat-ui`: `AttachmentThumbnail`, `FileDownloadChip`, `TurnFileList`, `UserAttachmentItem`) and mobile (`apps/mobile`'s RN `AttachmentThumbnail`, `TurnFileChip`, `TurnFileList`). The rules live once in `@collhive/chat-core`'s `attachmentFiles.ts`: the picker policy, the size caps, the upload error copy and the raster allowlist.

**Uploading.** A file uploads as soon as it is attached, not on send: it goes through the HTTP upload route, and the chat frame later carries only its id. While it uploads, its composer chip reads **"Uploading…"**. There is no percentage. Send, and Enter in the composer, wait until every chip is ready. A chip that failed blocks send until it is retried or removed. A failed chip shows one of these lines:
- **"Too large (max 32 MB)"**, with no Retry;
- **"Too many files waiting to be sent; send a message or try again later"** (the per-user cap of 20 unsent uploads, counted across all conversations);
- **"Not accepted without an environment persona; remove it"**, with no Retry: a sandbox-only file left in the composer after the last persona with an environment or a service was deselected on a first turn;
- **"The server is busy; try again"**, shown only after three automatic retries (0.5 s, 1.5 s, 3 s);
- **"Network error"**;
- the server's own sentence for any other refusal, with no Retry.

Each chip has **Retry upload of «name»** (only when a retry can help) and **Remove «name»**. Removing a chip, or a refused send, deletes its upload on the server and cancels one still in flight. Switching to another conversation, or to New chat, drops the composer's chips the same way, because an upload belongs to the conversation it was made in.

**What can be attached.** Without an environment, the picker accepts the model-readable types as before: PNG, JPEG, WebP and GIF images up to 10 MB, and documents up to 25 MB. When a persona in the conversation attaches an execution environment, the picker accepts **any file type** up to the server's `sandbox_file_max_bytes` (32 MiB). Model-readable types keep their own caps. Either way the limit is 5 files per message. The picker reads the server's flags in this order:
1. the conversation's `accepts_sandbox_files`;
2. on a first turn, the selected personas' `attaches_environment`.

A refused file is named above the composer: *"«name» is not a supported file type. Supported: images (PNG, JPEG, WebP, GIF) and documents (PDF, TXT, CSV, DOCX, XLSX, HTML, Markdown, DOC, XLS)."*, *"«name» is too large (max 32 MB)."* or *"You can attach at most 5 files per message."*

On mobile, the attach button reads **"Attach image"** and opens the photo library. When the conversation accepts environment files, it reads **"Attach file"** and asks **Photo library / Files / Cancel**.

**Sandbox-only files.** A file no model reads shows the hint **"for the environment · 12 KB"** on its chip. On web the tooltip reads *"The model does not see this file directly; the environment's tools read it."* After send, these files sit under the employee's own bubble as download chips (the list is labelled "Files you sent for the environment"). Model-readable images and documents show as before.

**Files from the assistant.** Files the environment delivered appear under the answer, live and after a reload, as a row of chips (the list is labelled "Files from the assistant"). Each chip shows:
- a type icon, the name and the size;
- **Download** (**Downloading…** while busy);
- **"Download failed: «name»"** below it on a failure.

The whole chip is one button named **"Download «name», «size»"**.

**A file the model hands over (decision 2026-10-20).** The built-in `download_file` tool puts its file in this same list, so the reply shows it as the same **persistent file card**: type icon, name, size and **Download**, on web, desktop and mobile. Nothing downloads by itself; the file is stored with the reply, so the card is still there after a reload and on another device, and the download goes through the employee's own authenticated route. On web and desktop **Download** saves the file; on mobile a tap opens the platform share/save sheet. Html, svg and other renderable files are never shown inline, only saved. A refused call (a type that is not supported, a file over the admin's size limit) is a tool error the model reads and answers around; no card appears. In an automation the card is on the run's log message and on the chat delivery's message.

**Previews.** Only PNG, JPEG, WebP and GIF of at most 5 MiB (`PREVIEW_MAX_BYTES`) get a thumbnail above the chip, with the file name as alt text; larger ones are a plain chip. The type that counts is the one the **server** sends, and only when the server serves the file inline (its sniffed bytes match); the stored or claimed type never counts. A preview is fetched once per file and kept for the conversation. Everything else is download-only and is never rendered in the app, SVG and HTML included. Thumbnails are object URLs, revoked when the chip unmounts.

**Download per platform.**
- **Web and desktop:** the bytes are saved through an `<a download>` of a blob forced to `application/octet-stream`, so the browser never renders what the sandbox wrote. The name comes from the server's `Content-Disposition`.
- **Mobile:** the file streams straight to the app's cache under a sanitised name that keeps its extension, then the share sheet opens (Save to Files, Open in…). Cached downloads older than an hour are cleared before the next one.

**Accessibility.** A polite live region announces **"Uploading «name»"** and **"Upload failed: «name», «reason»"**. On mobile, `announceForAccessibility` says each once per file per state. Every chip control has an accessible name naming its file.

-----

### Chat — Teach a skill

> Shared components in `@collhive/chat-ui` — Electron and web both render it with zero `apps/` changes (`ChatScreen.tsx` owns the panel switch internally). Builds on the personal-skills backend (personal skills: owner-only reachability on their home persona, per-owner registration, a checklist of the home persona's attached tools — see `ARCHITECTURE.md` §Personal skills).

**Live refresh after the chat skill tools (decision 2026-10-20).** When a persona with the built-in skill tools creates, changes or deletes one of the caller's personal skills in a turn, the Skills list on that persona's Workforce card (and its "{N} skills" count) and the `/` picker update when the turn ends, with no reload and no chip: the model's reply says what it did, nothing else announces it. The turn's closing frame carries `skills_changed` (also on a turn that wrote and then failed); web, desktop and mobile refetch skills and personas quietly (no "Loading…" flash over a list already on screen). The new skill is marked "🔒 only you" like a taught one.

**Entrypoint (`WorkforcePersonaCard.tsx`).** A small **+** ("Teach <persona> a skill") in the header of the Skills section on the EXPANDED persona card only (replaced the "+ Teach a skill" row at the end of the list, which had styled as plain secondary text) — the slot reserved for it in the original design. Not rendered on a collapsed persona row.

**Where the taught skill goes — under the persona it was taught on.** The persona card whose Skills **+** was used becomes the skill's **home persona**. The skill is listed under that card only, and the `/` picker offers it only in a conversation that selects that persona. It is marked **🔒 only you** in both places (see the marker paragraph below). After a save, `ChatScreen` refetches the skill list and the persona list (the card's `skill_count`), so the new skill shows at once, without a reload. The sidebar never leaves while the screen is open, so the card it was opened from simply stays as it was. If the caller loses the persona (disconnected, or the persona disabled), the skill drops out of the card and the picker. It comes back unchanged when they reach the persona again. This replaces the private "My skills" persona, which is retired: no extra card appears any more.

**The screen (`TeachSkillScreen.tsx`).** It opens in the main panel under the chat top bar (the conversation sidebar, with its Workforce card still expanded, stays visible) — the same pattern `AutomationsScreen` uses, not a modal — from `ChatScreen.tsx`'s `panel` state (`{kind: "teach", persona, editingSkill}` — `editingSkill: null` for a fresh skill). Leaving it with a name, text or tool choice that differs from what it opened with asks "Discard changes?". The header reads `Teach <persona> a skill` (`Edit "<name>"` when editing), and a muted line under it says where the skill goes: "A personal skill — only you see it. It will be listed under <persona>; use it in your conversations with <persona> and in your automations." Then the original design's four sections, verbatim: **Name** (`display_name`), **What it should do** (`description`, with the original design's "the model reads this — describe the task, not the endpoints" footnote), **Expects** (optional, the same free-text hint `EmployeeSkill.expects` already surfaces on a sidebar skill row), and **Tools it may use** — the checklist below. `Create skill`/`Save changes` is disabled until a name is entered — **tools are optional**: with none checked, a muted note under the checklist (`data-testid="teach-skill-no-tools"`) reads "No tools checked — this skill will answer from what it should do, without tool calls.", and the saved skill answers from its description alone (sent to the model as the employee's own note in the user turn, never as a system prompt — see ARCHITECTURE.md §Personal skills). When the persona attaches no tool the caller can use, the checklist's empty state reads "<persona> attaches no tools you can use — this skill will answer without tools.", and the "No tools checked" note is not shown as well (one empty-state line, not two). A server with no usable tool is left out of the checklist entirely. The footer text names the persona (`"visible only to you · listed under <persona>"`), matching the original design.

**The checklist (`TeachableToolsChecklist.tsx` + `TeachableToolRow.tsx`), and its deviation from the original design.** Its label line reads **Tools it may use** · "the tools <persona> attaches — this can't add access". It is backed by `GET /api/skills/teachable-tools?persona_id=` (`TeachableServer[]`): the persona's attached tools minus what the caller's security profile denies, grouped by attached MCP server (`"via <server display_name>"`), the original design's shape with a server in place of its granting skill. It used to be grouped by granting skill. Each row is a checkbox + tool name + a resolved `read-only`/`read/write` classification badge (same wording/colors as the admin `ClassificationBadge`). **Deliberately, and documented here as the design (maintainer, 2026-09-04): no dimmed "not granted to you" row is ever rendered** — the original design draws `events.insert` dimmed inside `via Book a meeting` to illustrate the shape, but the endpoint itself never returns an ungranted row to begin with (consistent posture: never enumerate what the caller can't use, not even dimmed). `teachableToolKey(mcp_server_id, mcp_tool)` keys both the checked-`Set` and the submitted-tools dedup, so a pair is submitted once.

**Errors.** A create/update failure renders inline, above the actions row (`role="alert"`) — no client-side interpretation of the message beyond extracting a human-readable string from whatever shape the server actually sent (the `detail` is rendered verbatim only for the first of these two shapes): a service-raised `ValidationError`/`NotFoundError`'s `detail` (a plain string) is rendered as-is; FastAPI's own request-validation 422s carry `detail` as an ARRAY of Pydantic error objects instead (e.g. `PersonalSkillCreate`'s duplicate-pair validator on a tool submitted twice — an empty `tools` array is valid), and every item's `msg` is joined with `"; "` rather than falling through to a generic fallback message. Reachable statuses from the backend: 422 with the workspace chat policy's own refusal message (the name and "What it should do" are screened by the caller's chat policy when saved; the employee rewords and saves again, the form keeping everything typed), 503 "This skill could not be checked against your workspace's chat policy right now, so it was not saved. Please try again." (the screen is fail-closed when its guard cannot run; a distinct message from the policy's refusal), 422 (a checked tool is no longer attached to the persona or the caller's profile now denies it — the create/update-time check; see the stale-tools paragraph below for why an ALL-tools-revoked submission no longer reaches the server at all), 404 "Persona not found" (the caller no longer reaches the persona: disconnected, or the persona disabled; turned the old 403 into this). A genuine name-collision 409 is **not** reachable here: the model-facing slug is always server-derived and owner-prefixed (`p-<owner8>-<slug>`, deduplicated via `unique_slug`) specifically so it can never collide — see `ARCHITECTURE.md` §Personal skills, "Naming." The inline rendering is status-code-agnostic by construction, so it handles a 409 exactly like any other error if one is ever added.

**Stale tools on edit.** Opening `edit` on a personal skill whose checklist has moved on since it was taught — the persona stopped attaching a tool it declares, or the caller's profile now denies one — surfaces a warning line above the checklist (`"N tool(s) this skill used are no longer available to you and will be removed on save: <names>."`) naming exactly which tool(s) will be silently omitted from the PATCH, rather than dropping them with no explanation (the drop itself is the right outcome — resubmitting such a pair would just 422 on the create/update-time check — the bug was the silence). The PATCH sends the ACTUAL tool set that will be submitted, not the raw checked boxes. A skill whose every declared tool has been revoked used to disable the button outright; a skill with no tools is valid, so `Save changes` stays enabled and saving makes it tool-less (`tools: []`) — the warning line already says the tools will be removed on save.

**"🔒 only you" marker + inline edit (`WorkforceSkillRow.tsx`).** A sidebar skill row for the caller's own personal skill (`EmployeeSkill.personal`) renders `PersonalSkillMarker` after the skill's name; in that row it is the lock icon only, labelled and titled *"Only you"*. Everywhere else (the `/` picker, the automation block picker and steps) it is the text **🔒 only you** in muted monospace (`--color-text-muted`), with `role="img"`, accessible name and `title` *"Private skill: only you can see and use it."*, and `data-testid="personal-skill-marker"`. It is shown unconditionally, not hover-gated, since it is identity information rather than an affordance. The same marker follows the name on the `/` picker's row (`SkillPickerRow.tsx`), and mobile's `SkillPickerSheet` shows the same text with that `accessibilityLabel`. It replaces the earlier `"yours"` marker. The row also has an always-visible pencil icon button (`aria-label` and `title` `"Edit skill <name>"`, a sibling of the row button) that opens the same `TeachSkillScreen`, prefilled (`editingSkill` set). A shared-library row never renders either. Edit mode swaps the header to `Edit "<name>"`, the primary action to `"Save changes"` (a `PATCH`), and adds a `"Delete skill"` affordance.

**Delete (`DeleteSkillModal.tsx`).** The one deliberate modal in this composer — deletion is irreversible, mirroring the admin Blocks editor's own `DeleteBlockModal` and structurally identical to the existing `DeleteConversationModal`. Confirms, then calls `DELETE /api/skills/{id}`; a failure renders inline and leaves the modal closed rather than reopening it. When `EmployeeSkill.automation_count > 0` the confirmation opens with "Used by N of your automations." and says those steps stay, marked broken, until replaced or removed.

**e2e coverage.** All on the mock LLM:

- `apps/web/e2e/teach-a-skill.spec.ts` (reworked) teaches a skill from a seeded persona's Workforce card. The persona attaches the mock server, so the checklist offers `mock_tool`. The spec asserts that the screen says "It will be listed under <persona>", that the skill appears under that same card with the `🔒 only you` marker, and that no "My skills" card exists. It then finds the skill in the `/` picker with the persona selected and runs it: one model request with no routing call, `group_routed` reason `skill_invoked`, the skill's text sent and the tool offered. Finally it deletes the skill through the pencil icon button and the confirm modal.
- `apps/web/e2e/personal-skill-home-persona.spec.ts` uses two personas and teaches on one of them through the API. A conversation selecting only the other persona does not offer the skill in `/`; selecting the home persona lists it, marked. A security profile denying its tool marks it `restricted` in `GET /api/skills` and drops the tool.
- `apps/web/e2e/tool-less-skill.spec.ts` teaches on a persona that attaches no tools. The checklist shows "<persona> attaches no tools you can use". The test invokes the skill with that persona selected: no tool is offered, the skill's text arrives as the user-turn note, and the answer is routed as that persona.
- `apps/web/e2e/screen-personal-skill.spec.ts` turns the workspace chat policy on with the mock LLM as the guard. A blacklisted term in "What it should do" is refused inline with the policy's message, and the composer stays open with what was typed. Reworded, the same form saves, and the skill appears under the persona it was taught on with the marker.
- Admin side: `apps/admin/e2e/skills-personas.spec.ts` checks that a skill an employee taught on a shared persona creates no persona and adds no owner field, count or listing anywhere in the admin portal, and that "Show private personas" and the Owner column are gone.


-----

### Chat — conversations by persona

> Decision 2026-10-20 (maintainer). Shared components in `@collhive/chat-ui` — web and Electron inherit; mobile is separate. Backend: `ARCHITECTURE.md` §Conversation groups.

The flat CONVERSATIONS list at the bottom of the sidebar (Automations / Pinned / Conversations) and its "Delete all conversations" footer are removed. Each conversation is listed **once**, in one group, inside the Workforce section:

- **A persona's card** (`WorkforcePersonaCard.tsx` → `WorkforceRecentConversations.tsx` → `ConversationGroupList.tsx`) lists only conversations whose selection is that persona alone, in its **Recent conversations** section (see "The persona card's sections"); the automation result threads among them are listed under their automation instead.
- **A combined group** (`WorkforceConversationGroup.tsx`), e.g. **Analyst & Planner**, appears after the persona cards, ordered by most recent activity, only when conversations with exactly that persona set exist. Named in the persona-picker order joined with ` & ` (three or more: `A, B & C`). Its avatar is the group's personas stacked (two overlapping, then "+N"), named for the group. It is a toggle row like a persona card (sharing the cards' open set; any number open) but has **no Skills, Tools or Automations sub-lists** — only Recent conversations.
- **Other conversations** is the last group, shown only when non-empty: legacy conversations with no persona selection and ones whose personas are all disconnected or disabled. Opening one shows the composer notice with the persona re-pick; after the re-pick the conversation moves to its persona's group.
- An automation's **run log** carries a small clock-in-circle icon before the title (`aria-label` "Automation run log"); same pin/delete rules as any row. On a persona card it is **not** a Recent conversations row: it is the "Run log" row under its automation. It stays a row of "Other conversations" when its automation is not on a card (dormant), and in the combined/Other groups nothing changed.

**Rows** are `ConversationListItem` (title, persona avatars, message count): hover reveals pin (★ stays visible when pinned) and ×; pinned rows come first, then newest first. Deleting a row asks `DeleteConversationModal`.

**Rename (decision 2026-10-21).** Hover (or keyboard focus on the row) reveals a pencil (lucide `Pencil`, `aria-label` "Rename conversation") beside pin and ×. Clicking it turns the title into an inline text field **in place** (no modal, no header edit), autofocused with the text selected; Save (check) and Cancel (x) icon buttons sit beside it, and pin, ×, pencil and select are not shown while editing. **Enter** saves, **Esc** cancels. **Blur** saves when the text changed and cancels when it did not (focus moving to the Save/Cancel buttons is not a blur). Save is disabled while the text is empty or whitespace-only; the text is trimmed and capped at 200 characters (`maxLength`, from the schema). A refused save keeps the field open with a short inline "Couldn't rename. Try again." (`role="alert"`) and the typed text. The new name shows at once and is rolled back on failure. Every conversation the caller owns can be renamed: ordinary, branched, an automation's run log, a delivery thread. **Mobile** (`ConversationRow.tsx`): a ✎ button before the trash opens the same inline field in the row with Save and Cancel buttons; the keyboard's done key saves; there is no blur-save (dismissing the keyboard must not commit).

**Group delete-all.** A small trash icon at the right of the **Recent conversations** label (`aria-label` "Delete all conversations in <group>"; hidden when nothing in the group can be deleted). It deletes every conversation in the group **except pinned ones and automation run logs**. The confirm (`DeleteGroupConfirmModal`, the former delete-all modal adapted) names the group and the number it will delete — *"This permanently deletes 11 conversations in Analyst and their messages. Pinned conversations and automation run logs are kept. Type DELETE to confirm."* — and keeps the type-DELETE gate. The request carries the count the dialog showed; if the group changed meanwhile the server refuses (409), the groups reload and the dialog stays open with the new count and "This group changed. Check the new number and confirm again." Any other failure shows inline in the dialog, which stays open.

**Show all.** Collapsed, a group shows its 10 most recent rows (pinned first); **Show all** (shown when the group has more than are listed) expands in place and loads 50 at a time as the list is scrolled (a sentinel below the rows, `IntersectionObserver`), **Show less** collapses. Loaded rows are kept, only the view shrinks; a refresh (a turn completed, a pin) reloads an expanded group to the depth it had, up to 100 rows.

**Empty states.** A persona with no conversations keeps its per-group line "No conversations with this persona yet."; the sidebar-wide "No conversations yet." is gone. Which card is open follows one rule: the group that holds the open conversation (a persona's card, a combined group or Other; a run log opens its persona's card), else the persona the conversation selected when no loaded group lists it yet, with the persona just taught a skill above both; a click of the user's own wins until the open conversation changes. "Other conversations" renders as the last group of the Workforce section, above Deliveries.

### Chat — usage per answer and per conversation (decisions 2026-10-28)

Shown only to a user whose **Show usage** boxes (Admin → Users → Advanced settings, or a group's settings) allow it, or who has DEBUG. A user with no box on sees nothing new, and their client never receives the numbers. Show usage is three independent checkboxes, **Model**, **Tokens** and **Cost** (any combination), and each field reaches the client only if its own box is on.

- **Per answer:** a small secondary line under the answer, in the order Model · Tokens · Cost, each part there only when its box is on: **"opus 4 + deepseek 4.1 flash · 38k tokens · ≈ $0.002"**; Tokens alone: "38k tokens"; Cost alone: "≈ $0.002"; Model alone: the names. No box on, no line and no placeholder.
  - **Model** lists every distinct model the turn's calls used (routing, the persona's run, a backup, the guard), in call order, joined with " + ". It controls the per-answer line only: it is a display setting, not a secrecy control. The conversation's Usage panel always names its models (its breakdown by model), and model names already show in the trace's model step.
  - **Unknown cost** (an answer from before the cost snapshot): with Cost on the line and the panel read **"≈ ?"** where the amount would be; a known but incomplete cost reads "≈ $0.012 (partial)".
  - **No hover box.** The old per-call popover (heading, model line, repeated cost) is gone. With Tokens on, the line's native `title` tooltip (web and desktop) is the input/output split, **"38k in / 637 out"**; without Tokens there is no tooltip. On mobile the line is plain text (no tap) and its accessibility label carries the same split.
  - **A continued answer** shows the sum of its parts.
- **Formatting** (`formatCostUsd` and `formatTokenCount` in chat-core, shared with the admin):
  - Always `$`, always "≈".
  - Three decimals under $1 ("≈ $0.012"), two from $1 ("≈ $1.24"). A real cost under $0.0005 shows "< $0.001", and zero shows "$0.000".
  - Tokens as "940", "2.4k", "1.0M", rounded before choosing the unit.
  - **"+"** after the tokens when some usage was not reported, e.g. a failed attempt before a backup answered. **"(partial)"** after the cost when a model had no price or some usage is unknown.
- **Per conversation** (shown when Tokens or Cost is on; Model alone does not offer it): each sidebar row gets a **⋯** button ("Conversation options", a menu button: focus moves to the first item on open, arrow keys and Home/End move, and Escape or a choice returns focus to ⋯).
  - Its one entry, **Usage**, opens a dialog with the conversation's total tokens and ≈ cost, broken down by model. Answers from before this feature are one "Earlier answers (model not recorded)" line.
  - **Mobile:** the ⋯ opens a small sheet (a Modal), and Usage opens the same panel as a Modal after closing the history drawer.
  - Nothing goes in the header.
- **Admin Audit Stats Explorer:** an **estimated cost** metric next to the token metrics, plus a partial count, and a **Model** dimension, so cost can be grouped by user, model or persona over any period. An Answer check is not a turn: the turn-shaped metrics (counts, rates, latency) leave it out, while tokens and cost include it (under the persona whose answer it reviewed). The partial count is labelled **"Calls with a partial cost"**. In the audit log's Tool Calls tab a check's row carries an **"Answer check"** pill under its persona name. An "Improve my prompt" call is treated the same way (left out of the turn-shaped metrics, counted in tokens and cost) and its row carries a **"Prompt improvement"** pill.

### Chat — sidebar dots

> Maintainer decisions. Shared in `@collhive/chat-ui` (`ConversationActivityDot`, `.chat-activity-dot` in `chat.css`; web and desktop) and `apps/mobile` (`ConversationActivityDot`); the labels are `ACTIVITY_LABELS` in `@collhive/chat-core`. Tokens only.

Every conversation row carries, **before its title**, one dot for the state of the conversation's latest turn - **per person, not per device**: it is the same on web, desktop and mobile, live while they are open, and right after a reload. A row with nothing to say has no dot.

| State | Dot | Token | Label (screen reader, `title` tooltip) |
| --- | --- | --- | --- |
| Queued or running (the same for both) | solid, **pulsing** | `--color-accent-text` (gold; its readable brown-gold in light) | **Working** |
| Paused: the soft tool-call question, or waiting for the desktop | solid | `--color-attention` (amber-orange) | **Needs your input** |
| Ended with an answer you have not opened | solid | `--color-success` | **Results ready** |
| Ended with an error you have not opened | solid | `--color-error` | **Failed** |
| Stopped, and not opened since | solid | `--color-text-muted` (grey) | **Stopped** |

The dot is 8px round (`border-radius: 50%` is the one place a circle is right: it is a status dot, like the connection dot), `role="img"` with the label as its name - never colour alone. **Both themes (WCAG 1.4.11, >= 3:1 against the sidebar fill `--color-chrome`):** dark 7.5 / 7.3 / 6.1 / 5.0 / 5.5, light 5.4 / 4.4 / 4.5 / 4.4 / 4.8 for working, needs input, ready, failed, stopped (a test computes them from `tokens.css`). Busy uses `--color-accent-text`, not the `--color-warm-authority` fill, which is 1.8:1 in light. Mobile is dark only until its theme switch. **Amber is `--color-attention`**, not `--color-warning`: `--color-warning` is the same gold as busy, so the two could not be told apart. The busy pulse (opacity 1 -> 0.45 and scale 1 -> 0.8, 1.4s) **stops under `prefers-reduced-motion`** (web, desktop) and under the OS "reduce motion" setting (mobile): the dot is then a still gold dot. On mobile the dot sits in the history drawer's row, left of the title, 8px with 8px of space.

**It clears when you see it.** Opening a conversation clears its end dot (green, red, grey) on **every** device. A turn that ends in the conversation you are looking at, with the page in front, never lights a dot at all. A turn that ends while the tab is hidden (or the app is in the background) leaves its dot, and it clears when you come back to that conversation. Busy and "Needs your input" are not cleared by seeing the conversation: they end when the turn does or when you answer it. An automation's delivery into a conversation does not light a dot (it is not a chat turn).

**Other tabs follow.** Creating, renaming (also when it is the generated title) and deleting a conversation updates the sidebars of the other tabs and devices at once, without a reload; if the open conversation is deleted elsewhere the screen goes to a new conversation.

### Chat — persona track record

> Shared components in `@collhive/chat-ui`/`@collhive/chat-core` — Electron inherits automatically, zero `apps/` changes needed. **There was no design for this change.** Decision (maintainer, 2026-09-06): build small, inside the surface that already exists, following the existing card conventions rather than commissioning a new design first.

**What this is not.** The feature originally scoped a second half — per-`(user, persona)` **working memory**, extending the rolling summary. That half was descoped entirely on 2026-09-04 (was 0% built; the two-tier `user_memory`/`persona_memory` schema it would have fed was parked for a future memory epic, not built here). This section covers only the **track record** — conversations and automation runs a persona already has on record — never anything the persona "remembers" about the caller.

**"History" section — superseded.** The persona track record's History section, its Recent runs section and "Automations running" no longer exist: the card's **Recent conversations** and **Automations** sections replace them (see "The persona card's sections"). `GET /api/personas/{id}/history` stays, and now feeds the thread rows under each automation. What follows is the original record; the row styling and the error line still apply to the thread rows, the rest is historical. Rows are built to `WorkforceRunningRow.tsx`'s own always-mounted-`<button>` convention (never `WorkforceSkillRow.tsx`'s mouse-hover-reveal one), so every row is keyboard/screen-reader reachable with no hover gate:

- **Recent conversations** — the persona's conversation group (see "Chat — conversations by persona" above), not a field of the history response.
- **Recent runs** — one row per `runs` entry: a liveness dot (`runStatusColorToken` — the SAME three-way ok/running/error coloring the instance view's `AutomationRunHistoryRow` uses, not the two-state running/paused simplification `WorkforceRunningRow` uses for a currently-scheduled automation, since a past run's status is one of the full closed `AutomationRunStatus` set) + the automation's display name + a right-aligned status word + date (`formatStatusLabel`/`formatRunDateTime`, both shared). Clicking a row opens the run's own delivery thread when it produced one (`run.conversation_id` set); otherwise it opens the instance view (the automation instance view, addressed by `run.automation_id` — the blueprint id, matching every other click-through on this card).

**Empty state — an explicit line, not the Running sub-list's "omit the section entirely" convention.** `WorkforcePersonaCard`'s Running sub-list renders nothing at all (no header, no line) when a persona has zero automations, because that is the overwhelmingly common case and a "nothing running" line would be noise on every card, every time. History takes the OPPOSITE, Skills-style convention instead (`"Loading…"` while the fetch is in flight, else `"No conversations with this persona yet."` / `"No automation runs yet."`) — deliberately, since a persona having no track record yet is also the common case today, but unlike Running (a nag toward an action that doesn't exist yet — there's no "attach an automation to a persona" affordance for an employee), History having nothing is simply informational, and hiding the whole section would make a freshly-expanded card look broken or half-loaded rather than confirming the fetch happened and found nothing.

**Lazy-fetched on expand, no separate wiring.** `WorkforceAutomationsSection` (formerly `WorkforcePersonaHistory`, then `WorkforcePersonaRuns`) is only ever mounted for a persona whose card `WorkforceSection` has open (each open card fetches its own) (it swaps `WorkforcePersonaRow` → `WorkforcePersonaCard` on expand, exactly as Skills/Running already do) — so `usePersonaHistory`'s own mount-time fetch already gives "fetch when the card expands" for free, with no explicit expand-event plumbing anywhere in this component. A `refreshToken` prop (bumped by `ChatScreen.tsx`) forces a refetch on a run settling (reusing the instance view's `pollAutomationRunUntilTerminal` hook-up, in both `AutomationsScreen`'s and `AutomationInstanceScreen`'s `onRunSettled`) or a new conversation being created (`onConversationCreated`) — neither event is otherwise observable from inside the hook itself.

-----

### Electron Chatbox — Main Layout

```
┌─────────────────────────────────────────────────────────┐
│ [Logo 20px] [app_display_name] [Settings ⚙] │ ← Header bar, --color-slate
├─────────────────────────────────────────────────────────┤
│ │
│ [Persona Bar — visible when a persona answers] │
│ │
│ [Chat messages — scrollable] │
│ │
│ [Trace Panel — if Detailed View enabled] │
│ │
├─────────────────────────────────────────────────────────┤
│ [Input area] [Send ▶] │ ← --color-slate
└─────────────────────────────────────────────────────────┘
```

**Header**

- Height: 52px
- Background: `--color-slate`
- Border-bottom: `1px solid --color-border-dark`
- Draggable region for window drag (`-webkit-app-region: drag`)
- Logo mark: 20px — `ux-assets/svg/mark-white.svg`. If `tenant_config.logo_url` is set, the tenant's logo replaces the CollHive mark (white-label deployment).
- App name: `--text-sm`, `--weight-semibold`, white — reads from `tenant_config.app_display_name`

**Chat area**

- Background: `--color-ink`
- Flex column, overflow-y scroll
- Padding: `--space-6`
- Message spacing: `--space-4` between messages
- The assistant's answer fills its bubble as it is written (the client half): the backend streams the answering persona's text and echoes the client's own turn id on every chunk, so the bubble shows the answer arriving in pieces — after a short hold-back of the first 120 characters — and the final `response` replaces it with the whole answer. Applies to web, desktop and mobile alike (all through `@collhive/chat-core`). A tool round's text streams only when it passes the hold-back (a long preamble before a tool call shows briefly, then `response` replaces it); a consulted persona's text never streams. If the model fails after the answer has started streaming, the partial answer stays in the bubble with the error shown beneath it (no retry, no backup model; the stored message is the error, never the partial answer); before that point a failure is retried and may move to the backup model invisibly.

**Input area**

- Background: `--color-slate`
- Border-top: `1px solid --color-border-dark`
- Padding: `--space-4`
- Textarea: auto-grows, max 5 rows
- Send button: icon button, `--color-warm-authority` on hover
- Keyboard: `Enter` sends, `Shift+Enter` newline

-----

### Electron Chatbox — First Launch / Workspace Setup

```
┌─────────────────────────────────────────────────────────┐
│ │
│ [CollHive mark — 64px, centered] │
│ COLLHIVE │
│ ENTERPRISE AI ORCHESTRATION LAYER │
│ │
│ ┌─────────────────────────────────┐ │
│ │ Workspace URL │ │
│ │ ai.yourcompany.com │ │
│ └─────────────────────────────────┘ │
│ │
│ [ Connect to Workspace ] │ ← Primary button
│ │
│ Need help? Contact your IT administrator │
│ │
└─────────────────────────────────────────────────────────┘
```

- Background: `--color-ink` full screen
- Logo centered, large — `ux-assets/svg/logo-primary-dark.svg` (mark + wordmark + tagline locked-up). Used in pre-tenant state when no branding is yet known.
- Input: URL field, placeholder `ai.yourcompany.com`
- On URL submit: client calls `GET /api/tenant/config` (the **only** unauthenticated route — see ARCHITECTURE.md §4). Branding payload (`logo_url`, `primary_color`, `app_display_name`, `welcome_message`, `support_email`) is applied via the runtime CSS-variable override described in "Implementation Notes" below.
- After URL entry: app re-renders with `tenant_config` branding — `tenant_config.logo_url` replaces the default CollHive mark; `primary_color` overrides `--color-warm-authority`.
- Transition: 300ms fade between blank state and branded state

-----

### System Tray / Menu Bar (Electron)

```
┌─────────────────────────────┐
│ [Mark 16px] CollHive │
│ Running securely ← --text-xs --color-success
├─────────────────────────────┤
│ [ Open CollHive ] │ ← Primary button style
│ [ Quit ] │ ← Ghost button style
└─────────────────────────────┘
```

- Tray icon (in OS chrome): `ux-assets/icons/tray-icon-16.svg` on macOS, `ux-assets/icons/tray-icon-32.svg` on Windows / Linux. See `ux-assets/README.md` §Tray Icon for the `nativeImage` wiring and macOS `setTemplateImage(true)` note.
- Tray menu mark (16px in popup): `ux-assets/svg/mark-white.svg`
- Global hotkey toggles tray menu visibility — registered in `apps/desktop/src/main/tray.ts`.
- Background: `--color-slate`
- Border: `1px solid --color-border-dark`
- Radius: `--radius-lg`
- Min-width: 200px
- Shadow: `--shadow-lg`

-----

## Motion & Animation

```
Transition defaults
duration: 150ms (micro), 250ms (standard), 350ms (enter/exit)
easing: cubic-bezier(0.16, 1, 0.3, 1) — fast out, slow settle

Page transitions
enter: opacity 0→1, translateY 8px→0, 250ms
exit: opacity 1→0, 150ms

Card hover
transform: translateY(-1px)
transition: 150ms

Agent Trace events
each event: opacity 0→1, translateX -4px→0, staggered 60ms per event

Persona Bar
appears: opacity 0→1, translateY -4px→0, 200ms
changes: cross-fade 150ms between personas

Sidebar collapse
width transition: 200ms ease
labels fade: 100ms

Panel collapse (Agent Panel)
width transition: 200ms ease
```

-----

## Iconography

Use **Lucide** icons throughout — consistent stroke weight (1.5px), 20px default size.

```
Sidebar nav (in order, grouped — see §Admin Portal — Root Layout for the group
headings; Skills folded into an Automations
tab — see §Admin Portal — Automations section shell — so it no
longer has its own sidebar icon):
Overview: LayoutDashboard                      (ungrouped)
Workforce   Personas · Automations: Timer
Access      Tools: Server · Users: Users · Groups: UsersRound · Security profiles: ShieldHalf
Intelligence  Providers: Cpu · Models: BrainCircuit
Governance  Audit Logs: ScrollText
Settings    Branding: Palette · System: Settings

Actions:
Add / Create: Plus
Edit: Pencil
Delete: Trash2
Save: Check
Cancel: X
Expand: ChevronDown
Collapse: ChevronUp
Copy: Copy
Refresh: RefreshCw
Export: Download
Search: Search
Filter: SlidersHorizontal

Status:
Success: CheckCircle2
Error: XCircle
Warning: AlertTriangle
Info: Info
Loading: Loader2 (spinning)

Agent trace event types:
group_routed: ArrowRightCircle
skill_selected: Sparkles
rbac_check: ShieldCheck
rbac_denied: ShieldX
tool_called: Wrench
tool_result: CheckCircle2
clarification_requested: HelpCircle
error: XCircle

Provider logos:
Use provider SVG logos where available — fall back to Cpu icon
```

-----

## Data Visualization

Used in Provider Detailed View, Overview dashboard.

```
Color palette for charts (in order):
1. --color-warm-authority (#C8AB6B)
2. #5C8FBF
3. #4CAF7D
4. #9B72CF
5. #E05C5C
6. #E8935C

Chart surfaces:
background: transparent
grid lines: rgba(255,255,255,0.06)
axis labels: --color-text-muted, --text-xs, --font-mono
tooltips: background --color-slate, border --color-border-dark, radius --radius-md
```

-----

## Specific Screen Specs

### Login & Setup Screens (local accounts, with a recovery link)

Both login pages (admin portal `/admin/login`, employee web app `/login`) render the same three affordances, each independently gated by a backend flag from `GET /api/tenant/config` (no client env var):

- **Local email/password form** — shown when `auth_sources` is `local` or `both`. Two inputs (`aria-label="Email"`, `aria-label="Password"`), a `Sign in` submit button. On failure, the form shows the server's error message inline (never a toast) — e.g. "Invalid email or password" (deliberately generic; never reveals whether the email exists), "This account is inactive.", or a rate-limit message. On success: the employee web app sets the session cookie and redirects to `/`; the admin portal stores the returned bearer token via the same `setToken` flow the dev-bypass and OIDC paths already use, then routes to `/admin`.
- **SSO button** (`Sign in with SSO`) — shown when `auth_sources` is `oidc` or `both` AND an OIDC issuer/client_id are actually configured. Unchanged from before local accounts.
- **Dev bypass button** (`Sign in as dev admin`) — shown when `dev_auth_enabled` is true, independent of `auth_sources`. Unchanged from before local accounts.

When both the local form and the SSO button are shown, an `or` divider separates them (local form first, SSO below) — the same divider convention the dev-bypass section already used against SSO. When none of the three are available, the page shows "Authentication is not configured for this workspace."

**Local-account recovery link, admin portal ONLY.** Under `auth_sources=oidc` the local form is hidden by the rule above for EVERYONE, including the bootstrap admin — the render decision is tenant-level, made before anyone is authenticated, so it cannot be per-user. The admin login page adds one small secondary disclosure below the SSO button in exactly this state: a plain-text-styled button, "Sign in with a local account" (`data-agent-id="local-login-fallback-link"`), that on click hides itself and reveals the SAME `LocalLoginForm` (with an `or` divider above it, matching the local/SSO divider convention). The server-side restriction is unchanged and does the real gating — `POST /api/auth/local/login` still only lets the bootstrap admin succeed in this state, everyone else getting the identical generic 401. **Web-chat does not get this link** — the epic scoped the recovery UI to the admin portal, where fixing OIDC configuration actually happens.

**Setup page** (`/admin/setup/{token}`, `/setup/{token}`) — the one-time link consumed to set a local account's first password. Reachable with no session (an unauthenticated-safe route, alongside `/login`/`/signed-out`). Two password inputs (`aria-label="New password"`, `aria-label="Confirm password"`) with client-side length (≥12) and match validation before the request is even sent, a `Set password` button, and — on success — a `Go to sign in` link (setup and login are deliberately two separate steps, never an auto-login). An invalid/expired/already-used token shows one generic message ("This setup link is invalid or has expired.") — same anti-enumeration posture as the login form's own generic failure message.

### Admin Users Page (local accounts CRUD)

`/admin/users` — `PageHeader`/`FilterRow`/`DataTable`/`RowMenu`/`Pill`. Nav: the Access group, after Tools — icon `Users` (lucide), `data-agent-id="nav-users"`.

**Dialog → replacement table:**

| Was (dialog) | Now |
|---|---|
| `CreateUserModal` (form dialog) | Route page `/admin/users/new` — `UserNewPageInner.tsx` |
| `ChangeRoleModal` (form dialog) | `InlineEditorBand` under the row, opened from the row's kebab `RowMenu` |
| `SetupLinkModal` (shown once after Create/Reset) | `InlineRevealBand`, **replacing the row in place** until dismissed with Done |
| `ResetCredentialModal` | Kept — carried no form, just a yes/no confirm (unchanged `ConfirmModal`); its `onReset` now feeds the `InlineRevealBand` above instead of a separate dialog |
| `DeactivateUserModal` / `ReactivateUserModal` / `DeleteUserModal` | Kept as-is — plain `ConfirmModal` confirms, nothing typed to lose |

- **Table** (`DataTable`, `aria-label="Users"`) — columns User (display name + email, stacked), Role (*Admin* or *User* — the fixed `users.role`, plus an `accent-outline` "Bootstrap" `Pill` on the bootstrap-admin row, and a `muted` "Debug" `Pill` on every row holding the debug grant, `data-agent-id="user-debug-pill-{id}"`), Source (`muted` `Pill`, `Local`/`SSO`), Status (`success`/`error` `Pill`, `Active`/`Inactive`), Security profile (the profile's name, or a muted "None", plus the warning pill below), Last login (formatted timestamp, or "Never"), and a trailing kebab `RowMenu` (Change role · Reset credential · Personas · Security profile · Advanced settings · Deactivate/Reactivate · — separator — · Delete — the original design's kebab example plus "Personas", "Security profile", and "Advanced settings"). Each row carries a bare `data-agent-id={id}` (unchanged — the Studio Assistant's `focus_element` mechanism resolves `[data-agent-id="<id>"]`); each menu item additionally carries its own prefixed `data-agent-id` (`user-deactivate-{id}`, etc.), now on the `RowMenu` item rather than a standalone text button.
- **This month:** two sortable columns, **"Tokens this month"** and **"Cost this month"**, for the calendar month in UTC. The first click sorts descending and the next flips it, server-side. The cost uses the shared formatter, and a partial month gets "(partial)".
- **Filter bar** (`FilterRow`) — a search box (email or display name, server-side, debounced) plus two `SegmentedControl`s (auth source: All/Local/SSO; status: All/Active/Inactive) and a compact role `<select>` (All roles · User · Admin). All four combine server-side via `GET /api/admin/users`'s query params, as before. Changing any filter resets back to page 1.
- **Pagination** — `DataTable`'s own built-in "`{start}–{end} of {total}`" footer + Prev/Next, unconditional (the "only when `total` exceeds one page" behaviour is `DataTable`'s own — Next/Prev simply disable at the boundaries).
- **Local sign-in disabled notice** — when `tenant_config.auth_sources` is `"oidc"`, an inline notice renders above the filter bar (`data-agent-id="users-local-sign-in-disabled-notice"`), the `New user` button is disabled (with the same-message `title` tooltip), and every row's kebab `Reset credential` item is disabled (`RowMenuItem.disabled`) rather than hidden, so the reason stays discoverable.
- **The seeded dev-bypass admin is never drawn on this page while `DEV_AUTH_BYPASS` is off** — backend-authoritative, no UI-only hiding: `GET /api/admin/users` itself omits the row (`backend.services.admin_users.list_users`), so there is no client-side filter, empty-state special case, or count adjustment for this page to own.
- **Create** (`New user` → `/admin/users/new`): a two-column route page, `PageHeader` + Email/Display name fields and a Role `Select` (*User*, the default, or *Admin*; helper *"Admin opens the admin portal as well as chat. Personas and skills come from the user's persona connections, not the role."*) on the left, a plain "what happens next" `Card` on the right (account created · one-time setup link generated · they set a password — naming the very `InlineRevealBand` this flow lands back on), and a `StickySaveBar` in `mode="create"` as the bottom bar — always submittable, validated on click. Disabled via the same notice above when local sign-in is off. On success, the new user's id and one-time link are handed to `/admin/users` via `sessionStorage` (never the URL — the link is sensitive, and the id travels with it) and read once there; the redirect is a plain `/admin/users`.
- **Change role** (kebab → `InlineEditorBand` under the row) — a two-value `Select` labelled "Change role" (*User* · *Admin*) defaulting to the user's current role; Save is disabled until the other value is picked; Escape/Cancel discards. A refusal (409 — demoting the last admin able to sign in, the bootstrap admin, the dev-bypass admin, or yourself) renders the backend's own message inline under the select (e.g. *"Cannot change this user's role: it would leave no active admin users."*), never a dialog; the band stays open.
- **Personas** (kebab → "Personas", placed after "Reset credential" so the existing keyboard paths Change role → ArrowDown → Reset credential stay one step) — an `InlinePanel` under the row titled "Personas for {display name}" (`UserPersonasPanel.tsx`), never a dialog: a searchable `Combobox` (`allowCustom={false}`) offering only **enabled** personas (`PersonaListItem.enabled`) the user isn't connected to yet, plus a **Connect** button (disabled until one is picked); below it the user's connected personas (`GET /api/admin/users/{id}/personas`), one row each with a **Disconnect** row action (`aria-label="Disconnect {name}"`), and a muted "Disabled" pill on a connection whose persona's group has since been disabled (still listed so it can be disconnected; the employee picker doesn't show it). Empty state: "Not connected to any persona yet." Errors (e.g. the 409 for the hidden dev-bypass seed user) render inline as a `role="alert"` line in the panel. Opening it closes the same row's change-role band and vice versa — one inline surface per row. A connection IS the access: the persona appears in that employee's picker and every enabled skill it offers becomes reachable for them.
- **Tools not asked about** (kebab → "Tools not asked about", after "Personas", `data-agent-id="user-ask-grants-{id}"`) — an `InlinePanel` "Tools {name} isn't asked about" (`UserToolAskGrantsPanel.tsx`), never a dialog, listing the tools the employee chose "Approve and don't ask again" for (`GET /api/admin/users/{id}/tool-ask-grants`): the tool, **"on {server display name}"**, and **Revoke** (`aria-label="Revoke {tool} on {server}"`) opening a yes/no `ConfirmModal` (*"{name} will be asked again before {tool} on {server} runs. This is recorded in the audit log."*, `variant="danger"`); `DELETE .../{grant_id}` is audited in `audit_admin_actions`. A grant that is not in force (`active` false) is muted with a *"Not in force"* pill and why, from `inactive_reason`: *"The user's security profile forbids "don't ask again", so they are asked."* (`profile`) / *"An admin set this tool to Ask, so the user is asked."* (`admin_ask`). Empty: *"{name} has not chosen "Approve and don't ask again" for any tool."* A failed revoke shows its error as a `role="alert"` line and the list is re-read, so it never keeps a stale row. One inline surface per row, like the other panels.
- **Security profile** (kebab → "Security profile", after "Personas") — an `InlineEditorBand` under the row with one `Select` ("Security profile": *No profile (not narrowed)* + every profile by name; helper *"Narrows this user's chat, tool calls and automations — admins included."*). Save is disabled until the choice changes; Save `PUT`s `/api/admin/users/{id}/security-profile` (`null` for no profile) and re-lists (the row's warning count can change too). One inline surface per row — opening it closes the change-role band and the Personas panel, and vice versa.
- **Advanced settings** (kebab → "Advanced settings", after "Security profile", `data-agent-id="user-advanced-settings-{id}"`) — an `InlineEditorBand` under the row, the home for per-user advanced settings. One control for now: a **"Show debug"** checkbox (`data-agent-id="user-show-debug-{id}"`), pre-filled from the row's `debug_enabled`, with the muted line *"Lets this user see the raw model requests and responses for their own turns, including persona and skill instructions and tool definitions, and the trace even when Detailed View is locked off."* Save `PATCH`es `/api/admin/users/{id}/debug` (`setUserDebug`), re-lists and closes, returning focus to the row's kebab; Save with the value unchanged just closes, sending nothing; Cancel/Escape discards. A refusal (e.g. the 409 for the hidden dev-bypass seed) renders inline as a `role="alert"` line in the band, which stays open. Offered on every row, the signed-in admin's own included — it is not protected like Change role. One inline surface per row: opening it closes the change-role band, the Personas panel and the Security profile band, and vice versa.
  - **Show usage:** a group labelled "Show usage" in the same band with three independent checkboxes, **Model**, **Tokens** and **Cost** (`data-agent-id="user-show-usage-{box}-{id}"`), all off by default, any combination valid. It sets what this user sees of their own answers' usage in chat: the models used, the token count and the estimated cost. A user with the debug grant always sees all three, whatever this says.
  - **Answer detail level:** a select labelled "Answer detail level" under Show usage in the same band (`data-agent-id="user-detail-level-{id}"`): *Not set* (default), *Plain*, *Balanced*, *Technical*; helper: how technical this user's answers read, failed tool calls are always reported, and the user's own level wins over their groups'. Saved with the band's Save, by its own endpoint, and only when changed; *Not set* clears it. Under it, a line always shows the level in force and where it comes from (`data-agent-id="user-detail-level-effective-{id}"`): *In force: Technical — direct*, *In force: Plain — via the Finance group*, or *In force: Not set* (unlike the other lines, it is shown for a purely direct value too).
- **Effective access and its sources (groups)** — the direct controls above still edit only the user's direct settings. Where a group also grants a part, the page shows the effective result and where it comes from, as a phrase: *direct*, *via the Finance group*, *via the Finance group and the Support group*, *direct, via the Finance group*. Group names are links to the Groups page (`/admin/groups`; the link lands on the list). The sources only appear when a group is among them: a user in no group looks exactly as before.
  - **List:** a muted `Pill` "Admin via group" (role column, when a group makes a *User* an admin) and "Debug via group" (when only a group grants DEBUG; the direct "Debug" pill is unchanged); the Security profile column shows the profile a group gives, with a muted "via group" pill, in place of "None". The pill's `title` and a visually hidden *(IT admins)* name the groups. No personas column.
  - **Personas panel:** under the connected list, "All personas {name} reaches" lists every persona the user reaches, each with its sources (*Finance — via the Finance group*); drawn only when a group grants one. Connect and Disconnect refresh it.
  - **Security profile band:** *In force: Contractors — via the Contractors group* under the select when the profile comes from a group. When a group has a profile, the clear choice reads *Clear — the Contractors profile from the Contractors group will apply* instead of *No profile (not narrowed)*. The list's warning pill follows the profile in force, so a profile a group gives warns too.
  - **Advanced settings band:** *DEBUG is on — direct, via the Finance group* and *Show usage: Tokens is on — via the Finance group* under the box a group turns on (one line per box). When a direct change cannot take the effect away, a short note says so: unchecking Show debug while a group grants it reads *Still on through the Finance group*; unchecking a Show usage box that a group also has on reads *Still on through the Finance group* under that box; clearing an own detail level while a group gives one reads *Plain would apply through the Finance group*.
  - **Change role band:** *Admin — direct, via the IT admins group*; picking *User* for an admin whom a group also makes admin reads *Still an admin through the IT admins group*.
- **Profile warning pill** — when `UserListItem.profile_warnings > 0`, a `warn` `Pill` with an alert icon and the count, rendered as a button (`aria-label="{N} security profile warning(s)"`, `data-agent-id="user-profile-warnings-{id}"`). Hover or focus loads `GET /api/admin/users/{id}/profile-warnings` once and shows a `role="tooltip"` (wired by `aria-describedby`) listing each warning's one-line message — *"The security profile 'Contractors' allows only listed servers, and its list is empty — no MCP server is reachable."* or *"The security profile 'Contractors' denies tool 'wipe' on 'Ledger', which that server no longer offers — the entry has no effect."* (A profile names servers and tools only, so no warning names a persona or a skill.)
- **Reset credential** (kebab → `ConfirmModal` yes/no confirm) → on confirm, the row is replaced in place by an `InlineRevealBand` — a read-only link (truncated, `title` holds the full value), a `Copy` button (clipboard write, flips to "Copied" for 2s), a "Shown once" note, and a `Done` button that restores the normal row. Losing the link before copying means running Reset credential again for a fresh one.
- **Deactivate / Reactivate / Delete** — plain `ConfirmModal` confirms (kebab-triggered). Deactivate and Delete use `variant="danger"`; Reactivate uses `variant="primary"`. Errors render in `ConfirmModal`'s `error` slot.
- **The only admin able to sign in** — that row's kebab shows Delete, Deactivate, and Change role disabled (`RowMenuItem.disabled`, the same pattern as the SSO-row "Reset credential" above) with the reason "The only admin able to sign in cannot be removed — add another admin first" as each item's `title` tooltip, driven by `UserListItem.is_last_admin` (computed server-side, once per `list_users` call, by the identical predicate the mutation-time guard uses); Reset credential is unaffected — it is this account's own recovery path, not a way to remove it.

**DEBUG switch visibility.** The employee chat header's DEBUG switch (`ChatScreen`, web and desktop) and the Studio Assistant panel's Debug toggle (`AgentPanel`) render iff `/api/me`'s `can_debug` is true — the caller's per-user debug grant, set from Advanced settings above (the dev-bypass admin is seeded with it). Neither client re-derives the rule, and neither asks the socket for debug without it (each chat frame carries `debug: true` only when `can_debug` and the switch are both on; the panel sends `debug: canDebug && debug`). Both send it per message, so flipping the switch takes effect on the next message, with no reload or reconnect; the debug payload blocks render in a reply only for a caller holding the grant. The server enforces the same flag, per turn, on both sockets.

**Deviation from the original design:** the original design's richer breadcrumb ("Users / New user" on the create page) isn't drawn — `AdminShell.tsx`'s breadcrumb is computed generically from the active top-level nav item; both `/admin/users` and `/admin/users/new` read "Users". The kebab shows a disabled "Reset credential" (with its own `disabledReason` tooltip) for an SSO user rather than omitting it as the original design draws.

**The one-time link survives pagination.** `list_users` sorts by
`display_name, email`, never creation order, so a freshly created user
can land anywhere in a paginated result. `/admin/users/new` writes the
new user's id, link and email to a `sessionStorage` handoff and
redirects to a plain `/admin/users` — the handoff is the only carrier
(the id no longer rides in the URL; an old-style
`?created=<id>` is ignored). On mount `/admin/users` reads the handoff,
fetches that exact user via
`GET /api/admin/users/{id}` (`backend/services/admin_users.py::get_user`)
and renders their row pinned above the filter bar in its own
single-row, headerless (`hideHeader`), footerless (`hideFooter`)
`DataTable`, with the setup link's `InlineRevealBand` in place of the
row, regardless of the main table's own filters/page, and clears the
handoff only once that fetch succeeds. If the fetch fails, a
dismissible "This user could not be loaded." takes the pin's place and
the handoff stays, so a reload retries with the one-time link intact;
dismissing the error clears it. **A pin always has its band:** Done
dismisses both the band and the pin — the pin exists to carry the link,
not as a bookmark — so the user is then an ordinary row wherever the
sort puts it, and focus returns to the "New user" button (the row's own
kebab left with the pin) — or, when "New user" is disabled (local
sign-in off), to that user's kebab in the main table if they are on the
page shown, else to the "Search users" box; and a Reset credential on another row, whose
band takes the one reveal slot, drops the pin the same way — and a pin
fetch that lands after such a band is already showing is dropped, never
replacing that band's one-time link (the handoff is kept for the next
visit, as for a failed fetch). Once the
handoff is cleared, a reload, leaving and coming back, or the next
create never re-pins a user from before. The
main table's own "{start}–{end} of {total}" footer drops by exactly one
when the pinned user is also one of its own rows, so the count stays
honest. The reveal band's value input never collapses below 240px; a
long `meta` truncates with its own `title` instead of wrapping.

**The three inline surfaces (change-role band, reveal band, and every
`InlineEditorBand`/`InlinePanel` elsewhere) manage focus via the shared
`useInlineFocusTrap` hook** (`apps/admin/app/admin/_components/
useInlineFocusTrap.ts`): focuses the surface's first control on mount,
traps Tab/Shift+Tab while open. `InlineRevealBand` is the deliberate
exception — Escape must not dismiss it, since it carries a one-time,
non-regenerable secret — so it calls the hook with no `onEscape` at
all; only the explicit `Done` button closes it. Closing (Cancel/Save/
Done) restores focus to the row's own kebab trigger via
`rowMenuTriggerId` — except Done on the pinned just-created row, which
goes to "New user" (above).

`DataTable`'s pagination footer always renders, regardless of row
count — the one pagination footer every admin list shares, so no page
special-cases it away for a list that happens to be short.

### Admin Portal — Security profiles

`/admin/security-profiles` (`SecurityProfilesPageInner.tsx`) — nav: the Access group's last item, after Users, icon `ShieldHalf`, `data-agent-id="nav-security-profiles"`. `PageHeader` title "Security profiles", description *"Narrow what users reach: allow and deny MCP servers and tools, and set a chat policy per profile. A user with no profile is not narrowed."*, action **New profile**.

- **Workspace default** (top, decided 2026-09-23) — the workspace chat policy (`system_config`) in `GlobalChatPolicyCard` (moved here from the removed Access page, whose Global Chat Policy tab was the duplicate), headed "Workspace default", its note *"Applies to everyone whose security profile does not override it"* and its resolution rules naming the profile > default order. The "Resolution rules" heading is primary text on the info wash (the info hue measured 4.35:1 there in light theme).
- **List** — `FilterRow` (search by name/description, count) + `DataTable` (`aria-label="Security profiles"`): Profile (name + muted description), Entries (*"1 server · 2 tools"*, or *"no entries"*), Chat policy (`accent-outline` *"Own policy"* or `muted` *"Workspace default"*), Users (*"N users"*), Warnings (a `warn` *"N warnings"* pill, or nothing), and a kebab (Edit · — separator — · Delete). Empty state: *"No security profiles yet — every user reaches everything their personas offer."*
- **New profile** — an `InlinePanel` "New security profile" above the list (never a dialog); **Edit** — an `InlinePanel` "Edit {name}" under the row, which loads the profile first (`contentReady` until it has). Both render `SecurityProfileEditor`: Name + Description; **Chat policy** — a checkbox *"Override the workspace chat policy for this profile"* revealing *"Chat policy active"* (unchecked exempts the profile's users), Whitelist, Blacklist and Refusal message (blank = the workspace one); then two list editors (servers and tools — a profile has no skill list, decision 2026-09-24), each an add row plus the current entries, every entry with an Allow/Deny `SegmentedControl` (new entries start as Deny) and a Remove (×) button:
  - **Allow only listed** — above the servers list, a checkbox *"Allow only listed servers"* with a one-line hint (*"Only the servers marked Allow pass — an empty list allows none."* / *"Every server not denied passes."*). Switching an entry to Allow turns it on; while it is on, new entries start as Allow. Turning it off while Allow entries remain opens a yes/no `ConfirmModal` (*"Stop allowing only listed servers?"* — *"The N Allow entries in this list will be removed…"*, confirm *Turn off*); Cancel changes nothing.
  - **MCP servers** — a `Select` of the *enabled* servers not listed yet + *Add server*;
  - **MCP tools** — a server `Select`, then a `Combobox` of the tools in that server's **current manifest** (`GET /api/admin/tools/mcp-servers/{id}/tools`) with a free-text escape (`allowCustom`) for a tool not listed yet + *Add tool*; an entry whose tool is not in the manifest shows a `warn` *"Not in manifest"* pill;
  - **Tool approvals** — a checkbox *"Allow "don't ask again""* (`data-agent-id="profile-allow-dont-ask"`, default on) between Chat policy and MCP servers, with the line *"Employees can stop being asked for a tool from its approval card. Off: their "don't ask again" choices are ignored (kept, not deleted) and the card comes back for those tools."* Saved with the profile (`allow_dont_ask_again`); the Users page's "Tools not asked about" panel marks the grants it silences.
  Helper copy states the rules (deny a server to block every tool on it; allow entries make a list a whitelist). The edit panel opens with the profile's **warnings** block (`role="status"`, attention colours): each unresolvable deny (*"Deny gone on GitHub: the server no longer offers this tool, so the entry has no effect — the profile may be weaker than intended."*), each allow not in the manifest (*"…stays denied until it appears."*), and an empty "Allow only listed" list (*"…the list is empty: no MCP server is reachable (its last allowed server may have been deleted)."*). Save (*Create profile* / *Save profile*, the latter disabled until something changed) sends the whole draft — lists are written whole; errors render inline (`role="alert"`). While the form is dirty, Escape does not close the panel.
- **Delete** — a yes/no `ConfirmModal` (`variant="danger"`): *"Delete {name}? Its N users are left with no profile — nothing narrowed."*

Profiles are assigned per user from the Users page ("Security profile" band, above).

### Admin Portal — Groups (decisions: no design pages, delete allowed with a confirm, deactivated users keep their memberships)

`/admin/groups` (`GroupsPageInner.tsx`) — nav: the Access group, between Users and Security profiles, icon `UsersRound`, `data-agent-id="nav-groups"`. `PageHeader` title "Groups", description *"Give a set of users the same access: personas, a security profile, DEBUG, Show usage and, if you choose, admin. Members are added here; a user's own settings always count too."*, action **New group**. Built from the same pieces as Users and Security profiles: `DataTable` + `FilterRow`, inline panels, `ConfirmModal`.

- **List** — `FilterRow` (search by name, count) + `DataTable` (`aria-label="Groups"`) in **precedence order**: Order (position number, **Move up** and **Move down** icon buttons labelled with the group's name, *"Move Finance up"*; Up is disabled on the first row, Down on the last), Group, Members (*"12 members"*), Personas (*"2 personas"*), Settings (pills: *"Profile: {name}"* `accent-outline`, *"DEBUG"*, *"Show usage: tokens"* / *"…model and cost"* / *"…model, tokens and cost"* (the boxes that are on) `muted`, *"Detail: Plain"* / *"Detail: Balanced"* / *"Detail: Technical"* `muted` (only when a level is set), *"Members are admins"* `warn`; *"No settings"* when none), and a kebab (Edit · — separator — · Delete). Empty state: *"No groups yet. Create one to give several users the same access."* A list that fails to load is not an empty list: an inline error with Retry shows instead. The same holds for the member candidates (*"Couldn't load the users who can be added."* with Retry, never *"Everyone is already a member."*) and the security profiles (the select is disabled with *"Couldn't load the security profiles."* and still shows the group's own profile).
- **Deep link** — `/admin/groups?group=<id>` opens that group's editor once the list has loaded (nothing opens for an id that is not a group). The Studio Assistant uses it: its `navigate` tool with `page: groups` and a `group_id`, and after it changes a group. Closing the editor is not undone by a later data reload (a browser refresh with `?group=` still in the URL reopens it, as on the sibling pages); a new navigation by the assistant opens it again.
- **Reorder** — the same Move up / Move down buttons the model lists use (`OrderedListEditor`), no drag, so it works by keyboard. A move saves at once: the whole id list goes to `PUT /api/admin/groups/precedence` (highest first), the buttons stay enabled while it saves, but requests go out one at a time (a move made while one is in flight waits and the latest order is sent next, so the server applies them in order and a stale answer never replaces what is shown), focus stays on the button that was used (its other button when the row reached an edge), and a polite live region says *"{name} moved to position 2 of 3"*. A refused save shows its message (`role="alert"`) and reloads the order. While the search box has text the Order column is hidden, since a move would be among rows that are not shown. One line under the filter explains it: *"The order is the precedence. When a user is in several groups with a security profile, the topmost group's profile applies. A profile set on the user always wins over any group's."*
- **New group** — an `InlinePanel` "New group" above the list (never a dialog): Name only, *Create group*. A name already taken, compared without regard to case (409), shows under the field with the server's message and the panel stays open. On success the new group's editor opens under its row.
- **Edit** — an `InlinePanel` "Edit {name}" under the row; it loads the whole group first (`contentReady` until it has). Every change saves at once and the list's counts and pills refresh. While the name field has an unsaved change, Escape does not close the panel. Sections, top to bottom:
  - **Name** — a field and *Rename* (disabled until changed); a clash shows under the field.
  - **Settings** — *Security profile* (a select: *No profile* or a profile; helper: *"Narrows what the members reach. A user's own profile always wins; with several groups, the topmost group's profile applies (set the order on the list)."*), *Show debug* (a checkbox; helper: members get DEBUG on top of any granted directly, and turning it off here never removes a direct grant), *Show usage* (three checkboxes, Model, Tokens and Cost, saved at once; helper: a user gets each box that is on in their own setting or in any of their groups), *Answer detail level* (a select: *Not set*, *Plain*, *Balanced*, *Technical*, saved at once, `data-agent-id="group-detail-level-{id}"`; helper: how technical members' answers read, a user's own level always wins, and with several groups the topmost group that sets one applies), *Members are admins* (a checkbox; helper: active members can use the admin portal through this group, their own role is unchanged, the bootstrap admin is never demoted, and unmarking is refused if it would leave no admin able to sign in). A refused change (409) shows the server's message under the settings and changes nothing.
  - **Personas** — a searchable picker of the enabled personas not attached yet and *Attach* (the picker the Users page uses); the attached personas below, each with *Detach* (a disabled persona is marked *Disabled*). Empty: *"No personas attached."*
  - **Members** — *Add members*: a search over `member-candidates` (name or email, up to 8 shown), each result with *Add*; an inactive user is flagged *Inactive* and may be added (a deactivated user keeps their memberships). Below, the member count and *Remove selected (N)*, then the members, each with a checkbox, name, email and an *Inactive* flag. Removing several is one call. The last-admin guard's 409 (removing the members would leave no admin able to sign in) shows its message under the section and removes nobody; the ticks stay. Empty: *"No members yet."*
- **Your own admin rights:** removing yourself from an admin group, unmarking one you are in, or deleting it is refused (409, *"Cannot …: it would remove your own admin rights. Another admin has to do it."*) when it would leave you not an admin, like the Users page's refusal to change your own role; it is shown inline under the setting or members list, or in the delete confirm's error line. You keep it, and the change is allowed, when your own role or another admin group still makes you an admin. The delete confirm anticipates it (`would_remove_own_admin` on the preview): it says *"You can't delete {name}: it is what makes you an admin … Another admin has to delete it."* and offers only *Close*.
- **Delete** — the kebab's Delete opens a `ConfirmModal` (`variant="danger"`) that first loads `GET …/delete-preview` and lists, in plain sentences, only what would change: *"12 members, 3 inactive."*, *"4 lose the Finance persona."*, *"2 are left with no security profile (not narrowed)."* / *"N get a different security profile."* (the API's changed count includes the ones left with none, so the second line counts only the rest and is left out at 0), *"N lose DEBUG."*, *"N see less usage."*, *"N get a different answer detail level."* (members whose level in force would change, including losing it), *"2 lose admin."* (a group with no members: *"It has no members."*). Delete stays disabled until the numbers are in. If deleting would leave no admin able to sign in (`would_leave_no_admin`), the dialog says so (*"…its members are the only admins who can sign in, and deleting it would leave none. Make another user an admin first."*) and offers only *Close*; there is no Delete button.

### Chat — a profile-limited skill

The Workforce sidebar marks a skill with a tool the caller cannot use (`EmployeeSkill.restricted` — some of its tools denied by their security profile, or outside their own tool view of a per-user MCP server) with a muted monospace *"limited"* marker next to its name (`title`: *"Some of this skill's tools are not available to you."* — cause-neutral, since the employee may have no profile at all); its tool checklist lists only the tools a profile lets the caller reach, while a tool outside their own view stays listed (the view is what the upstream shows this credential today, not a rule). A profile never hides a skill: one whose every tool is denied is still listed, *"limited"*, with an empty checklist — and still answers when routed to, from its instructions, with no tools (the old *"no skills available right now"* error for it is gone). A turn refused by the profile shows the `profile_denied` error (*"Your security profile does not allow this action. Ask your administrator if you need it."*), and the detailed-view trace line reads *"Blocked by your security profile"* — neither names the skill or the tool.

### System Page — Authentication section

`/admin/system` → **Chat & Data** tab, a **Concurrent Turns** block: a number field **"Running turns per user"** (default 5, 1 to 100) with helper text: how many chat turns one person may have running at once across their conversations; a turn over the limit waits, shown as "Waiting for your other conversations to finish", and starts when one of theirs ends; a paused turn does not count. An out-of-range value blocks the save with the inline error "Enter a whole number from 1 to 100.". It saves with the tab's other fields (`PATCH /api/admin/system/config`).

`/admin/system` → **Chat & Data** tab, a **Personas per Turn** block: a number field **"Personas per turn"** (default 3, 1 to 10) with helper text: the most personas that may answer one message, each in its own bubble; after a persona answers, the router decides whether another of the conversation's personas is needed; 1 turns it off (one persona answers each message); it applies only to conversations with more than one persona. An out-of-range value blocks the save with the inline error "Enter a whole number from 1 to 10.". It saves with the tab's other fields (`PATCH /api/admin/system/config`; the Studio Assistant's `update_system_config` sets it too).

The same tab has a **Conversation History** block: a number field **"Conversation history limit"** (default 16,000 tokens). One line explains it: the most conversation history, in tokens, sent with each model call; a call whose model has a smaller window gets less. A value below 1, or above 2,147,483,647 ("Enter a number no larger than 2,147,483,647."), blocks the save inline. It is `system_config.history_max_tokens`, also settable by the Studio Assistant through the confirm gate.

Below it, a **Conversation Summary** block: a **"Summarise older messages"** switch (on by default), a line explaining that older messages a call cannot carry are summarised and sent in their place, costing nothing until messages would otherwise be dropped, and a number field **"Summary size"** (default 2000 tokens; helper: it counts as conversation history, so a longer summary leaves room for fewer recent messages). The field is disabled while the switch is off. A value below 1 ("Enter a whole number greater than 0.") or above 2,147,483,647 blocks the save inline. They are `system_config.summarise_older_messages` and `summary_max_tokens`, also settable by the Studio Assistant through the confirm gate.

`/admin/system` → **Platform** tab: a number field **"Maximum running sandboxes (all environments)"** (default 20), with helper text explaining that it caps execution-environment sandboxes across every environment, each environment's own limit still applying. An out-of-range value blocks the save with the inline error "Enter a whole number from 1 to 1000.". A refused save on the Platform tab now shows its error instead of failing silently.

`/admin/system` → **Identity & SSO** tab, an "Authentication" block above the pre-existing "Deployment" block — built to the existing admin conventions (matching the tab's "Identity Provider (SSO)" block's header style: a small icon + uppercase label + one-line description).

**Dialog → replacement table:**

| Was (dialog) | Now |
|---|---|
| `AuthSourcesModal` (form dialog — a guarded setting: a server guard rail AND a session-ending consequence) | `AuthSourcesChange` — an inline editor behind a "Change" control (`apps/admin/app/admin/system/_components/AuthSourcesChange.tsx`) |
| Each tab's own hand-rolled "Save Changes" header button | ONE shared `StickySaveBar` at the page's bottom, following whichever tab is active |

- **Current value row** — a read-only bar showing the current `auth_sources` value in plain language ("Local only — email + password", "SSO only", "Both — local and SSO") and a `Change` button (`data-agent-id="set-auth-sources-open"`). This row is independent of the page's own shared save bar — `auth_sources` always changes through its own dedicated flow, never batched into an ordinary-fields save.
- **Change → inline editor** (`AuthSourcesChange`) — the "Change" button expands a real `InlineEditorBand` in place: the shared `SegmentedControl` (arrow keys, roving tabindex, `role="radiogroup"`) with the same three options (`Local only`, `SSO only`, `Both`), a single one-line description for whichever option is currently selected, and the band's own Cancel/Save (Save disabled until a different option is picked, via `saveDisabled`). Deliberately no `dirty` prop — the default `false` is correct for a 3-way pick with nothing typed to lose, matching the Users page's own "Change role" precedent. e2e/unit callers use role+label queries (`getByRole("radiogroup", { name: "Authentication method" })`, `getByRole("radio", { name })`, `getByRole("button", { name: "Save" })` scoped to the band's own region) — `SegmentedControl` has no way to attach a per-option `data-agent-id`. A 409 from the guard rails — `SSO only` with no OIDC issuer+client_id configured OR no active bootstrap admin with a password set; `Local only` with no active local admin who has actually set a password — renders inline in the card's own error text (`data-agent-id="set-auth-sources-error"`); nothing closes or navigates on a rejected change. Cancel/a successful Save return focus to the "Change" button.
- **Shared save bar** — each of the three tabs' own former header "Save Changes" button is gone; ONE `StickySaveBar` at the page's bottom follows whichever tab is currently active, its `dirty` computed from only the slice of the shared `systemDraft`/`tenantDraft` that tab owns — an edit on one tab never shows as "unsaved" while looking at a different, untouched tab.
- **Read side:** the current value is also visible read-only wherever the tenant config is otherwise surfaced (e.g. the Studio Assistant's `get_tenant_config` reply) — this section is the only place it's *changed* from the admin portal.

### Admin Portal — Automations: Blocks

`/admin/automations/blocks` — the block library. Replaces the earlier master-detail rail (a kind-grouped left rail + an always-editable `BlockForm` panel wedged into it) with a `DataTable`; create/edit graduate from that inline panel to their own routes.

**Dialog/panel → replacement table:**

| Was | Now |
|---|---|
| The kind-grouped `HideableListPanel` rail + inline `BlockForm` detail pane | `DataTable` — columns Block (name + description + a `read-only` chip for `action`/`ai_step` blocks)/Kind/Status/Used in, a kebab `RowMenu` for Delete |
| `BlockForm` rendered inline in the rail's detail pane | The SAME `BlockForm` component, now the body of two route pages: `/admin/automations/blocks/new` and `/admin/automations/blocks/{id}/edit` (`BlockNewPageInner`/`BlockEditPage` supply only the page chrome — breadcrumb, title, the Delete button — `BlockForm` never owned that). `StickySaveBar` with derived `dirty` replaced its hand-rolled Cancel/Save footer — see below. |
| `DeleteBlockModal` | Unchanged — a plain `ConfirmModal` yes/no confirm, "confirmations stay modal" |

- **List** — a `DataTable` row's "Block" column carries the block's `data-agent-id` (the admin-assistant focus target for `create_automation_block`) on an inner focusable button, NOT on `DataTable`'s own `<tr>` — that row carries no `tabIndex` and so is not a valid `.focus()` target; `getRowId` returns a prefixed key (`block-{id}`) so the bare-id selector matches only that inner button. Same pattern reused on Providers' Models table and the Workflows list below — a `DataTable` primitive gap noted for a future fix, not made in this change.
- **Create** (`New block` → `/admin/automations/blocks/new`) — on save, navigates to the new block's own `/edit` route (continuing to edit the block just created), mirroring the deleted rail's own "stay in place, now showing the saved block" behaviour.
- **Edit** (a row → `/admin/automations/blocks/{id}/edit`) — Cancel returns to the list; Delete (the page's own header button, unchanged position) opens `DeleteBlockModal`.
- **Deviation from the original design:** the original design's block-edit page draws a two-column layout (fields left, "Used in"/Enabled cards right) with a sticky save bar at the bottom. `BlockForm` renders everything (fields, Used-in, Enabled, `StickySaveBar`) as one scrolling column, not separate field/sidebar/footer regions — the fields/functionality are complete, only the layout differs.
- **`StickySaveBar` with derived `dirty`** — `dirty` compares every field's live state against a `deriveConfigSnapshot(block)` helper, the same function that seeds each config-side field's lazy `useState` initial value (so a field shows its real value on the first paint, never blank-then-repopulated); `paramRows` compares with its volatile per-row `_id` (`ParameterSchemaBuilder.tsx`'s `newId()`, freshly re-minted on every `deriveConfigSnapshot` call) stripped first — otherwise `dirty` reads permanently true, and Escape a permanent no-op, on any block with a populated `parameter_schema` (every seeded block ships one). Escape mirrors the sitewide `InlinePanel`/`InlineEditorBand` rule: Escape cancels a clean form, is a no-op once dirty. Cancel here navigates away (`goToList()`), not a draft-revert, so it passes `cancelAlwaysEnabled` and stays enabled on a completely untouched page — only Save requires an actual edit.

### Admin Portal — Automations: Skills (no skill groups)

`/admin/automations/skills` — one flat skill library minus its group sections: skill groups were removed, so there is no group band, group section, group editor or group delete any more.

- **List (`SkillsPageInner.tsx` → `SkillListRow.tsx`, inside `HideableListPanel`).** Every library skill, by display name, filterable by skill name or declared tool name ("Filter by skill or tool…"). Each row: the skill's display name, its effective read-only/writes badge (`SkillMutatingBadge`) — or, for a skill that declares no tools, a muted **"no tools"** pill in its place (`data-testid="skill-no-tools-<id>"`, titled "This skill uses no tools — it answers from its instructions.") — and a second line naming the **personas that offer it** (`SkillResponse.personas`). A skill no persona offers reads **"No persona"** (muted), titled "No persona offers this skill — nobody can use it until a persona attaches it." Personal skills (an employee's own, taught on a persona) never appear. Row `data-agent-id={skill.id}` is the Studio Assistant's focus target.
- **Header actions** — "New skill" (`data-agent-id="btn-create-skill"`) opens the editor in the right panel; "Bulk add" (`data-agent-id="btn-bulk-add-skills"`) opens `BulkAddTools`, which creates one library skill per chosen tool of one server (a tool already covered by a single-tool library skill is skipped). Neither attaches the new skill to a persona — that is done from the Personas page's "Attach skills" panel (the API's optional `persona_id` is not exposed here).
- **Editor (`SkillForm.tsx`)** — display name, description, `expects`, instructions, the declared tool set and the per-skill model override. **The tool set may be empty**: saving with no tool checked is allowed (the old "Declare at least one tool." refusal is gone), and the "Effective classification" line then reads **"no tools"** (muted) with the caption "answers from its instructions, without tool calls" instead of a read-only/mutating classification. Elsewhere a tool-less skill reads "no tools" too: the `ai_step` skill picker's tool line (`AiStepSourceFields`) and the persona "Attach skills" panel's status line (`AttachableRowBody` — "no tools", never "0 tools"). No group field and no role-grant opt-in toggle (both removed).
- **Delete** — the edit panel's Delete button goes through `DeleteSkillModal`, a yes/no `ConfirmModal` naming the skill. `SkillForm`'s "Draft with AI" asks through a `ConfirmModal` ("Replace description?") only when a description already exists.

### Admin Portal — Providers & Models

`/admin/providers` (provider cards + the selected provider's detail, including its models table) and `/admin/models` (the separate role-assignment page — Supervisor/Studio Assistant/Title/Guard model selects).

**Dialog → replacement table:**

| Was (dialog) | Now |
|---|---|
| `AddProviderModal` (form dialog) | Route page `/admin/providers/new` |
| Rotate key (`window.prompt("Enter new API key:")` — a real gap; no UI existed beyond the bare browser prompt) | A guarded inline Change: the masked key + a "Change" button expand an `InlinePanel` ("Change API key") with a New Key field and its own Cancel/Save |
| `AddEditModelModal` (form dialog) | `InlineEditorBand` — Add renders above the models table, Edit renders under the row |
| `RemoveProviderModal` / `RemoveModelModal` | Unchanged — plain `ConfirmModal` confirms with their own 409-blockers list body |
| `/admin/models`'s header-right "Save Changes" button | The shared `StickySaveBar`, at the bottom — no dialogs existed on this page; presentational only |

- **Provider cards** keep their pre-existing shape, unchanged by the original design.
- **Models table** moves onto the shared `DataTable` (columns Identifier/Display Name/Context/Cost/**Retries** ("3 retries" / "1 retry" / "No retries")/Enabled, a kebab `RowMenu` for Edit/Remove — replacing the old bare pencil/trash icon pair). Same `DataTable`-row-focusability workaround as Blocks above: the bare `data-agent-id` for `llm_models_write`'s `focus_element` target lives on the "Identifier" column's own inner span, `getRowId` returns a prefixed key.
- **Add/Edit model** (`ModelEditorFields`, shared by both) — every one of the deleted modal's real fields survives, Discover included (its own design footnote says "not drawn (space)", not "removed").
- **The model editor band is in four tabs**, the shared `TabStrip` (`idPrefix` `model-editor`; each tab carries `data-agent-id="model-editor-tab-<key>"`), the same in Add and Edit. The band opens on **General**, with focus on its first editable field (the identifier in Add, the display name in Edit; opened by a row-menu refresh, the panel takes focus once it has loaded). Because a tab strip does not fit the 220 px column of a single-control band, `InlineEditorBand` takes a `wide` prop and gives the model editor a content column of up to 640 px (Save/Cancel stay at the band's right).

  | Tab | Fields |
  |---|---|
  | **General** | Model Identifier (Add: Discover and its list as before; Edit: locked, with the "Refresh from provider" button), Display Name |
  | **Limits & cost** | Context Window, Max output tokens, Max tool result size, Cost / 1k input, Cost / 1k output (two columns; Max tool result size spans both) |
  | **Reasoning & inputs** | Thinking effort, Thinking budget, Modalities |
  | **Retries** | The five retry settings (below) |

  - **One form.** Every tab panel stays mounted and is `hidden` when not selected (`role="tabpanel"`, `id` `model-editor-panel-<key>`), so a value survives a tab switch, the band's dirty state and Save/Cancel cover the whole form, and every field keeps its `id` and `data-agent-id`.
  - **Errors across tabs.** A tab whose fields hold a validation error shows a small error-coloured dot, and its accessible name gains ", has errors". Which tab owns which error: Limits & cost has Max output tokens and Max tool result size (including "Max output tokens (X) must be larger than the thinking budget (Y).", which sits under Max output tokens); Reasoning & inputs has the Thinking budget; Retries has the retry fields; General has a required Display Name (or, in Add, Model Identifier) that is empty once the admin has started typing (a fresh Add band is not marked, and the empty field says "Required."). A server 422 on a field, or a Save that finds an error, selects the first tab (in tab order) that has one and focuses its first invalid field. Save is disabled under the same conditions as before, so a client-side error is already marked while the admin types.
- **Max output tokens:** on the Limits & cost tab, in the first row beside Context window, a number `Input` "Max output tokens (optional)", placeholder "Provider default", empty = the provider's default (nothing sent). Helper text: "The most tokens one reply may use, thinking included. Empty uses the provider's default. Raise it if this model stops with “ran out of room”." A plain text field (`inputMode=numeric`), so an entry like “8k” or “8,000” is an inline error rather than a silently cleared cap. Also refused by the server (422, `field: max_output_tokens`, its own sentence shown under the input): a cap at or above the model's context window, and one not larger than the model's thinking budget (the Thinking budget field when set, else an Anthropic model's budget for its thinking effort) — a later change of thinking level or context window that would strand a stored cap is refused the same way. Checked as typed, 1–1,000,000 whole numbers: the inline error "Enter a whole number from 1 to 1,000,000, or leave it empty." blocks Save and sits under its own input (its tab carries the error dot); a server refusal (`field: max_output_tokens`) shows the same line. Create omits it when empty; edit sends only a change, and `null` when the admin empties a stored value.
- **Limits filled from the provider:** picking a model in Add model's discovery dropdown fills Context window, Max output tokens and both costs with what the provider reports, falling back to CollHive's known-models table. Every field stays editable before Save.
  - **Source line** under the fields, saying where each value came from, e.g. "Filled from the provider: Context window; from CollHive's known-models table: Max output tokens".
  - **Ollama:** the pick makes one lookup and shows "Reading this model's limits…" while it runs. Anything typed meanwhile is kept, since the lookup fills only empty fields. A failed lookup says so on the same line and fills nothing.
- **Refresh from provider:**
  - **Where:** one model's refresh opens **inside that model's edit band, above the tab strip**. "Refresh from provider" in the row menu opens the band first (on General) when it is not already open, then the panel; the band's own button, on General, opens the same panel. Opening one model's band closes another's, exactly as Edit does. Closing the panel (its Close, or Escape inside it) leaves the band open. Inside a band the panel does not trap Tab: Tab flows on to the tab strip, the fields and Save/Cancel. "Refresh all models" covers every model, so it has no band: it stays a button next to Add model with its panel above the table.
  - **Dirty band:** while a model band (Add or Edit) has unsaved edits, **every** refresh entry point is disabled (the band's button, every row's "Refresh from provider", and "Refresh all models"), each with the reason "Save or cancel your edits before refreshing." linked through `aria-describedby`, so opening a refresh can never replace a draft. Edits typed into a band **after** its panel opened disable the panel's Apply instead, with "Save or cancel your edits before applying." beside it (linked through `aria-describedby`), since an apply re-seeds the band. After an apply the band re-seeds from the saved row, so the next Save keeps the refreshed values.
  - **After an apply (one model)** the band stays open on the saved values and the panel closes, so the admin sees the new values at once. If the server refused the model, the panel stays so its message can be read.
  - **The diff panel** (`ModelRefreshPanel`, an `InlinePanel`, no dialog) lists each model with rows **Field / Current / Provider**, each with an "Apply <field> to <model>" checkbox.
    - Provider-reported rows start ticked. Rows from the known-models table carry a "known value" tag and start **unticked**, so a hand-set (e.g. negotiated) price is never overwritten by a quick Apply.
    - The button reads "Apply N changes" and is disabled with nothing ticked. Nothing is written before it.
  - **A model with no rows** shows one line: "Up to date.", "Not found at the provider — left unchanged.", the not-checked message (the provider's list was longer than CollHive reads), or the lookup's error.
  - **A failed preview** shows the error with a Retry button.
  - **After Apply** each model shows its result. A field whose provider value changed since the preview is not written and is named as "Changed since preview, not applied". A model the model rules refuse shows the rule's own sentence, and the others still apply.
- **Studio Assistant's confirm card:** for a tool that declares confirm details, the Approve/Decline card adds a compact "What will change" table (for a refresh: Model, Field, Current, Provider, Source) with its notes below (not found, not checked, lookup errors, differences not applied). Approving writes exactly those rows.
- **Thinking budget:** below the thinking level, a number `Input` "Thinking budget (tokens, optional)", placeholder "Thinking effort only". Helper text: "The most tokens the model may spend thinking. When set, the provider gets this number and the thinking effort is not sent. Empty uses the thinking effort alone. It must be smaller than Max output tokens, and cannot be set while thinking is Off." Max output tokens' helper adds "…and larger than the thinking budget when one is set (an Anthropic model's thinking effort has a budget of its own)."
  - **Disabled** where the provider or model takes a level only, with the server's reason in place of the helper: "This provider takes a thinking level only." or "This model thinks adaptively, so it takes a thinking level only." The Add form decides from the provider kind before a model exists (Anthropic stays enabled and relies on the server). A model that still holds a budget it can no longer use keeps the field enabled and its value shown, so the admin can clear it.
  - **Inline errors** (Save is held back): "Enter a whole number from 1 to 1,000,000, or leave it empty."; "An Anthropic thinking budget must be at least 1024 tokens."; "Thinking is off. Clear the thinking budget or pick a thinking level."; and under Max output tokens, "Max output tokens (X) must be larger than the thinking budget (Y)." A server refusal on the field shows its own sentence under it.
- **Max tool result size:** below Max output tokens, a number `Input` "Max tool result size (optional)", placeholder "Automatic", in characters. Helper text: "In characters: the most of one tool result sent to the model. A longer result is cut to its start and end, and the model can read the rest in pages. Empty = automatic: 5% of the model's context window, between 4,096 and 65,536 characters (16,384 when no context window is set). It must be smaller than the context window." A plain text field like Max output tokens (an entry such as "20k" or "20,000" is an inline error, never a silently cleared limit). Checked as typed, whole numbers from 1,024 to 4,194,304: the inline error "Enter a whole number from 1,024 to 4,194,304, or leave it empty for automatic." blocks Save and sits under its own input; a server refusal (`field: max_tool_result_chars`, including a value at or above the context window's character equivalent) shows the server's own sentence there. Create omits it when empty; edit sends only a change, and `null` when the admin empties a stored value.
- **Retries tab (`ModelRetrySettings`; the editor's fourth tab, it was a collapsed "Advanced: retries" section):** contents, in order:
  1. Muted helper text: "Applies to temporary failures (rate limited, overloaded, connection dropped). Permanent errors go straight to the backups."
  2. "Retries before moving on": a number `Input`, 0–20.
  3. A checkbox, "Respect the provider's Retry-After and quota reset", with the helper "Off: this model's own wait rule is used instead, even when the provider says its quota resets hours later."
  4. "Longest wait to honour (seconds)": 1–3600, enabled only while the box is ticked.
  5. "Wait between retries": a `Field`-labelled radio group, "Exponential backoff with random jitter" (the default) or "Fixed".
  6. An indented "Fixed wait (seconds)" `Input`, 1–300, enabled only while Fixed is selected. (It is not drawn inline as "Fixed: [N] seconds"; it is a separate labelled input so the shared `Input` keeps its label-above layout and its own accessible name in the band's 220 px column.)
  7. "Output retries": a number `Input`, 0–5, always enabled, with a helper sentence. How many times a reply in an unusable form (prose where a tool call was required) is sent back to the same model before that run fails (then one same-model retry when "Retries before moving on" is above 0, then the backups).

  Behaviour:
  - Disabled inputs stay mounted, so a typed value survives toggling. A disabled field is never validated or sent; the stored value or the default stands.
  - An out-of-range or non-whole value shows "Enter a whole number from {min} to {max}." under the input (`aria-invalid`), and Save is disabled.
  - A server `RetrySettingError` (the 422 `detail` **object**) shows the same wording under the input its `field` names, selecting that tab. A list-shaped 422 (and any unrecognised object) shows "The server could not accept these values. Check the fields and try again." in the band's error line. The next edit clears the error.
  - Create sends all six values (3 / on / 120 / exponential / 5 / 2). Edit sends only the retry fields that changed.
  - The bounds and defaults have one client copy, `apps/admin/lib/retrySettings.ts`, which mirrors `backend/constants.py`.
- **Rotate key** — Cancel/a successful Save return focus to the "Change" button (`btn-rotate-key`), via a dedicated `useEffect` keyed on a counter, not a `setTimeout` (which races React's real commit timing in the browser when the close call runs from an async continuation after `await`).
- **`/admin/models`** — the save affordance moved from a header button to the shared bottom bar. The page is a `TabStrip` of tabs — **Supervisor, Studio Assistant, Conversation title, Guard** and **Conversation summary** — each holding one `ModelSetting` (one ordered list, entry 1 the first choice). The selected tab is in the URL (`?tab=supervisor|admin_agent|title_generator|guard|summary`; unknown or missing = Supervisor), written with `history.replaceState` (after a hard load of a URL that already has a query, Next ignores a search-only `router.replace`), so a reload or a Studio Assistant navigate (which also selects the tab its route names) lands on it, and switching tabs adds no history entry. Each tab keeps its own draft. Save sends **only the settings that changed** — each one's whole list (an untouched setting is never re-validated by a save of another). The Conversation summary tab's empty state reads "No summary model — the answering persona's own models write it." A 422 refusal shows under the setting its `setting` field names, worded by its `code`; a refusal naming none of them, and any other failure, shows once under the card.
- **Provider block:** the selected provider's detail opens with a "Provider" block (`ProviderDetailsFields`) above the Model Discovery URL block — Name, Base URL and Org ID (optional) in the page's `Input` primitive, with their own inline Save in the same pattern as the discovery block's (no dialog). Save is disabled until a value differs from the saved provider and sends only the changed fields (`PATCH /api/admin/providers/{id}`; a cleared Org ID is sent as `null` and stored as NULL — the same PATCH now also lets the discovery block's "leave blank" really clear the field); a blank Name or Base URL is refused inline with no request; a duplicate name comes back as a 409 shown under the block, drafts kept. After a Base URL change the card, the header and the discovery placeholder follow, the previous Test result is cleared and a one-line hint says to run Test. The Base URL help text follows the provider's **kind** (`/api/admin/providers/kinds`'s `base_url_help`): Anthropic and Google — host only, the SDK appends its own path (e.g. `https://generativelanguage.googleapis.com`, no `/v1beta`); OpenAI-compatible — include the version segment (`https://api.openai.com/v1`), the client appends only `/chat/completions`. (The "the name selects the SDK" help text and rename guard are gone: the kind is explicit, below.) The inputs are disabled while a save is in flight; the "run Test" hint clears once Test has run or another provider is selected; stored values are compared trimmed, so a provider created with stray whitespace is not dirty on load. The Model Discovery URL block's placeholder and its "Leave blank to use …" line show the backend's computed default (`ProviderResponse.discovery_url_default`, per SDK: OpenAI-compatible `{base}/models`, Anthropic `{base}/v1/models`, Google `{base}/v1beta/models`) and follow a Base URL change; the create page's discovery placeholder is `{base}{discovery_path}` for the selected kind, computed as the Base URL is typed.
- **Provider kind:** `/admin/providers/new` opens with a **Kind** select (labels from `GET /api/admin/providers/kinds`), pre-selected from the typed name until the admin picks one; choosing a kind prefills Base URL with the kind's SDK default only while the field is empty or still holds that prefill (typed text is never overwritten); a kind with no default (`litellm`, `openai_compatible`, `ollama`, `vllm`, `huggingface`) marks Base URL required and refuses a blank one inline; Org ID is shown and sent only when the kind says it applies (`openai`); the Model Discovery URL field sits behind an "Advanced" disclosure whose placeholder is `{base}{discovery_path}` computed as the Base URL is typed. The Provider block gains the same Kind select — changing it shows "This provider's models use the X SDK on their next call." — with the per-kind Base URL help and Org ID visibility (Org ID stays visible while a value is stored so it can be cleared). Provider cards show the kind's label.
- **Tabs:** `/admin/providers` gains a tab strip — **Providers | Chains** — on the shared `SectionTabs` (the Automations section's strip, extracted; `app/admin/providers/layout.tsx`; each tab a real route). "Providers" is current on `/admin/providers` and `/admin/providers/new`; "Chains" on `/admin/providers/chains`.
- **Chains tab (`/admin/providers/chains`, `ChainsPageInner`):** named, ordered lists of models (the page header says what they are for: a model setting's list can name a chain, whose models are then tried in order — as its first choice too). Each chain is a card (`ChainCard`, a labelled region): its name, "N models · K skipped", and the members in order as "Provider / Model"; a member whose model or provider is disabled stays listed, muted, with a warning-coloured "model disabled — skipped" / "provider disabled — skipped" flag; a chain whose models were all deleted reads "No models — its models were deleted, so this chain adds nothing. Edit it to add one." **New chain** (header action) opens `ChainEditor` inline above the list; a card's **Edit** opens it inside the card. `ChainEditor` is an `InlinePanel` (no dialog — typed input): a Name `Input` and "Models, in the order they are tried" on the shared `OrderedListEditor`, one shared `ModelSelect` per row ("Model 1", "Model 2", …; Add model / Move up / Move down / Remove, at least one row; a row's picker never offers a model another row already holds). Save is offered only for a list the backend accepts — a name, no blank row, no model twice — and the reason shows inline ("Choose a model in every row.", "A model may appear only once in a chain."); a save sends only what changed (`PATCH` the name, `PUT` the ordered members); a server error such as a taken name shows inline and keeps the editor open; Cancel/a save returns focus to whatever opened it. One editor at a time: asking for another (a card's Edit, or New chain) while the open one has unsaved changes is refused inline in the open editor — "Save or cancel your changes first." — and nothing is discarded; with no unsaved changes it simply switches. Every picker in the editor shares one model list (one fetch), and Add model puts focus straight into the new row's picker. Member numbers are always 1, 2, 3 … (the server renumbers after a model delete). **Delete** is a yes/no `ConfirmModal`; when the chain is in use the dialog closes and the card shows an inline alert — "Can’t delete — this chain is still used by:" with one line per setting ("Persona: Finance", "Model setting: Supervisor") and a Dismiss link. **Studio Assistant:** `create_model_chain` lands here and focuses the new card; an assistant navigation to this route while the admin is on it reloads the chains (`useAgentNavigateReload`; the shared chain list refreshes on the same event).
- **Remove model / Remove provider:** **a model that any model list holds — directly, or through a chain a list holds — cannot be removed.** The server answers 409, and `EntityDeleteBlockersModal` lists each holder: the system settings by name, each persona and skill, as "Finance" or "Finance (through the chain EU only)". A model only in chains no list holds is removed and leaves those chains: the remove confirm asks the server on open (the `delete-impact` dry run) and says "It will also be removed from the chain(s) X, Y." plus "Y will be left with no models." for a chain that would end up empty (a provider delete counts all its models). (backup lists lost the model silently and a title or guard setting running on it was cleared.)
- **One model list on every model setting (one list):** the shared `ModelSetting` (one `ModelListEditor`) everywhere — Admin → Models' four tabs, the persona "Models" panel, persona-new ("Models" — required, starting with one blank first-choice row that the first loaded model prefills), and the skill form's "Override Models" (edit only; optional, empty = the persona's list; sent only when it changed). A 422 model-setting refusal shows inline at the setting, never with the form's other errors; on the persona forms the panel/page stays open.
- **Not restyled**: the provider detail's "Test" button and the Model Discovery URL's own "Save" button still use the pre-restyle hand-rolled button style (uppercase text, rounded corners) — neither was part of a dialog that needed replacing.

### Admin Portal — Audit Log: Employee Tool Calls tab

`/admin/audit` (the default "Employee Tool Calls" tab only — see the "Audit Log Screen" note below for what's still out of scope).

- **Filter row.** The search box, the status `<select>` and two date inputs sit on the shared `FilterRow` primitive. The select is styled through `fieldControlStyle`, as in `UsersPageInner`. Everything searches on the server:
  - **Search** ("Search by user, skill, tool or server…") is debounced and matches names only: user email or name, skill, tool, and server, a deleted server by its recorded name. It never matches arguments, results or a user id.
    - It needs at least 3 characters. With 1 or 2, a hint says so, the table empties and nothing is sent.
    - The box takes at most 200 characters.
    - A search still in flight is cancelled when the text changes.
    - A search that runs past 5 seconds shows "This search took too long. Narrow the dates or the search."
  - **Status** lists only the real `audit_tool_calls.status` values.
  - **From date and To date** default to the last 30 days, counted as whole local days from midnight to midnight. The request always carries the window the pickers show, and "today" is fixed when the tab opens. A range over 90 days is refused inline before any request, with a message naming the limit; the table empties and Load more hides. Both inputs are then marked invalid and point at that message. A server 422 is shown the same way.
  - **Load more** under the table appends the next page, newest first. There is still no count. A filter change hides it until the new first page arrives, so pages from two searches never mix.
  - **The Time column** shows the date above the time, since rows can be up to 90 days old.
  - **The filters live in the URL** (`q`, `status`, `from`, `to`; dates as `YYYY-MM-DD`). A reload or a shared link shows the same view, and typing never adds history entries.
  - There is an empty state and a load error.
- **Table** — the events list moves onto the shared `DataTable`. The expandable row is unchanged in substance (already the shipped page's own inline behaviour) — restyled onto `DataTable`'s `renderBelowRow`, now rendered inside the shared `InlinePanel` primitive (title "Event Details", a real "Close" button in addition to re-clicking the row to collapse it).
- **Action and System cells.** Action shows the skill when the turn used one, else the persona it ran as, else "—"; a failed row adds its error code as a red second line (every failed row, not only one that failed before the Supervisor returned), then the tool's name. System shows the failed tool's server, "—" when there was none.
- **Event Details is a curated view, not raw JSON.** The panel body shows labelled sections, each field hidden when null and a section dropped when it has nothing:
  - **What**: persona, skill, server, tool, how it was dispatched, arguments.
  - **Outcome**: status, error code (red), where it failed (Routing / Model call / Tool call / Writing the answer / Other), the exception's class name, the summary, latency. The summary is the employee-facing text; the exception text is never on the row.
  - **Models and cost**: the routing model (only when the Supervisor made a call), the answer model (on a failure, the last one tried), tokens, and the stored cost, "(partial)" when it leaves a call out.
  - **Links**: the conversation id (the admin portal has no conversation page, because messages are encrypted per user, so it is shown as text), and **Show trace**, which loads the turn's trace rows on demand (sequence, event type, actor, each payload behind a disclosure).
  - A **Raw** disclosure keeps the whole object for debugging. An older row has none of the failure fields and simply shows what it has.
- **Row click, adapted to the primitive's contract** — `DataTable` supplies cell CONTENT per column, not a handler on the row's own `<tr>` (unlike the original design's whole-row `tr.hoverable` click target); each column's rendered content is wrapped in a small shared `ClickableCell` component carrying the identical toggle-expand handler, so clicking anywhere within any cell's own content still expands/collapses the row.
- **Not touched in this change** (design's own "Not shown" scope, and out of scope): the Admin Actions / OAuth Events / Explorer tabs, and the page's own tab strip (already the same hand-rolled pill style `/admin/system`'s tab strip uses, not the original design's distinct `.tab`/`.tabstrip` class).

### Admin Portal — Branding

`/admin/branding`. No dialogs existed on this page — every field (Tenant Name/App Display Name/Logo URL/Primary Color/Welcome Message/Support Email) was already always-editable. The only change is presentational: the header-right "Save Changes" button moves onto the shared `StickySaveBar` at the bottom, matching System/Models/the persona editor's shape. The Live Preview card (right) is unchanged — it genuinely renders `<img src={draft.logo_url}>` when a URL is set, falling back to a palette icon.

### Skills Management Screen

> **Location:** this screen lives at `/admin/automations/skills`
> (the Skills tab under the Automations section shell — see §Admin Portal —
> Automations section shell above), not a standalone top-level page. The
> spec below still describes the ORIGINAL bento-card layout as drawn before
> the route ever moved — it was already stale against the as-built
> list-panel + editor UI before the rebuild, and the actual rebuild (the
> declared-tools checklist, `expects`, read-only classification, the
> breadcrumb, filter by skill/tool) is recorded in §Admin Portal — Skill
> editor above, not by rewriting this stale block in place. Treat the
> block below as historical/superseded, not current. **Skill groups
> were — the as-built page is §Admin Portal —
> Automations: Skills (no skill groups) below.**

```
Page header:
Title: "Skills" (--text-2xl, --weight-bold)
Actions: [ + New Skill Group ] [ + New Skill ]

Skill Group Card (full width):
Header row:
Left: Group icon (20px, --color-warm-authority) + group name (--text-lg, --weight-semibold)
Right: Model badge (e.g. "claude-opus-4-6", --font-mono, --text-xs) + [ Edit ] [ + Skill ]
Border-bottom: 1px solid --color-border-dark

Skill chips (inside group card):
Horizontal wrap layout, gap --space-2
Each chip:
background: rgba(255,255,255,0.05)
border: 1px solid --color-border-dark
padding: 6px 12px, radius --radius-full
font: --text-sm
hover: border --color-border-accent
Active indicator: gold dot if skill is enabled

"Draft with AI" button:
Style: Ghost button with Sparkles icon
Position: bottom of each Skill Group card
Click: focuses Agent Panel with pre-filled prompt context
```

### MCP Server Configuration Screen

> **Superseded by the as-built page (migrated onto the shared
> primitives), documented in §Admin Portal — MCP Servers
> above.** The bento/tabbed layout below (a left server list + a
> Configuration/Tools/Logs tab set on the right) was never built —
> a `HideableListPanel` master/detail instead, and a later
> replaced THAT with the single `DataTable`+`RowMenu`+`InlinePanel` page
> described above. Treat the block below as historical, not current.

```
Server list (left column, ~340px):
Each server:
Icon: Server (20px)
Name: --text-sm, --weight-semibold
Type badge: "Jira" / "Salesforce" / "SQL" etc.
Status dot: green (connected) / red (error) / grey (disabled)
Active server: highlighted with --color-border-accent border

Server detail panel (right column, flex 1):
Header: server name + status badge + [ Test Connection ] [ Edit ] [ Disable ]

Tabs: [ Configuration ] [ Tools ] [ Logs ]

Configuration tab:
Form fields: Base URL, Auth method, Org ID, etc.

Tools tab:
List of MCP tools discovered on this server
Each tool: name (--font-mono) + description + parameter count

Logs tab:
Recent entries from audit_tool_calls for this mcp_server (joined to audit_trace_events for the expandable row trace).
Uses condensed table view — same column set as the full Audit Log Screen.
```

### Provider & Model Management Screen

> **Historical/superseded, not current** — this pseudocode block predates
> the shipped page (e.g. no "Rotate Key"/"Manage Models" per-card action
> pair exists; the real page selects a card to show its detail below the
> grid). The as-built page, including the no-modal migration,
> is recorded in **§Admin Portal — Providers & Models**
> above.

```
Provider cards (bento grid, 3 cols):
Each card:
Header: provider logo/icon + name + enabled toggle (right)
Body: model count, skill count using this provider
Status: "Connected" badge or "Disabled" badge
Action: [ Manage Models ] [ Rotate Key ]

Hover → reveals cost this month in --color-warm-authority

Model list (within provider):
Table: Model name | Context window | Cost/1k | Skills using | Enabled
Model name: --font-mono
Cost: formatted as $0.0000
Enabled: toggle switch

Verified Models Picker (used in the persona editor and the skill model override):
Dropdown/modal, searchable
Each option:
Left: provider dot (color-coded) + model display name
Middle: context window badge + cost tier badge (Low/Mid/Premium)
Right: enabled indicator
Grayed out if model or provider disabled
```

### Audit Log Screen

> **Historical/superseded, not current** — this pseudocode block predates
> the shipped page, which has FOUR tabs (Employee Tool Calls/Admin Actions/
> OAuth Events/Explorer), not two, and no result counter on Tab 1. The
> Employee Tool Calls tab's as-built shape, including the
> `FilterRow`+`DataTable` migration, is recorded in **§Admin Portal —
> Audit Log: Employee Tool Calls tab** above; the other
> three tabs are unchanged by that change and this block is still the only
> written record of their intended shape.

This screen has **two tabs** (one is not enough — admin actions and employee tool calls have different schemas and different forensic uses).

```
Header:
Title: "Audit Log"
Subtitle: "All actions executed through CollHive."

Tabs:
  [ Employee Tool Calls ] [ Admin Actions ]

------------------------------------------------------------
Tab 1 — Employee Tool Calls (audit_tool_calls + audit_trace_events)

Table columns: TIME | USER | ACTION | SYSTEM | STATUS

TIME:
--font-mono, --text-xs, --color-text-secondary
Format: HH:MM:SS

USER:
Avatar circle (24px, initials, background based on hash of user_id)
Name: --text-sm

ACTION:
Skill name: --text-sm, white
MCP tool: --text-xs, --color-text-secondary, below skill name

SYSTEM:
Provider/integration name
--text-sm, --color-text-secondary

STATUS:
Status Badge component — full canonical set:
  "Success" (green dot)
  "Clarification Requested" (warning dot)
  "RBAC Denied" (red dot)  ← distinct from Error per ARCH §audit_tool_calls
  "Error" (red dot)

Field-population caveat: rows with status=clarification_requested have NULL skill_group / skill_name / mcp_*; the table must render a placeholder ("—") not crash on missing values.

Row click → expands inline using Trace Panel component to render the full audit_trace_events sequence.

------------------------------------------------------------
Tab 2 — Admin Actions (audit_admin_actions joined to audit_admin_action_resolutions)

One row per draft, paired with its terminal resolution.

Table columns: TIME | ADMIN | ACTION TYPE | RESOLUTION | TARGET TABLE(S)

TIME: --font-mono --text-xs (draft created_at)
ADMIN: avatar + name (admin_user_id → users)
ACTION TYPE: badge — config_fix | skill_draft | rbac_suggested | mcp_discovered ...
RESOLUTION: Status Badge —
  "Confirmed" (green) | "Rejected" (muted) | "Failed" (red) | "Pending" (warning, draft has no resolution row yet)
TARGET TABLE(S): comma-separated tables_written from the resolution row (e.g. "skills, skill_tools, persona_skills")

Row click → reveals draft_payload vs confirmed_payload diff in a side-by-side panel using Code / JSON Display component.
```

-----

## Versioned Upgrade Screen (Electron)

Shown when backend returns `426 Upgrade Required` — triggered by the version check middleware (ARCHITECTURE.md §6).

**Why this screen can be branded even on a stale binary:** the version-check middleware **exempts** `GET /api/tenant/config`. If it didn't, a stale binary couldn't fetch its own branding payload (`logo_url`, `app_display_name`, `support_email`) and would have to render an unbranded forced-upgrade screen, which defeats the white-label promise. Every other route enforces the version gate; `GET /api/tenant/config` is the deliberate exception.

```
┌─────────────────────────────────────────────────────────┐
│                                                         │
│ [CollHive mark — branded, from tenant_config.logo_url]    │
│                                                         │
│   Update Required             │ ← --text-2xl, --weight-bold
│                                                         │
│   A new version of [app_display_name] is                │
│   required to continue. Updating now...                 │
│                                                         │
│   [━━━━━━━━━━━━━━━━━━━━━ ] 64%                          │ ← Progress bar
│                                                         │
│   If this takes too long, contact:                      │
│   [support_email]                                        │ ← clickable mailto link
│                                                         │
└─────────────────────────────────────────────────────────┘
```

- Full screen, `--color-ink` background
- Mark: `tenant_config.logo_url` if present; falls back to `ux-assets/svg/mark-white.svg` if `tenant_config` cannot be fetched (e.g. network failure)
- Progress bar: height 3px, background `rgba(255,255,255,0.1)`, fill `--color-warm-authority`
- If auto-update fails: replace progress bar with "Contact IT" message in `--color-error` and surface `support_email` more prominently

-----

## Accessibility

- All interactive elements have `:focus-visible` ring: `2px solid --color-warm-authority`, offset 2px
- Minimum contrast ratio: 4.5:1 for body text, 3:1 for large text
- All icon-only buttons have `aria-label`
- Status colors are never the sole indicator — always paired with text or icon
- Motion: respect `prefers-reduced-motion` — disable transitions and animations
- Keyboard navigation: full Tab/Enter/Escape support for all modals and drawers
- **Backdrop-click dismissal** (shared `ConfirmModal` primitive, `dismissOnBackdrop` prop, default `true`): a destructive/confirm dialog (a delete confirmation, a plain informational or picker dialog) dismisses on a backdrop click, matching standard modal UX. A **form dialog that holds typed input** (e.g. edit/create forms with text fields) sets `dismissOnBackdrop={false}` — a stray click beside the panel would otherwise silently discard unsaved work with no undo. Escape has its OWN independent gate, `dismissOnEscape` (default `true`) — most dialogs leave both at their defaults or set only `dismissOnBackdrop={false}`; a dialog whose content is a one-time secret (the admin Users page's setup-link dialog) sets BOTH to `false`, since neither an accidental click nor an accidental Escape may discard it.

-----

## Responsive Behaviour

```
Breakpoints:
sm: 640px
md: 768px
lg: 1024px
xl: 1280px ← Agent Panel switches from side-by-side to overlay
2xl: 1536px

Admin Portal (web):
< 1280px: Agent Panel becomes overlay drawer (triggered by button in header)
< 1024px: Sidebar collapses to icon-only automatically
< 768px: Not a supported target — Admin Portal is desktop-first

Electron app:
Minimum window: 900×600px
Default window: 1100×760px
Resizable: yes, with min constraints enforced
```

-----

## Implementation Notes for Claude Code

1. **Use Tailwind CSS** where possible — map tokens above to Tailwind config extension
1. **Hand-rolled components on the `@collhive/brand` token system are the base** — there is **no shadcn/ui**. The admin portal (`apps/admin`) uses bespoke Tailwind components in `app/admin/_components/` (`Btn`, `Field`, `Input`, `Combobox`, `ModelSelect`, `StatusBadge`, …); the chat shells share `@collhive/chat-ui`. Extend these, and reuse `var(--color-*)` brand tokens — don't introduce shadcn/Radix. (This doc originally specced shadcn/ui; the implementation diverged.)
1. **Both themes on the web surfaces** — the admin portal and the employee web chat offer System / Dark / Light, default `system` (see §Theme switch); the Electron app stays dark until its theme work lands, and mobile likewise
1. **Gold accent is reserved** — use `--color-warm-authority` only for: active nav states, primary CTAs, active borders, persona indicators, and status highlights. Do not use it for body text or decorative elements.
1. **Font loading** — load Inter from Google Fonts or bundle locally; JetBrains Mono for all monospace
1. **Electron specifics**: use `electron-builder` for packaging; `safeStorage` for token storage; set `titleBarStyle: 'hiddenInset'` on macOS for native feel
1. **Animation**: use Framer Motion for React animations — respect `useReducedMotion()`
1. **Icons**: `lucide-react` package — import individually, never import the whole library
1. **The Agent Panel is rendered in `apps/admin/app/admin/_components/AdminShell.tsx`** — it must persist across all admin route navigations without re-mounting
1. **Branding is runtime-dynamic** — `tenant_name`, `app_display_name`, `logo_url`, `primary_color`, `welcome_message`, and `support_email` are fetched from `GET /api/tenant/config` at launch (the only unauthenticated route — see ARCHITECTURE.md §4) and applied via CSS custom property override on `:root`. Do not hardcode brand values.
1. **Default brand assets live in `ux-assets/`** — when `tenant_config` does not override (e.g. self-hosted CollHive without white-labelling), use the files in `ux-assets/svg/` and `ux-assets/icons/`. The Electron build pipeline copies these into the app bundle; the Next.js Admin Portal references them from `/public/brand/` (mirror of `ux-assets/` at build time).

```js
// Apply tenant branding at runtime
function applyTenantBranding(config) {
const root = document.documentElement;
if (config.primary_color) {
root.style.setProperty('--color-accent', config.primary_color);
root.style.setProperty('--color-warm-authority', config.primary_color);
}
}
```
