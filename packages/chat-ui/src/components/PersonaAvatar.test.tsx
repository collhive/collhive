import { render } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import PersonaAvatar from "./PersonaAvatar";

// Decision 2026-10-08: every persona avatar is the ONE accent
// colour — square, accent wash, initials in --color-accent-text. The old
// five-colour name-hash rotation (incl. the non-token --color-debug) is gone.
describe("PersonaAvatar (single accent colour)", () => {
  function avatarFor(name: string) {
    const { container } = render(<PersonaAvatar name={name} />);
    return container.firstElementChild as HTMLElement;
  }

  it("paints every persona the same, whatever its name hashes to", () => {
    const names = ["Sales Assistant", "Finance", "Studio", "Analyst", "Zed", "CollHive Ops"];
    const looks = names.map((n) => {
      const el = avatarFor(n);
      return { background: el.style.background, color: el.style.color };
    });
    for (const look of looks) expect(look).toEqual(looks[0]);
    expect(looks[0].color).toBe("var(--color-accent-text)");
    expect(looks[0].background).toContain("--color-warm-authority");
  });

  it("never reaches for the retired palette tokens", () => {
    const el = avatarFor("Sales Assistant");
    const css = el.getAttribute("style") ?? "";
    for (const retired of [
      "--color-debug",
      "--color-info",
      "--color-success",
      "--color-attention",
    ]) {
      expect(css).not.toContain(retired);
    }
  });

  it("is square, with two initials", () => {
    const el = avatarFor("Sales Assistant");
    expect(el.textContent).toBe("SA");
    expect(el.style.borderRadius).toBe("");
  });

  it("keeps an uploaded icon square too", () => {
    const { container } = render(<PersonaAvatar name="Finance" iconUrl="https://x.test/i.png" />);
    const img = container.querySelector("img") as HTMLImageElement;
    expect(img.style.borderRadius).toBe("");
  });

  it("dims an unavailable persona", () => {
    const { container } = render(<PersonaAvatar name="Finance" dim />);
    expect((container.firstElementChild as HTMLElement).style.opacity).toBe("0.4");
  });
});
