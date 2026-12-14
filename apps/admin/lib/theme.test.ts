/**
 * Unit tests for the theme preference helpers. jsdom
 * provides localStorage; `window.matchMedia` is NOT implemented by jsdom,
 * so tests exercising `resolveTheme`/`prefersLightMedia` install a minimal
 * stub per test.
 */
import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  applyTheme,
  DEFAULT_THEME,
  getStoredTheme,
  isTheme,
  prefersLightMedia,
  resolveTheme,
  setStoredTheme,
  THEME_STORAGE_KEY,
  THEMES,
  themeInitScript,
} from "./theme";

function stubMatchMedia(matches: boolean) {
  const mql = {
    matches,
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
  };
  vi.stubGlobal(
    "matchMedia",
    vi.fn(() => mql)
  );
  return mql;
}

beforeEach(() => {
  localStorage.clear();
  document.documentElement.removeAttribute("data-theme");
  vi.unstubAllGlobals();
});

describe("isTheme", () => {
  it("accepts exactly the three valid values", () => {
    expect(isTheme("system")).toBe(true);
    expect(isTheme("dark")).toBe(true);
    expect(isTheme("light")).toBe(true);
  });

  it("rejects anything else", () => {
    expect(isTheme("SYSTEM")).toBe(false);
    expect(isTheme("")).toBe(false);
    expect(isTheme(null)).toBe(false);
    expect(isTheme(undefined)).toBe(false);
    expect(isTheme(1)).toBe(false);
  });
});

describe("getStoredTheme / setStoredTheme", () => {
  it("defaults to system when nothing is stored", () => {
    expect(getStoredTheme()).toBe(DEFAULT_THEME);
    expect(DEFAULT_THEME).toBe("system");
  });

  it("round-trips a persisted value", () => {
    setStoredTheme("light");
    expect(localStorage.getItem(THEME_STORAGE_KEY)).toBe("light");
    expect(getStoredTheme()).toBe("light");
  });

  it("falls back to the default on a garbage stored value", () => {
    localStorage.setItem(THEME_STORAGE_KEY, "solarized");
    expect(getStoredTheme()).toBe(DEFAULT_THEME);
  });
});

describe("applyTheme", () => {
  it("writes the literal value onto <html data-theme>, including 'system'", () => {
    applyTheme("dark");
    expect(document.documentElement.getAttribute("data-theme")).toBe("dark");
    applyTheme("light");
    expect(document.documentElement.getAttribute("data-theme")).toBe("light");
    applyTheme("system");
    expect(document.documentElement.getAttribute("data-theme")).toBe("system");
  });
});

describe("resolveTheme", () => {
  it("passes dark/light through unchanged", () => {
    expect(resolveTheme("dark")).toBe("dark");
    expect(resolveTheme("light")).toBe("light");
  });

  it("resolves system to light when the OS prefers light", () => {
    stubMatchMedia(true);
    expect(resolveTheme("system")).toBe("light");
  });

  it("resolves system to dark when the OS does not prefer light", () => {
    stubMatchMedia(false);
    expect(resolveTheme("system")).toBe("dark");
  });

  it("resolves system to dark when matchMedia isn't available at all", () => {
    // No stub installed — matches real jsdom, which has no matchMedia.
    expect(prefersLightMedia()).toBeNull();
    expect(resolveTheme("system")).toBe("dark");
  });
});

describe("themeInitScript", () => {
  it("embeds the real storage key literal, not a copy that could drift", () => {
    expect(themeInitScript).toContain(JSON.stringify(THEME_STORAGE_KEY));
  });

  it("only ever writes one of the three valid theme values", () => {
    for (const value of THEMES) {
      expect(themeInitScript).toContain(`"${value}"`);
    }
  });

  it("is runnable and reproduces applyTheme's behaviour for a stored value", () => {
    localStorage.setItem(THEME_STORAGE_KEY, "light");
    // eslint-disable-next-line no-eval -- exercising the literal bootstrap
    // source itself (not a copy), the same string shipped in the HTML.
    new Function(themeInitScript)();
    expect(document.documentElement.getAttribute("data-theme")).toBe("light");
  });

  it("falls back to 'system' for a garbage/missing stored value", () => {
    localStorage.removeItem(THEME_STORAGE_KEY);
    new Function(themeInitScript)();
    expect(document.documentElement.getAttribute("data-theme")).toBe("system");
  });

  // Storage access can THROW (private-mode Safari, storage disabled by policy),
  // not just return null/garbage. Before this fix, the `catch` was empty,
  // so a throw left `data-theme` unset entirely — and since tokens.css's
  // OS-light media block only matches the LITERAL "system" value (never
  // an absent attribute), a storage-denied admin on a light-preference OS
  // rendered dark regardless of the OS. `Object.defineProperty` replaces
  // the `localStorage` ACCESSOR itself (not a method on it), so the throw
  // happens at `localStorage.getItem(k)`'s very first property read —
  // exactly what a real storage-denied browser does.
  it("sets data-theme='system' in the catch when storage access itself throws", () => {
    const original = Object.getOwnPropertyDescriptor(window, "localStorage");
    Object.defineProperty(window, "localStorage", {
      configurable: true,
      get() {
        throw new Error("storage denied");
      },
    });
    try {
      new Function(themeInitScript)();
      expect(document.documentElement.getAttribute("data-theme")).toBe("system");
    } finally {
      if (original) Object.defineProperty(window, "localStorage", original);
    }
  });
});
