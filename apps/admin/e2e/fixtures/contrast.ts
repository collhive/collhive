/**
 * The WCAG text-contrast probe shared by the admin walk (contrast.spec.ts)
 * and the employee web chat's (apps/web/e2e/chat-contrast.spec.ts): `collectContrastFailures` runs INSIDE the page via
 * `page.evaluate` and samples every visible text node's computed colour
 * against its real composited background.
 */

export interface ContrastFailure {
  route: string;
  tag: string;
  text: string;
  ratio: number;
  threshold: number;
  color: string;
  background: string;
  fontSize: number;
  fontWeight: number;
}

/**
 * Runs INSIDE the page (via `page.evaluate`) — no closures over the outer
 * scope, everything it needs is a DOM global. Walks every text node under
 * `<body>`, skips anything not actually visible (zero-size client rects,
 * `visibility:hidden`, or a dimmed/disabled ancestor — WCAG's own text-
 * contrast requirement, SC 1.4.3, doesn't apply to disabled controls), and
 * for each survivor computes its effective (alpha-composited, walking up
 * to a "canvas" of opaque white) background and asserts the WCAG 2.2
 * ratio against the size/weight-appropriate floor — 3:1 for text >=24px,
 * or bold (>=700) text >=19px; 4.5:1 otherwise. Returns only the failures
 * (an empty array is the pass state), one entry per failing text node,
 * capped at the ROUTE level by the caller merging across routes.
 */
export function collectContrastFailures(): Omit<ContrastFailure, "route">[] {
  // Resolves ANY valid CSS colour string (a literal rgb()/rgba(), hsl(),
  // a named colour, or — the actual reason this exists — a color-mix() result) to concrete RGBA bytes via a 1x1
  // canvas. A regex over the STRING `getComputedStyle` returns can only
  // match the shapes it was written for; canvas's `fillStyle` setter is
  // the browser's OWN colour parser — the same one that has to resolve
  // the string to actually paint anything — so it can never silently
  // "not recognise" a valid colour the way a hand-written regex can, and
  // never DROPS a layer from the composite the way this file's earlier,
  // regex-based parser did whenever a background didn't match its
  // hardcoded rgb()/rgba() shape.
  let probeCanvas: HTMLCanvasElement | null = null;
  function resolveColor(css: string): { r: number; g: number; b: number; a: number } | null {
    if (!css || css === "transparent" || css === "rgba(0, 0, 0, 0)") {
      return { r: 0, g: 0, b: 0, a: 0 };
    }
    probeCanvas ??= document.createElement("canvas");
    probeCanvas.width = 1;
    probeCanvas.height = 1;
    const ctx = probeCanvas.getContext("2d", { willReadFrequently: true });
    if (!ctx) return null;
    ctx.clearRect(0, 0, 1, 1);
    try {
      ctx.fillStyle = css;
    } catch {
      return null;
    }
    ctx.fillRect(0, 0, 1, 1);
    const [r, g, b, a] = ctx.getImageData(0, 0, 1, 1).data;
    return { r, g, b, a: a / 255 };
  }

  function relativeLuminance(c: { r: number; g: number; b: number }): number {
    const srgb = [c.r, c.g, c.b].map((v) => {
      const n = v / 255;
      return n <= 0.03928 ? n / 12.92 : ((n + 0.055) / 1.055) ** 2.4;
    });
    return 0.2126 * srgb[0] + 0.7152 * srgb[1] + 0.0722 * srgb[2];
  }

  function contrastRatio(
    c1: { r: number; g: number; b: number },
    c2: { r: number; g: number; b: number }
  ): number {
    const l1 = relativeLuminance(c1);
    const l2 = relativeLuminance(c2);
    const lighter = Math.max(l1, l2);
    const darker = Math.min(l1, l2);
    return (lighter + 0.05) / (darker + 0.05);
  }

  // Alpha-composites every ancestor's background-color from the document
  // root down to `el` onto an opaque white canvas (the actual page/viewport
  // backdrop) — a translucent wash (e.g. a `color-mix(... , transparent)`
  // token) only reads correctly against what's really behind it, not
  // against a bare assumption of black or white.
  function effectiveBackground(el: Element): { r: number; g: number; b: number } {
    const chain: Element[] = [];
    let node: Element | null = el;
    while (node) {
      chain.push(node);
      node = node.parentElement;
    }
    let acc = { r: 255, g: 255, b: 255 };
    for (let i = chain.length - 1; i >= 0; i--) {
      const cs = getComputedStyle(chain[i]);
      const c = resolveColor(cs.backgroundColor);
      if (!c || c.a === 0) continue;
      acc = {
        r: c.r * c.a + acc.r * (1 - c.a),
        g: c.g * c.a + acc.g * (1 - c.a),
        b: c.b * c.a + acc.b * (1 - c.a),
      };
    }
    return acc;
  }

  function isDimmedOrHidden(el: Element): boolean {
    let node: Element | null = el;
    while (node) {
      const cs = getComputedStyle(node);
      if (cs.display === "none") return true;
      const opacity = Number.parseFloat(cs.opacity);
      if (!Number.isNaN(opacity) && opacity < 0.99) return true;
      node = node.parentElement;
    }
    return false;
  }

  const failures: Omit<ContrastFailure, "route">[] = [];
  const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
  let node: Node | null;
  // biome-ignore lint/suspicious/noAssignInExpressions: TreeWalker's own idiom
  while ((node = walker.nextNode())) {
    const text = node.textContent;
    if (!text?.trim()) continue;
    const el = node.parentElement;
    if (!el) continue;
    const cs = getComputedStyle(el);
    if (cs.visibility === "hidden") continue;
    if (isDimmedOrHidden(el)) continue;

    const range = document.createRange();
    range.selectNodeContents(node);
    const rects = range.getClientRects();
    if (rects.length === 0 || (rects[0].width === 0 && rects[0].height === 0)) continue;

    const color = resolveColor(cs.color);
    if (!color) continue;
    const background = effectiveBackground(el);
    const ratio = contrastRatio(color, background);

    const fontSize = Number.parseFloat(cs.fontSize);
    const fontWeight = Number.parseInt(cs.fontWeight, 10) || 400;
    const isLargeText = fontSize >= 24 || (fontWeight >= 700 && fontSize >= 19);
    const threshold = isLargeText ? 3 : 4.5;

    if (ratio < threshold) {
      failures.push({
        tag: el.tagName,
        text: text.trim().slice(0, 60),
        ratio: Math.round(ratio * 100) / 100,
        threshold,
        color: cs.color,
        background: `rgb(${Math.round(background.r)}, ${Math.round(background.g)}, ${Math.round(background.b)})`,
        fontSize,
        fontWeight,
      });
    }
  }
  return failures;
}

