/**
 * Tests for PersonaIndicator — renders the persona name and optional icon.
 */
import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import PersonaIndicator from "./PersonaIndicator";

describe("PersonaIndicator", () => {
  it("renders nothing when persona is null", () => {
    const { container } = render(<PersonaIndicator persona={null} />);
    expect(container).toBeEmptyDOMElement();
  });

  it("renders the persona name", () => {
    render(
      <PersonaIndicator
        persona={{ name: "Calendar Assistant", iconUrl: null, description: null }}
      />
    );
    expect(screen.getByText("Calendar Assistant")).toBeInTheDocument();
  });

  it("renders an img when iconUrl is provided", () => {
    const { container } = render(
      <PersonaIndicator
        persona={{
          name: "HR Bot",
          iconUrl: "https://example.com/bot.png",
          description: "HR helper",
        }}
      />
    );
    // img has alt="" so its ARIA role is "presentation" — query by element type instead.
    const img = container.querySelector("img");
    expect(img).not.toBeNull();
    expect(img).toHaveAttribute("src", "https://example.com/bot.png");
  });

  it("renders the fallback glyph when iconUrl is null", () => {
    const { container } = render(
      <PersonaIndicator persona={{ name: "Support Bot", iconUrl: null, description: null }} />
    );
    // No img element; the fallback Sparkles icon is rendered.
    expect(container.querySelector("img")).toBeNull();
    expect(container.querySelector('svg[aria-hidden="true"]')).not.toBeNull();
  });
});
