import { describe, expect, it } from "vitest";
import { metadata, viewport } from "./layout";

describe("Studio's root layout as an installable app", () => {
  it("keeps its title and adds the icons and the Apple home-screen tags", () => {
    expect(metadata.title).toBe("CollHive Studio");
    expect(metadata.appleWebApp).toEqual({
      capable: true,
      title: "Studio",
      statusBarStyle: "default",
    });
    expect(metadata.other).toMatchObject({ "apple-mobile-web-app-capable": "yes" });
    expect(JSON.stringify(metadata.icons)).toContain("/icons/apple-touch-icon.png");
  });

  it("covers the notch and sets the bar colour for light and dark", () => {
    expect(viewport.viewportFit).toBe("cover");
    expect(viewport.themeColor).toHaveLength(2);
  });
});