export interface PlaceholderContrast {
  text: string;
  ratio: number;
  color: string;
}

/**
 * Runs INSIDE the page (via `page.evaluate`): the WCAG ratio of a field's
 * `::placeholder` colour against its real composited background. A
 * placeholder is not a text node, so `collectContrastFailures` never samples
 * it; the employee chat's next-prompt ghost text is one. Same
 * method as above: the canvas colour parser, ancestors alpha-composited onto
 * opaque white.
 */
export function placeholderContrast(selector: string): PlaceholderContrast | null {
  const field = document.querySelector(selector) as HTMLInputElement | HTMLTextAreaElement | null;
  if (!field) return null;
  const canvas = document.createElement("canvas");
  canvas.width = 1;
  canvas.height = 1;
  const ctx = canvas.getContext("2d", { willReadFrequently: true });
  if (!ctx) return null;
  const resolve = (css: string) => {
    ctx.clearRect(0, 0, 1, 1);
    ctx.fillStyle = css;
    ctx.fillRect(0, 0, 1, 1);
    const [r, g, b, a] = ctx.getImageData(0, 0, 1, 1).data;
    return { r, g, b, a: a / 255 };
  };
  const luminance = (c: { r: number; g: number; b: number }) => {
    const [r, g, b] = [c.r, c.g, c.b].map((v) => {
      const n = v / 255;
      return n <= 0.03928 ? n / 12.92 : ((n + 0.055) / 1.055) ** 2.4;
    });
    return 0.2126 * r + 0.7152 * g + 0.0722 * b;
  };
  const chain: Element[] = [];
  for (let node: Element | null = field; node; node = node.parentElement) chain.push(node);
  let bg = { r: 255, g: 255, b: 255 };
  for (let i = chain.length - 1; i >= 0; i--) {
    const c = resolve(getComputedStyle(chain[i]).backgroundColor);
    if (c.a === 0) continue;
    bg = {
      r: c.r * c.a + bg.r * (1 - c.a),
      g: c.g * c.a + bg.g * (1 - c.a),
      b: c.b * c.a + bg.b * (1 - c.a),
    };
  }
  const colorCss = getComputedStyle(field, "::placeholder").color;
  const fg = resolve(colorCss);
  const l1 = luminance(fg);
  const l2 = luminance(bg);
  const ratio = (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05);
  return { text: field.placeholder, ratio: Math.round(ratio * 100) / 100, color: colorCss };
}
