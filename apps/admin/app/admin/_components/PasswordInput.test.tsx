/**
 * Tests for PasswordInput — the show/hide toggle: the
 * toggle flips the underlying input's `type` and its own aria state,
 * never submits the surrounding form on click, and a submit event
 * originating from within the field still reaches the form handler.
 *
 * Real "Enter still submits the form" behaviour is asserted in
 * `apps/admin/e2e/password-reveal.spec.ts` instead, not here: jsdom
 * does not implement a form's implicit-submission-on-Enter mechanism, so
 * a `fireEvent.keyDown(input, { key: "Enter" })` here would assert
 * nothing (verified by mutation: adding an
 * Enter-swallowing `onKeyDown` to the component left this file's tests
 * fully green).
 */
import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { PasswordInput } from "./PasswordInput";

describe("PasswordInput", () => {
  it("starts masked, and the toggle reveals then re-hides the value", () => {
    render(<PasswordInput id="pw" aria-label="Password" value="s3cr3t!" readOnly />);
    const input = screen.getByLabelText("Password");
    expect(input).toHaveAttribute("type", "password");

    const toggle = screen.getByRole("button", { name: "Show password" });
    fireEvent.click(toggle);
    expect(input).toHaveAttribute("type", "text");
    expect(input).toHaveValue("s3cr3t!");

    const hideToggle = screen.getByRole("button", { name: "Hide password" });
    fireEvent.click(hideToggle);
    expect(input).toHaveAttribute("type", "password");
  });

  it("reflects shown/hidden via aria-pressed", () => {
    render(<PasswordInput id="pw" aria-label="Password" value="x" readOnly />);
    const toggle = screen.getByRole("button", { name: "Show password" });
    expect(toggle).toHaveAttribute("aria-pressed", "false");
    fireEvent.click(toggle);
    expect(screen.getByRole("button", { name: "Hide password" })).toHaveAttribute(
      "aria-pressed",
      "true"
    );
  });

  it("the toggle is type=button and never submits the surrounding form", () => {
    const onSubmit = vi.fn((e: React.FormEvent) => e.preventDefault());
    render(
      <form onSubmit={onSubmit}>
        <PasswordInput id="pw" aria-label="Password" value="x" readOnly />
      </form>
    );
    const toggle = screen.getByRole("button", { name: "Show password" });
    expect(toggle).toHaveAttribute("type", "button");
    fireEvent.click(toggle);
    expect(onSubmit).not.toHaveBeenCalled();
  });

  it("a real submit from within the password field still reaches the form handler", () => {
    const onSubmit = vi.fn((e: React.FormEvent) => e.preventDefault());
    render(
      <form onSubmit={onSubmit}>
        <PasswordInput id="pw" aria-label="Password" defaultValue="x" />
        <button type="submit">Sign in</button>
      </form>
    );
    const input = screen.getByLabelText("Password");
    fireEvent.submit(input.closest("form") as HTMLFormElement);
    expect(onSubmit).toHaveBeenCalledTimes(1);
  });

  it("does not alter autoComplete or other native props", () => {
    render(
      <PasswordInput id="pw" aria-label="Password" value="x" readOnly autoComplete="new-password" />
    );
    expect(screen.getByLabelText("Password")).toHaveAttribute("autocomplete", "new-password");
  });

  it("disables the toggle whenever the field itself is disabled", () => {
    render(<PasswordInput id="pw" aria-label="Password" value="x" readOnly disabled />);
    expect(screen.getByLabelText("Password")).toBeDisabled();
    expect(screen.getByRole("button", { name: "Show password" })).toBeDisabled();
  });

  it("defaults spellCheck to false, but a caller can still override it", () => {
    render(<PasswordInput id="pw" aria-label="Password" value="x" readOnly />);
    expect(screen.getByLabelText("Password")).toHaveAttribute("spellcheck", "false");

    render(<PasswordInput id="pw2" aria-label="Password 2" value="x" readOnly spellCheck />);
    expect(screen.getByLabelText("Password 2")).toHaveAttribute("spellcheck", "true");
  });

  it("keeps error's border winning over a call site's own style.border", () => {
    render(
      <PasswordInput
        id="pw"
        aria-label="Password"
        value="x"
        readOnly
        error="Password is required."
        style={{ border: "1px solid limegreen" }}
      />
    );
    const input = screen.getByLabelText("Password");
    expect(input.style.border).toContain("var(--color-error)");
    expect(input.style.border).not.toContain("limegreen");
  });

  it("renders without a visible Field label when `label` is omitted (setup/login usage)", () => {
    const { container } = render(
      <PasswordInput id="pw" aria-label="Password" value="x" readOnly />
    );
    expect(container.querySelector("label")).not.toBeInTheDocument();
  });

  it("renders through Field, with error wiring, when `label` is given", () => {
    render(
      <PasswordInput label="Password" id="pw" value="" readOnly error="Password is required." />
    );
    expect(screen.getByText("Password is required.")).toBeInTheDocument();
    const input = screen.getByLabelText("Password");
    expect(input).toHaveAttribute("aria-invalid", "true");
  });
});
