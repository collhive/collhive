/**
 * The web chat's settings menu opens with the "Theme" group
 * — wired end to end through the REAL ChatClient -> webAdapter
 * (`getThemeStorageKey`) -> chat-ui ChatScreen -> SettingsMenu ->
 * ThemeMenuGroup path; only fetch, the WebSocket and `matchMedia` (absent in
 * jsdom) are faked. A choice lands under `collhive_web_theme`, the same key the
 * root layout's bootstrap script reads (layout.test.tsx), so it survives a
 * reload.
 */
import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import ChatClient from "./ChatClient";

class FakeWebSocket {
  static lastInstance: FakeWebSocket | null = null;
  onopen: ((event: Event) => void) | null = null;
  onerror: ((event: Event) => void) | null = null;
  onclose: ((event: CloseEvent) => void) | null = null;
  onmessage: ((event: MessageEvent) => void) | null = null;
  readonly url: string;
  constructor(url: string) {
    this.url = url;
    FakeWebSocket.lastInstance = this;
  }
  send(_data: string) {}
  close() {}
  triggerOpen() {
    this.onopen?.(new Event("open"));
  }
}

function json(data: unknown, status = 200) {
  return Promise.resolve(new Response(JSON.stringify(data), { status }));
}

let originalWebSocket: typeof WebSocket;

beforeEach(() => {
  originalWebSocket = globalThis.WebSocket;
  // biome-ignore lint/suspicious/noExplicitAny: replacing global for tests
  (globalThis as any).WebSocket = FakeWebSocket;
  FakeWebSocket.lastInstance = null;
  vi.stubGlobal(
    "fetch",
    vi.fn((input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes("/api/tenant/config"))
        return json({
          detailed_view_mode: "default_off",
          app_display_name: "CollHive",
          welcome_message: null,
          support_email: null,
        });
      if (url.includes("/api/auth/web/me"))
        return json({ id: "u1", email: "u@test.com", display_name: "Test", role: "user" });
      if (url.includes("/api/conversations") || url.includes("/api/personas")) return json([]);
      return json({ detail: "not found" }, 404);
    })
  );
  vi.stubGlobal(
    "matchMedia",
    vi.fn(() => ({ matches: false, addEventListener: vi.fn(), removeEventListener: vi.fn() }))
  );
  window.HTMLElement.prototype.scrollIntoView = vi.fn();
  localStorage.clear();
  document.documentElement.removeAttribute("data-theme");
});

afterEach(() => {
  globalThis.WebSocket = originalWebSocket;
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

async function openSettingsMenu(user: ReturnType<typeof userEvent.setup>) {
  await waitFor(() => expect(FakeWebSocket.lastInstance).not.toBeNull());
  await act(async () => {
    FakeWebSocket.lastInstance?.triggerOpen();
  });
  await waitFor(() => expect(screen.getByRole("button", { name: /test/i })).toBeTruthy());
  await user.click(screen.getByRole("button", { name: /test/i }));
  return screen.findByRole("menu", { name: "Settings" });
}

describe("web chat settings menu — Theme group", () => {
  it("opens with System / Dark / Light first (System checked when nothing is stored), then the items", async () => {
    const user = userEvent.setup();
    render(<ChatClient />);
    const menu = await openSettingsMenu(user);
    const group = within(menu).getByRole("group", { name: "Theme" });
    const radios = within(group).getAllByRole("menuitemradio");
    expect(radios.map((r) => r.getAttribute("aria-label"))).toEqual(["System", "Dark", "Light"]);
    expect(radios.map((r) => r.getAttribute("aria-checked"))).toEqual(["true", "false", "false"]);
    expect(
      within(menu)
        .getAllByRole("menuitem")
        .map((el) => el.textContent)
    ).toEqual(["Tokens", "Tools I'm not asked about", "Notifications", "Automations", "Sign out"]);
  });

  it("choosing Light applies it and stores it under collhive_web_theme, never the admin's key", async () => {
    const user = userEvent.setup();
    render(<ChatClient />);
    const menu = await openSettingsMenu(user);
    await user.click(within(menu).getByRole("menuitemradio", { name: "Light" }));
    expect(document.documentElement.getAttribute("data-theme")).toBe("light");
    expect(localStorage.getItem("collhive_web_theme")).toBe("light");
    expect(localStorage.getItem("collhive_admin_theme")).toBeNull();
  });
});
