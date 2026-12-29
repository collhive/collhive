/**
 * The root layout ships the theme bootstrap script: in
 * <head>, bound to the web chat's own key, and — run as the browser runs it —
 * it applies a stored choice or, with nothing stored, the decided default
 * "system". Mocks only the loadBranding seam (as login/page.test.tsx does);
 * the layout renders for real through react-dom/server.
 */
import { renderToStaticMarkup } from "react-dom/server";
import { beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("../lib/branding", () => ({
  loadBranding: vi.fn(async () => ({ ok: false })),
}));

import RootLayout, { metadata, viewport } from "./layout";

async function renderLayoutHtml(): Promise<string> {
  return renderToStaticMarkup(await RootLayout({ children: <main>chat</main> }));
}

/** The inline script's source, extracted from the rendered HTML. */
function bootstrapSource(html: string): string {
  // Inside <head> (React hoists <meta>/<title> ahead of it; order within
  // <head> is immaterial — all of it runs before <body> is parsed).
  const match = html.match(/<head>[\s\S]*?<script>([\s\S]*?)<\/script>[\s\S]*?<\/head>/);
  if (!match) throw new Error(`no inline script in <head>: ${html}`);
  // renderToStaticMarkup does not escape dangerouslySetInnerHTML content.
  return match[1];
}

beforeEach(() => {
  localStorage.clear();
  document.documentElement.removeAttribute("data-theme");
});

describe("RootLayout theme bootstrap", () => {
  it("renders the bootstrap script in <head>, before <body>, keyed on collhive_web_theme", async () => {
    const html = await renderLayoutHtml();
    const source = bootstrapSource(html);
    expect(source).toContain('"collhive_web_theme"');
    expect(source).not.toContain("collhive_admin_theme");
    expect(html.indexOf("<script>")).toBeLessThan(html.indexOf("<body"));
  });

  it("with nothing stored, applies the decided default: system", async () => {
    new Function(bootstrapSource(await renderLayoutHtml()))();
    expect(document.documentElement.getAttribute("data-theme")).toBe("system");
  });

  it("a stored choice wins", async () => {
    const source = bootstrapSource(await renderLayoutHtml());
    localStorage.setItem("collhive_web_theme", "light");
    new Function(source)();
    expect(document.documentElement.getAttribute("data-theme")).toBe("light");
    localStorage.setItem("collhive_web_theme", "dark");
    new Function(source)();
    expect(document.documentElement.getAttribute("data-theme")).toBe("dark");
  });

  it("ignores the admin portal's key", async () => {
    localStorage.setItem("collhive_admin_theme", "light");
    new Function(bootstrapSource(await renderLayoutHtml()))();
    expect(document.documentElement.getAttribute("data-theme")).toBe("system");
  });
});

describe("RootLayout as an installable app", () => {
  it("names the home-screen app and sets the icons and the Apple tags", () => {
    expect(metadata.appleWebApp).toEqual({
      capable: true,
      title: "CollHive",
      statusBarStyle: "default",
    });
    expect(metadata.other).toMatchObject({ "apple-mobile-web-app-capable": "yes" });
    expect(JSON.stringify(metadata.icons)).toContain("/icons/apple-touch-icon.png");
    expect(JSON.stringify(metadata.icons)).toContain("/icons/icon-192.png");
  });

  it("covers the notch and sets the bar colour for light and dark", () => {
    expect(viewport.viewportFit).toBe("cover");
    expect(viewport.themeColor).toHaveLength(2);
  });

  it("keeps the tenant's title, and the safe-area class is on <body>", async () => {
    const html = await renderLayoutHtml();
    expect(html).toContain("<title>CollHive</title>");
    expect(html).toMatch(/<body[^>]*class="chat-safe-area"/);
    // The viewport meta now comes from the `viewport` export, not a hand-written tag.
    expect(html).not.toContain('name="viewport"');
  });
});

describe("RootLayout worker registration", () => {
  it("skips the sign-in pages", async () => {
    const tree = await RootLayout({ children: <main>chat</main> });
    const html = JSON.stringify(tree, (_k, v) => (typeof v === "function" ? undefined : v));
    expect(html).toContain('"skipPathPrefixes":["/login","/setup","/signed-out"]');
  });
});
