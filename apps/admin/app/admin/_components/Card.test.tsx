/**
 * Tests for Card — renders children, an optional header (title + action).
 */
import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { Card } from "./Card";

describe("Card", () => {
  it("renders children", () => {
    render(<Card>Body content</Card>);
    expect(screen.getByText("Body content")).toBeInTheDocument();
  });

  it("renders the header title and action when given", () => {
    render(
      <Card header={{ title: "Skills · 0", action: "+ Attach skill" }}>
        No skills attached yet.
      </Card>
    );
    expect(screen.getByText("Skills · 0")).toBeInTheDocument();
    expect(screen.getByText("+ Attach skill")).toBeInTheDocument();
    expect(screen.getByText("No skills attached yet.")).toBeInTheDocument();
  });

  it("omits the header row when none is given", () => {
    render(<Card>Body content</Card>);
    expect(screen.queryByText("+ Attach skill")).not.toBeInTheDocument();
  });
});
