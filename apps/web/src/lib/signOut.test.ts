import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { signOut } from "./signOut";

const fetchStub = vi.hoisted(() => vi.fn());
let hrefs: string[];
let cacheNames: Set<string>;

beforeEach(() => {
  hrefs = [];
  cacheNames = new Set(["collhive-app-abc", "collhive-app-old"]);
  vi.stubGlobal("fetch", fetchStub);
  fetchStub.mockReset();
  vi.stubGlobal("caches", {
    keys: async () => [...cacheNames],
    delete: async (n: string) => cacheNames.delete(n),
  });
  const fake = {} as Location;
  Object.defineProperty(fake, "href", { set: (v: string) => hrefs.push(v), get: () => "" });
  vi.stubGlobal("location", fake);
});
afterEach(() => vi.unstubAllGlobals());

describe("signOut", () => {
  it("deletes every cache, ends the session, and lands on /signed-out", async () => {
    fetchStub.mockResolvedValue(new Response(JSON.stringify({ idp_logout_url: null })));
    await signOut();
    expect(cacheNames.size).toBe(0);
    expect(fetchStub).toHaveBeenCalledWith(
      "/api/auth/web/logout",
      expect.objectContaining({ method: "POST", credentials: "include" })
    );
    expect(hrefs).toEqual(["/signed-out"]);
  });

  it("follows the identity provider's end-session URL when the backend names one", async () => {
    fetchStub.mockResolvedValue(
      new Response(JSON.stringify({ idp_logout_url: "https://idp.example.org/logout" }))
    );
    await signOut();
    expect(cacheNames.size).toBe(0);
    expect(hrefs).toEqual(["https://idp.example.org/logout"]);
  });

  it("still clears the caches and leaves when the server cannot be reached", async () => {
    fetchStub.mockRejectedValue(new Error("offline"));
    await signOut();
    expect(cacheNames.size).toBe(0);
    expect(hrefs).toEqual(["/signed-out"]);
  });
});
