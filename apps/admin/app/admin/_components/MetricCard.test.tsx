/**
 * Tests for MetricCard — value/label rendering and the optional delta
 * pill (good/bad colouring via the shared --pill-wash-* tokens).
 */
import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { MetricCard } from "./MetricCard";

describe("MetricCard", () => {
  it("renders the value and label", () => {
    render(<MetricCard value={212} label="Users" />);
    expect(screen.getByText("212")).toBeInTheDocument();
    expect(screen.getByText("Users")).toBeInTheDocument();
  });

  it("omits the delta pill when none is given", () => {
    render(<MetricCard value={212} label="Users" />);
    expect(screen.queryByText(/this week/)).not.toBeInTheDocument();
  });

  it("renders a good delta in the success wash token", () => {
    render(
      <MetricCard value={212} label="Users" delta={{ direction: "good", label: "+8 this week" }} />
    );
    const pill = screen.getByText("+8 this week");
    expect(pill.style.color).toBe("var(--color-success)");
    expect(pill.style.background).toBe("var(--pill-wash-success)");
  });

  it("renders a bad delta in the error wash token", () => {
    render(
      <MetricCard value={212} label="Users" delta={{ direction: "bad", label: "-3 this week" }} />
    );
    const pill = screen.getByText("-3 this week");
    expect(pill.style.color).toBe("var(--color-error-on-elevated)");
    expect(pill.style.background).toBe("var(--pill-wash-error)");
  });
});
