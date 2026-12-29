import { colors } from "@collhive/brand/colors";
import { describe, expect, it } from "vitest";
import manifest from "./manifest";

describe("Studio's web app manifest", () => {
  it("is CollHive Studio, opens at /admin, and scopes the whole origin", () => {
    expect(manifest()).toMatchObject({
      id: "/admin",
      name: "CollHive Studio",
      short_name: "Studio",
      start_url: "/admin",
      // The OIDC return, /auth/callback, is outside /admin: a narrower scope would leave the app.
      scope: "/",
      display: "standalone",
    });
  });

  it("takes its colours from the brand tokens", () => {
    const m = manifest();
    expect(m.theme_color).toBe(colors.ink);
    expect(m.background_color).toBe(colors.ink);
  });

  it("has an any icon at 192 and 512 and a maskable one", () => {
    const icons = manifest().icons ?? [];
    expect(icons.map((i) => `${i.sizes}:${i.purpose}`)).toEqual([
      "192x192:any",
      "512x512:any",
      "512x512:maskable",
    ]);
  });
});
