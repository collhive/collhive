import { readFileSync } from "node:fs";
import { join } from "node:path";
import { describe, expect, it } from "vitest";

const css = readFileSync(join(__dirname, "globals.css"), "utf-8");
const rule = (selector: string) =>
  [...css.matchAll(new RegExp(`${selector.replace(".", "\\.")}\\s*\\{([^}]*)\\}`, "g"))]
    .map((m) => m[1])
    .join("\n");

describe("Studio's safe-area padding on a landscape phone", () => {
  it("applies the right inset once: on the assistant panel, not also on the frame", () => {
    expect(rule(".admin-frame")).not.toMatch(/safe-area-inset-right/);
    expect(rule(".admin-agent-panel")).toMatch(/padding-right:\s*env\(safe-area-inset-right\)/);
  });

  it("keeps the frame's top, bottom and left insets", () => {
    const frame = rule(".admin-frame");
    for (const side of ["top", "bottom", "left"])
      expect(frame).toContain(`safe-area-inset-${side}`);
  });
});
