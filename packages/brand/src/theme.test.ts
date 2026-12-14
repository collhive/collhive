// @vitest-environment jsdom
/**
 * Unit tests for the shared theme preference logic (moved
 * here from apps/admin/lib/theme.ts, which keeps its own tests unchanged as
 * a consumer). jsdom provides localStorage; `window.matchMedia` is NOT
 * implemented by jsdom, so OS-preference tests install a minimal stub.
 */
import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  applyTheme,
  buildThemeInitScript,
  createThemeStore,
  DEFAULT_THEME,
  isTheme,
  resolveTheme,
  THEME_OPTIONS,
  THEMES,
} from "./theme";

function stubMatchMedia(matches: boolean) {
  vi.stubGlobal(
    "matchMedia",
    vi.fn(() => ({ matches, addEventListener: vi.fn(), removeEventListener: vi.fn() }))
  );
}

/** Runs an init script exactly as the browser does: the literal source. */
function runInitScript(source: string) {
  new Function(source)();
  return document.documentElement.getAttribute("data-theme");
}

function denyStorage<T>(fn: () => T): T {
  const original = Object.getOwnPropertyDescriptor(window, "localStorage");
  Object.defineProperty(window, "localStorage", {
    configurable: true,
    get() {
      throw new Error("storage denied");
    },
  });
  try {
    return fn();
  } finally {
    if (original) Object.defineProperty(window, "localStorage", original);
  }
}

beforeEach(() => {
  localStorage.clear();
  document.documentElement.removeAttribute("data-theme");
  vi.unstubAllGlobals();
});

describe("constants", () => {
  it("defaults to system (decision 2026-10-08)", () => {
    expect(DEFAULT_THEME).toBe("system");
  });

  it("offers System / Dark / Light in that order", () => {
    expect(THEME_OPTIONS.map((o) => [o.value, o.label])).toEqual([
      ["system", "System"],
      ["dark", "Dark"],
      ["light", "Light"],
    ]);
    expect(THEME_OPTIONS.map((o) => o.value)).toEqual(THEMES);
  });

  it("isTheme accepts exactly the three values", () => {
    for (const t of THEMES) expect(isTheme(t)).toBe(true);
    for (const v of ["SYSTEM", "", null, undefined, 1]) expect(isTheme(v)).toBe(false);
  });
});

describe("createThemeStore", () => {
  it("returns the default when nothing is stored", () => {
    expect(createThemeStore("k_test").getStoredTheme()).toBe("system");
  });

  it("a stored choice wins over the default", () => {
    const store = createThemeStore("k_test");
    store.setStoredTheme("dark");
    expect(localStorage.getItem("k_test")).toBe("dark");
    expect(store.getStoredTheme()).toBe("dark");
    store.setStoredTheme("light");
    expect(store.getStoredTheme()).toBe("light");
  });

  it("is parameterised by its key — two surfaces never share a preference", () => {
    const admin = createThemeStore("collhive_admin_theme");
    const web = createThemeStore("collhive_web_theme");
    admin.setStoredTheme("light");
    expect(web.getStoredTheme()).toBe("system");
    web.setStoredTheme("dark");
    expect(admin.getStoredTheme()).toBe("light");
    expect(localStorage.getItem("collhive_web_theme")).toBe("dark");
    expect(web.storageKey).toBe("collhive_web_theme");
  });

  it("falls back to the default on a garbage stored value", () => {
    localStorage.setItem("k_test", "solarized");
    expect(createThemeStore("k_test").getStoredTheme()).toBe("system");
  });

  it("falls back to the default, and does not throw, when storage itself throws", () => {
    const store = createThemeStore("k_test");
    denyStorage(() => {
      expect(store.getStoredTheme()).toBe("system");
      expect(() => store.setStoredTheme("light")).not.toThrow();
    });
  });

  it("exposes the init script built for its own key", () => {
    expect(createThemeStore("k_test").initScript).toBe(buildThemeInitScript("k_test"));
  });
});

describe("applyTheme / resolveTheme", () => {
  it("writes the literal value onto <html data-theme>, including 'system'", () => {
    for (const t of THEMES) {
      applyTheme(t);
      expect(document.documentElement.getAttribute("data-theme")).toBe(t);
    }
  });

  it("resolves system against the OS preference and passes dark/light through", () => {
    expect(resolveTheme("dark")).toBe("dark");
    expect(resolveTheme("light")).toBe("light");
    expect(resolveTheme("system")).toBe("dark"); // jsdom: no matchMedia at all
    stubMatchMedia(true);
    expect(resolveTheme("system")).toBe("light");
    stubMatchMedia(false);
    expect(resolveTheme("system")).toBe("dark");
  });
});

describe("buildThemeInitScript", () => {
  it("is byte-identical, for the admin's key, to the script the admin shipped before the helper moved here", () => {
    expect(buildThemeInitScript("collhive_admin_theme")).toBe(
      '(function(){try{var k="collhive_admin_theme";var v=localStorage.getItem(k);if(v!=="dark"&&v!=="light"&&v!=="system"){v="system"}document.documentElement.setAttribute("data-theme",v)}catch(e){document.documentElement.setAttribute("data-theme","system")}})();'
    );
  });

  it("embeds the given key as a JSON literal", () => {
    expect(buildThemeInitScript("collhive_web_theme")).toContain('"collhive_web_theme"');
    expect(buildThemeInitScript('we"ird')).toContain(JSON.stringify('we"ird'));
  });

  it("applies a stored choice from its own key only", () => {
    localStorage.setItem("collhive_web_theme", "light");
    localStorage.setItem("collhive_admin_theme", "dark");
    expect(runInitScript(buildThemeInitScript("collhive_web_theme"))).toBe("light");
    expect(runInitScript(buildThemeInitScript("collhive_admin_theme"))).toBe("dark");
  });

  it("writes the default ('system') when nothing or garbage is stored", () => {
    expect(runInitScript(buildThemeInitScript("collhive_web_theme"))).toBe(DEFAULT_THEME);
    localStorage.setItem("collhive_web_theme", "solarized");
    expect(runInitScript(buildThemeInitScript("collhive_web_theme"))).toBe("system");
  });

  it("writes 'system' in the catch when storage access itself throws", () => {
    const source = buildThemeInitScript("collhive_web_theme");
    expect(denyStorage(() => runInitScript(source))).toBe("system");
  });
});
