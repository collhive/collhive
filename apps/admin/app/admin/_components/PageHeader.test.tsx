/**
 * Tests for PageHeader — title as a heading, optional description and
 * actions slot.
 */
import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { PageHeader } from "./PageHeader";

describe("PageHeader", () => {
  it("renders the title as a level-1 heading", () => {
    render(<PageHeader title="Users" />);
    expect(screen.getByRole("heading", { level: 1, name: "Users" })).toBeInTheDocument();
  });

  it("renders the description when given", () => {
    render(<PageHeader title="Users" description="Manage who can sign in." />);
    expect(screen.getByText("Manage who can sign in.")).toBeInTheDocument();
  });

  it("omits the description when not given", () => {
    render(<PageHeader title="Users" />);
    expect(screen.queryByText("Manage who can sign in.")).not.toBeInTheDocument();
  });

  it("renders the actions slot", () => {
    render(<PageHeader title="Users" actions={<button type="button">New user</button>} />);
    expect(screen.getByRole("button", { name: "New user" })).toBeInTheDocument();
  });
});
