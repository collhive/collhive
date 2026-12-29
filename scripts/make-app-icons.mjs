#!/usr/bin/env node

/**
 * make-app-icons.mjs: draws the installable apps' icons from CollHive's own
 * mark (apps/admin/public/mark-white.svg) with sharp, and writes them under
 * apps/web/public/icons and apps/admin/public/icons. The PNGs are committed;
 * run this only when the mark or the palette changes:
 *
 *   node scripts/make-app-icons.mjs
 *
 * The chat's icon is the white mark with its gold bar on the ink ground. Studio's is
 * the whole mark in ink on the gold ground (the gold bar would vanish on gold), so
 * the two never look alike on a home screen. Colours are read from the brand
 * package, never typed here.
 *
 * Per app: icon-192.png and icon-512.png (purpose "any"), icon-maskable-512.png
 * (the mark inside the 80% safe zone on a solid ground), apple-touch-icon.png
 * (180 px, opaque) and favicon-32.png.
 */

import { readFileSync, writeFileSync } from "node:fs";
import { createRequire } from "node:module";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import sharp from "sharp";

const ROOT = join(fileURLToPath(new URL(".", import.meta.url)), "..");
const require = createRequire(import.meta.url);
const { colors } = require(join(ROOT, "packages", "brand", "colors.cjs"));

const MARK = readFileSync(join(ROOT, "apps", "admin", "public", "mark-white.svg"), "utf-8");
// The mark's drawn box inside its 100 x 108 viewBox.
const MARK_BOX = { x: 7, y: 5, w: 86, h: 98 };

/** The mark's inner shapes with every fill set by `fills`: `{ body, bar }`. */
function markShapes({ body, bar }) {
  const inner = MARK.replace(/^[\s\S]*?<svg[^>]*>/, "").replace(/<\/svg>\s*$/, "");
  return inner
    .replace(/fill="white"/g, `fill="${body}"`)
    .replace(/fill="#C8AB6B"/gi, `fill="${bar}"`);
}

const APPS = {
  web: { ground: colors.ink, mark: { body: "#ffffff", bar: colors.warmAuthority } },
  admin: { ground: colors.warmAuthority, mark: { body: colors.ink, bar: colors.ink } },
};

/** A square PNG of `size` px: the ground, and the mark centred at `markWidthShare` of the width. */
async function draw(app, size, markWidthShare) {
  const scale = (size * markWidthShare) / MARK_BOX.w;
  const left = (size - MARK_BOX.w * scale) / 2 - MARK_BOX.x * scale;
  const top = (size - MARK_BOX.h * scale) / 2 - MARK_BOX.y * scale;
  const svg =
    `<svg xmlns="http://www.w3.org/2000/svg" width="${size}" height="${size}" viewBox="0 0 ${size} ${size}">` +
    `<rect width="${size}" height="${size}" fill="${app.ground}"/>` +
    `<g transform="translate(${left} ${top}) scale(${scale})">${markShapes(app.mark)}</g></svg>`;
  return sharp(Buffer.from(svg)).flatten({ background: app.ground }).png().toBuffer();
}

// Share of the icon's width the mark takes. Maskable: the mark's diagonal
// (130 units of 100 across) stays inside the 80% safe circle.
const ANY_SHARE = 0.6;
const MASKABLE_SHARE = 0.5;

for (const [name, app] of Object.entries(APPS)) {
  const dir = join(ROOT, "apps", name, "public", "icons");
  const files = {
    "icon-192.png": [192, ANY_SHARE],
    "icon-512.png": [512, ANY_SHARE],
    "icon-maskable-512.png": [512, MASKABLE_SHARE],
    "apple-touch-icon.png": [180, ANY_SHARE],
    "favicon-32.png": [32, 0.7],
  };
  for (const [file, [size, share]] of Object.entries(files)) {
    writeFileSync(join(dir, file), await draw(app, size, share));
  }
}
