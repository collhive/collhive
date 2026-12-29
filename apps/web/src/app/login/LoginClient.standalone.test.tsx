/**
 * An installed app must sign in without leaving its own window. Every sign-in path of the chat
 * (SSO, the dev-admin button, local password) navigates this window to a path on its own origin,
 * which is inside the manifest's scope, and none opens a new window. The one outside hop, the
 * identity provider, is a redirect the backend makes and the provider's own page returns from.
 */
import { appManifest } from "@collhive/brand/pwa";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import LoginClient from "./LoginClient";

const fetchStub = vi.hoisted(() => vi.fn());

const ORIGIN = "https://chat.example.com";
let navigations: string[];
let openSpy: ReturnType<typeof vi.fn>;

beforeEach(() => {
  navigations = [];
  openSpy = vi.fn();
  vi.stubGlobal("open", openSpy);
  const fake = { origin: ORIGIN } as Location;
  Object.defineProperty(fake, "href", {
    set: (v: string) => navigations.push(v),
    get: () => `${ORIGIN}/login`,
  });
  vi.stubGlobal("location", fake);
  vi.stubGlobal("fetch", fetchStub);
  fetchStub.mockReset();
  fetchStub.mockResolvedValue(new Response("{}", { status: 200 }));
});

afterEach(() => vi.unstubAllGlobals());

function renderLogin(authSources: "both" | "local" = "both") {
  render(
    <LoginClient
      appDisplayName="Acme"
      devEnabled={true}
      error={null}
      authSources={authSources}
      oidcConfigured={true}
    />
  );
}

function expectInsideTheApp(target: string) {
  const url = new URL(target, ORIGIN);
  expect(url.origin).toBe(ORIGIN);
  expect(url.pathname.startsWith(appManifest("chat").scope)).toBe(true);
}

describe("sign-in in an installed app", () => {
  it("SSO and the dev-admin button navigate this window to a same-origin path", async () => {
    renderLogin();
    await userEvent.click(screen.getByRole("button", { name: "Sign in with SSO" }));
    await userEvent.click(screen.getByRole("button", { name: /dev admin/i }));
    expect(navigations).toEqual(["/api/auth/web/login", "/api/auth/web/dev-login"]);
    for (const target of navigations) expectInsideTheApp(target);
    expect(openSpy).not.toHaveBeenCalled();
  });

  it("local sign-in lands back on the app's start page", async () => {
    renderLogin("local");
    await userEvent.type(screen.getByLabelText("Email"), "a@example.com");
    await userEvent.type(screen.getByLabelText("Password"), "correct horse battery");
    await userEvent.click(screen.getByRole("button", { name: "Sign in" }));
    await vi.waitFor(() => expect(navigations).toEqual(["/"]));
    expectInsideTheApp(navigations[0]);
    expect(new URL(navigations[0], ORIGIN).pathname).toBe(appManifest("chat").start_url);
    expect(openSpy).not.toHaveBeenCalled();
  });
});
