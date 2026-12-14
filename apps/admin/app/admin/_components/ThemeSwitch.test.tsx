/**
 * Sociable tests for ThemeSwitch — real useTheme hook, real
 * localStorage/DOM; only `window.matchMedia` (not implemented by jsdom) is
 * stubbed.
 */
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { THEME_STORAGE_KEY } from "@/lib/theme";
import { ThemeSwitch } from "./ThemeSwitch";

beforeEach(() => {
  localStorage.clear();
  document.documentElement.removeAttribute("data-theme");
  vi.stubGlobal(
    "matchMedia",
    vi.fn(() => ({
      matches: false,
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
    }))
  );
});

describe("ThemeSwitch", () => {
  it("renders System / Dark / Light with System pressed by default", () => {
    render(<ThemeSwitch collapsed={false} />);
    expect(screen.getByRole("button", { name: "System" })).toHaveAttribute("aria-pressed", "true");
    expect(screen.getByRole("button", { name: "Dark" })).toHaveAttribute("aria-pressed", "false");
    expect(screen.getByRole("button", { name: "Light" })).toHaveAttribute("aria-pressed", "false");
  });

  it("carries the documented data-agent-id on the group and each option", () => {
    render(<ThemeSwitch collapsed={false} />);
    expect(document.querySelector('[data-agent-id="theme-switch"]')).toBeInTheDocument();
    expect(document.querySelector('[data-agent-id="theme-switch-system"]')).toBeInTheDocument();
    expect(document.querySelector('[data-agent-id="theme-switch-dark"]')).toBeInTheDocument();
    expect(document.querySelector('[data-agent-id="theme-switch-light"]')).toBeInTheDocument();
  });

  it("renders nothing when the sidebar is collapsed", () => {
    render(<ThemeSwitch collapsed={true} />);
    expect(document.querySelector('[data-agent-id="theme-switch"]')).not.toBeInTheDocument();
  });

  it("clicking Light persists the choice and applies data-theme immediately", async () => {
    const user = userEvent.setup();
    render(<ThemeSwitch collapsed={false} />);

    await user.click(screen.getByRole("button", { name: "Light" }));

    expect(localStorage.getItem(THEME_STORAGE_KEY)).toBe("light");
    expect(document.documentElement.getAttribute("data-theme")).toBe("light");
    expect(screen.getByRole("button", { name: "Light" })).toHaveAttribute("aria-pressed", "true");
    expect(screen.getByRole("button", { name: "System" })).toHaveAttribute("aria-pressed", "false");
  });

  it("clicking Dark then System round-trips correctly", async () => {
    const user = userEvent.setup();
    render(<ThemeSwitch collapsed={false} />);

    await user.click(screen.getByRole("button", { name: "Dark" }));
    expect(document.documentElement.getAttribute("data-theme")).toBe("dark");

    await user.click(screen.getByRole("button", { name: "System" }));
    expect(document.documentElement.getAttribute("data-theme")).toBe("system");
    expect(localStorage.getItem(THEME_STORAGE_KEY)).toBe("system");
  });

  it("the active option's foreground is the accent-TEXT token, never the accent FILL", () => {
    // --color-warm-authority is the accent FILL (backgrounds/washes); using
    // it as literal foreground text/icon colour is exactly the substitution
    // corrected everywhere else. The two tokens
    // are byte-identical in dark (so this alone wouldn't have caught the
    // bug) but diverge in light — --color-accent-text is the one that
    // stays >=4.5:1 on a light --color-chrome sidebar.
    render(<ThemeSwitch collapsed={false} />);
    const active = screen.getByRole("button", { name: "System" });
    expect(active.style.color).toBe("var(--color-accent-text)");
    expect(active.style.color).not.toBe("var(--color-warm-authority)");
  });
});
