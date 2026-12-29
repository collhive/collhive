import { NextRequest } from "next/server";
import { describe, expect, it } from "vitest";

import { config, proxy } from "./proxy";

/**
 * proxy.ts (this app's middleware) only checks *presence* of the session
 * cookie to decide whether to redirect to /login; the real validation
 * happens server-side (see backend/auth/session.py). One cookie name only:
 * The old alias was dropped.
 */
describe("proxy — session cookie", () => {
  function requestWithCookies(cookies: Record<string, string>): NextRequest {
    const req = new NextRequest(new URL("https://chat.example.com/"));
    for (const [name, value] of Object.entries(cookies)) {
      req.cookies.set(name, value);
    }
    return req;
  }

  it("passes through when the session cookie is present", () => {
    const res = proxy(requestWithCookies({ collhive_web_session: "token-value" }));
    expect(res.status).not.toBe(307);
    expect(res.headers.get("location")).toBeNull();
  });

  it("redirects to /login when the session cookie is absent", () => {
    const res = proxy(requestWithCookies({}));
    const location = res.headers.get("location");
    expect(location).not.toBeNull();
    expect(new URL(location as string).pathname).toBe("/login");
  });

  it("redirects to /login when only some other cookie is present", () => {
    const res = proxy(requestWithCookies({ unrelated: "x" }));
    expect(res.headers.get("location")).not.toBeNull();
  });
});

describe("proxy — matcher", () => {
  // Next treats this pattern as a regular expression over the request path.
  const pattern = new RegExp(`^${config.matcher[0]}$`);

  it.each([
    "/manifest.webmanifest",
    "/sw.js",
    "/offline.html",
    "/icons/icon-192.png",
    "/icons/apple-touch-icon.png",
    "/login",
  ])("lets %s through without a session", (path) => {
    expect(pattern.test(path)).toBe(false);
  });

  it.each(["/", "/api/conversations", "/some/page", "/sw.json"])("still guards %s", (path) => {
    expect(pattern.test(path)).toBe(true);
  });
});
