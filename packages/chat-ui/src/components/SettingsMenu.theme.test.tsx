/**
 * Sociable tests for the settings menu's Theme group — the
 * real SettingsMenu -> ThemeMenuGroup -> useThemePreference ->
 * @collhive/brand/theme store chain, real localStorage and <html data-theme>;
 * only `window.matchMedia` (not implemented by jsdom) is stubbed.
 */
import { createThemeStore } from "@collhive/brand/theme";
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { SettingsMenuItem } from "./SettingsMenu";
import SettingsMenu from "./SettingsMenu";

const KEY = "collhive_web_theme";

function renderMenu({ withTheme = true, onClose = vi.fn() } = {}) {
  const items: SettingsMenuItem[] = [
    { id: "tokens", label: "Tokens", onClick: vi.fn() },
    { id: "automations", label: "Automations", onClick: vi.fn() },
    { id: "sign-out", label: "Sign out", onClick: vi.fn() },
  ];
  const anchor = document.createElement("button");
  document.body.appendChild(anchor);
  const anchorRef = { current: anchor as HTMLElement | null };
  const store = createThemeStore(KEY);
  const utils = render(
    <SettingsMenu
      items={items}
      onClose={onClose}
      anchorRef={anchorRef}
      theme={withTheme ? store : undefined}
    />
  );
  return { ...utils, items, anchor, onClose };
}

beforeEach(() => {
  localStorage.clear();
  document.documentElement.removeAttribute("data-theme");
  document.body.innerHTML = "";
  vi.stubGlobal(
    "matchMedia",
    vi.fn(() => ({ matches: false, addEventListener: vi.fn(), removeEventListener: vi.fn() }))
  );
});

describe("SettingsMenu — Theme group", () => {
  it("renders a Theme group first — System / Dark / Light, System checked by default — then a separator, then the items", () => {
    renderMenu();
    const menu = screen.getByRole("menu", { name: "Settings" });
    const group = within(menu).getByRole("group", { name: "Theme" });
    const radios = within(group).getAllByRole("menuitemradio");
    expect(radios.map((r) => r.getAttribute("aria-label"))).toEqual(["System", "Dark", "Light"]);
    expect(radios.map((r) => r.getAttribute("aria-checked"))).toEqual(["true", "false", "false"]);
    // Order in the menu: the three theme options, the separator, the items.
    const order = Array.from(
      menu.querySelectorAll('[role="menuitemradio"], hr, [role="separator"], [role="menuitem"]')
    ).map(
      (el) =>
        el.getAttribute("aria-label") ??
        (el.tagName === "HR" ? "separator" : el.getAttribute("role"))
    );
    expect(order).toEqual([
      "System",
      "Dark",
      "Light",
      "separator",
      "menuitem",
      "menuitem",
      "menuitem",
    ]);
    expect(
      within(menu)
        .getAllByRole("menuitem")
        .map((el) => el.textContent)
    ).toEqual(["Tokens", "Automations", "Sign out"]);
  });

  it("reflects a stored choice", () => {
    localStorage.setItem(KEY, "light");
    renderMenu();
    expect(screen.getByRole("menuitemradio", { name: "Light" })).toHaveAttribute(
      "aria-checked",
      "true"
    );
    expect(screen.getByRole("menuitemradio", { name: "System" })).toHaveAttribute(
      "aria-checked",
      "false"
    );
  });

  it("picking an option applies it to <html>, persists it under the store's key, and keeps the menu open", async () => {
    const user = userEvent.setup();
    const { onClose } = renderMenu();
    await user.click(screen.getByRole("menuitemradio", { name: "Light" }));
    expect(document.documentElement.getAttribute("data-theme")).toBe("light");
    expect(localStorage.getItem(KEY)).toBe("light");
    expect(screen.getByRole("menuitemradio", { name: "Light" })).toHaveAttribute(
      "aria-checked",
      "true"
    );
    expect(onClose).not.toHaveBeenCalled();

    await user.click(screen.getByRole("menuitemradio", { name: "Dark" }));
    expect(document.documentElement.getAttribute("data-theme")).toBe("dark");
    expect(localStorage.getItem(KEY)).toBe("dark");
  });

  it("the choice persists across a reopen", async () => {
    const user = userEvent.setup();
    const first = renderMenu();
    await user.click(screen.getByRole("menuitemradio", { name: "Dark" }));
    first.unmount();
    renderMenu();
    expect(screen.getByRole("menuitemradio", { name: "Dark" })).toHaveAttribute(
      "aria-checked",
      "true"
    );
  });

  it("without a theme store there is no Theme group at all (Electron, which has no theme switch)", () => {
    renderMenu({ withTheme: false });
    expect(screen.queryByRole("group", { name: "Theme" })).toBeNull();
    expect(screen.queryAllByRole("menuitemradio")).toHaveLength(0);
    expect(screen.queryByRole("separator")).toBeNull();
    expect(screen.getAllByRole("menuitem")).toHaveLength(3);
  });
});

describe("SettingsMenu — keyboard", () => {
  it("opening focuses the first item; ArrowDown/ArrowUp move through theme options then items, wrapping", async () => {
    const user = userEvent.setup();
    renderMenu();
    const name = () =>
      (document.activeElement as HTMLElement).getAttribute("aria-label") ??
      document.activeElement?.textContent;
    expect(name()).toBe("System");
    await user.keyboard("{ArrowDown}");
    expect(name()).toBe("Dark");
    await user.keyboard("{ArrowDown}{ArrowDown}");
    expect(name()).toBe("Tokens");
    await user.keyboard("{ArrowDown}{ArrowDown}");
    expect(name()).toBe("Sign out");
    await user.keyboard("{ArrowDown}");
    expect(name()).toBe("System");
    await user.keyboard("{ArrowUp}");
    expect(name()).toBe("Sign out");
    await user.keyboard("{Home}");
    expect(name()).toBe("System");
    await user.keyboard("{End}");
    expect(name()).toBe("Sign out");
  });

  it("Enter and Space select a theme option from the keyboard", async () => {
    const user = userEvent.setup();
    renderMenu();
    await user.keyboard("{ArrowDown}{ArrowDown}{Enter}");
    expect(document.documentElement.getAttribute("data-theme")).toBe("light");
    await user.keyboard("{ArrowUp}[Space]");
    expect(document.documentElement.getAttribute("data-theme")).toBe("dark");
    expect(localStorage.getItem(KEY)).toBe("dark");
  });

  it("arrow keys still work with no Theme group", async () => {
    const user = userEvent.setup();
    renderMenu({ withTheme: false });
    expect(document.activeElement?.textContent).toBe("Tokens");
    await user.keyboard("{ArrowDown}");
    expect(document.activeElement?.textContent).toBe("Automations");
    await user.keyboard("{ArrowUp}{ArrowUp}");
    expect(document.activeElement?.textContent).toBe("Sign out");
  });

  it("Escape closes the menu and returns focus to the anchor", async () => {
    const user = userEvent.setup();
    const { onClose, anchor } = renderMenu();
    await user.keyboard("{Escape}");
    expect(onClose).toHaveBeenCalled();
    expect(document.activeElement).toBe(anchor);
  });
});
