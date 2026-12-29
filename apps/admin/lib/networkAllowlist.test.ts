import { describe, expect, it } from "vitest";
import {
  canonicalSites,
  checkSiteEntry,
  ENVIRONMENT_MAX_SITES,
  PUBLIC_SITES_ONLY_TEXT,
} from "./networkAllowlist";

describe("checkSiteEntry", () => {
  it("accepts a host name and a one-level wildcard, in canonical form", () => {
    expect(checkSiteEntry("  Portal.Example.COM ")).toEqual({ entry: "portal.example.com" });
    expect(checkSiteEntry("*.CDN.example.com")).toEqual({ entry: "*.cdn.example.com" });
    expect(checkSiteEntry("bücher.de")).toEqual({ entry: "xn--bcher-kva.de" });
  });

  it("refuses a port, an IP address and a URL with the public-sites message", () => {
    for (const raw of [
      "example.com:443",
      "*.example.com:8080",
      "203.0.113.5",
      "0x7f.1",
      "[::1]",
      "https://example.com",
      "example.com/path",
    ]) {
      expect(checkSiteEntry(raw).error, raw).toBe(PUBLIC_SITES_ONLY_TEXT);
    }
  });

  it("refuses a blank entry, a wildcard anywhere but in front, and a bad label", () => {
    expect(checkSiteEntry("   ").error).toMatch(/Enter a host name/);
    expect(checkSiteEntry("a.*.example.com").error).toMatch(/\*\.example\.com/);
    expect(checkSiteEntry("*.").error).toMatch(/\*\.example\.com/);
    expect(checkSiteEntry("-bad.example.com").error).toMatch(/Not a valid host name/);
    expect(checkSiteEntry("a..b").error).toMatch(/Not a valid host name/);
  });

  it("drops a repeat when it writes the stored form", () => {
    expect(canonicalSites(["A.example.com", "a.example.com", "bad:1", "*.b.example.com"])).toEqual([
      "a.example.com",
      "*.b.example.com",
    ]);
    expect(ENVIRONMENT_MAX_SITES).toBe(64);
  });
});
