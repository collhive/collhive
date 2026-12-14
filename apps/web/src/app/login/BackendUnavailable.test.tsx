import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import BackendUnavailable from "./BackendUnavailable";

// The Retry link sits on the gold fill. Its text must read the on-accent ink
// token (dark ink in dark, white in light); a bare `#fff`/ink hex would drop
// below AA in one theme. The e2e page only renders this screen when
// E2E_UNAVAILABLE_URL is set, so this is the always-on guard.
describe("BackendUnavailable", () => {
  it("paints the Retry link with the on-accent ink over the accent fill", () => {
    render(<BackendUnavailable />);
    const retry = screen.getByRole("link", { name: "Retry" });
    expect(retry.getAttribute("href")).toBe("/login");
    expect(retry.style.color).toBe("var(--color-on-accent)");
    expect(retry.style.background).toContain("var(--color-warm-authority)");
  });
});
