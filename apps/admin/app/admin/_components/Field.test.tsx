/**
 * Tests for Field — label/htmlFor pairing, children pass-through, and
 * the additive helper/error lines (error takes priority over helper).
 */
import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { Field } from "./Field";

describe("Field", () => {
  it("renders the label wired to the child input's id via htmlFor", () => {
    render(
      <Field label="Name" id="name">
        <input id="name" />
      </Field>
    );
    expect(screen.getByLabelText("Name")).toBeInTheDocument();
  });

  it("renders helper text when given and no error", () => {
    render(
      <Field label="Name" id="name" helper="As it appears on your badge.">
        <input id="name" />
      </Field>
    );
    expect(screen.getByText("As it appears on your badge.")).toBeInTheDocument();
  });

  it("renders error text instead of helper when both are given", () => {
    render(
      <Field label="Name" id="name" helper="As it appears on your badge." error="Name is required.">
        <input id="name" />
      </Field>
    );
    expect(screen.getByText("Name is required.")).toBeInTheDocument();
    expect(screen.queryByText("As it appears on your badge.")).not.toBeInTheDocument();
  });

  it("renders neither line when helper/error are omitted", () => {
    const { container } = render(
      <Field label="Name" id="name">
        <input id="name" />
      </Field>
    );
    expect(container.querySelectorAll("p").length).toBe(0);
  });

  it("gives the error paragraph the errorId a leaf component's own aria-describedby resolves to", () => {
    render(
      <Field label="Name" id="name" error="Name is required." errorId="name-error">
        <input id="name" aria-describedby="name-error" aria-invalid="true" />
      </Field>
    );
    const input = screen.getByLabelText("Name");
    const describedBy = input.getAttribute("aria-describedby") as string;
    expect(document.getElementById(describedBy)).toHaveTextContent("Name is required.");
  });
});
