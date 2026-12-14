# CollHive — Brand Assets

Calibrated SVG asset library matching the published CollHive brand guide.

## The Mark

The CollHive mark is a **closed rectangular frame** with two short feet at the bottom and a **wide notch** between them. A **gold accent bar** sits in the notch — mostly inside the frame interior, extending slightly below the bottom edge.

```
┌─────────────┐
│             │   ← closed frame on top, left, right
│             │
│             │
│             │
└──┐  │  ┌────┘   ← bottom edge has wide notch in the middle
   │  ▌  │
      ▌            ← gold accent bar sits in notch, drops below
```

### Geometry (master proportions)

```
ViewBox:        100 × 108
Frame outer:    86w × 90h (slightly portrait)
Stroke:         7 (≈8% of frame width)
Bottom feet:    23 wide each, with 40-wide centred notch
Gold bar:       7w × 30h, centred horizontally
                17 inside frame + 13 below bottom edge
```

---

## File Inventory

### `svg/` — Full vector assets

| File | Use Case |
|---|---|
| `mark.svg` | Master mark with `currentColor` — style via CSS |
| `mark-white.svg` | Mark with white frame + gold accent (dark backgrounds) |
| `mark-dark.svg` | Mark with ink frame + gold accent (light backgrounds) |
| `mark-mono-white.svg` | Solid white, no gold (print, foil, single-color contexts) |
| `mark-mono-dark.svg` | Solid ink, no gold |
| `mark-mono-grey.svg` | Disabled/muted state |
| `mark-mono-ghost.svg` | 25% opacity for empty states and watermarks |
| `logo-primary-dark.svg` | Mark + wordmark + tagline, for dark backgrounds |
| `logo-primary-light.svg` | Mark + wordmark + tagline, for light backgrounds |
| `logo-horizontal-dark.svg` | Horizontal lockup (mark + wordmark side by side) — dark |
| `logo-horizontal-light.svg` | Horizontal lockup — light |
| `monogram-dark.svg` | App icon — ink rounded square |
| `monogram-slate.svg` | App icon — slate rounded square |
| `monogram-light.svg` | App icon — white rounded square |
| `monogram-gold.svg` | App icon — gold rounded square (collateral) |

### `icons/` — Pixel-optimised small sizes

| File | Size | Use Case |
|---|---|---|
| `favicon.svg` | 32×32 | Browser tab — has built-in dark rounded background |
| `tray-icon-16.svg` | 16×16 | macOS menu bar — pixel-aligned, transparent bg |
| `tray-icon-32.svg` | 32×32 | Retina menu bar — transparent bg |
| `apple-touch-icon.svg` | 180×180 | iOS home screen — has built-in dark rounded background |

---

## Usage

### In React / Next.js

```tsx
import LogoPrimary from '@/assets/svg/logo-primary-dark.svg';
import Mark from '@/assets/svg/mark-white.svg';

// Direct use
<img src={LogoPrimary} alt="CollHive" />

// As inline SVG (for currentColor styling)
import { ReactComponent as Mark } from '@/assets/svg/mark.svg';
<Mark className="text-white" />
```

### `mark.svg` with `currentColor`

The base `mark.svg` uses `fill="currentColor"` for the frame, allowing CSS to style it dynamically:

```css
.mark { color: white; }              /* white frame */
.mark.disabled { color: #5C5C5C; }   /* grey frame */
.mark:hover { color: #C8AB6B; }      /* gold frame on hover */
```

The gold accent bar is always `#C8AB6B` regardless of `currentColor`.

### Electron — App Icons

For Electron `electron-builder.yml`:

```yaml
mac:
  icon: build/icon.icns      # generate from monogram-dark.svg at 1024×1024
win:
  icon: build/icon.ico       # generate from monogram-dark.svg at 256×256
linux:
  icon: build/icon.png       # generate from monogram-dark.svg at 512×512
```

To generate platform icons from the SVG, use `electron-icon-builder` or `iconutil` (macOS).

### Favicon HTML

```html
<link rel="icon" href="/icons/favicon.svg" type="image/svg+xml">
<link rel="apple-touch-icon" href="/icons/apple-touch-icon.svg">
```

### Tray Icon (Electron)

```js
import { Tray, nativeImage } from 'electron';
import path from 'path';

// Use 16×16 on macOS, 32×32 on Windows/Linux
const iconPath = process.platform === 'darwin'
  ? path.join(__dirname, 'icons/tray-icon-16.svg')
  : path.join(__dirname, 'icons/tray-icon-32.svg');

const tray = new Tray(nativeImage.createFromPath(iconPath));
```

For macOS template image behaviour (auto-inverts in dark/light menu bar), convert the SVG to a `Template.png` and call `image.setTemplateImage(true)`.

---

## Color Palette

| Name | Hex | Use |
|---|---|---|
| Ink | `#0D0F12` | Primary background, dominant dark |
| Slate | `#1A1F28` | Secondary dark surface |
| Stone | `#E6E6E5` | Light background |
| Warm Authority | `#C8AB6B` | **Gold accent** — bar, CTAs, active states |
| Sand Accent | `#E2DBC8` | Soft gold for hover states |

---

## Preview

Open `preview.html` in a browser to inspect all assets across multiple background surfaces.
