/**
 * Tests for PasswordInput — the show/hide toggle: the
 * toggle flips the underlying input's `type` and its own aria state,
 * never submits the surrounding form on click, and a submit event
 * originating from within the field still reaches the form handler.
 *
 * Real "Enter still submits the form" behaviour is asserted in
 * `apps/web/e2e/password-reveal.spec.ts` instead, not here: jsdom
 * does not implement a form's implicit-submission-on-Enter mechanism.
 */
import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import PasswordInput from "./PasswordInput";

describe("PasswordInput", () => {
  it("starts masked, and the toggle reveals then re-hides the value", () => {
    render(<PasswordInput aria-label="Password" value="s3cr3t!" readOnly />);
    const input = screen.getByLabelText("Password");
    expect(input).toHaveAttribute("type", "password");

    fireEvent.click(screen.getByRole("button", { name: "Show password" }));
    expect(input).toHaveAttribute("type", "text");
    expect(input).toHaveValue("s3cr3t!");

    fireEvent.click(screen.getByRole("button", { name: "Hide password" }));
    expect(input).toHaveAttribute("type", "password");
  });

  it("reflects shown/hidden via aria-pressed", () => {
    render(<PasswordInput aria-label="Password" value="x" readOnly />);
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
        <PasswordInput aria-label="Password" value="x" readOnly />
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
        <PasswordInput aria-label="Password" defaultValue="x" />
        <button type="submit">Sign in</button>
      </form>
    );
    const input = screen.getByLabelText("Password");
    fireEvent.submit(input.closest("form") as HTMLFormElement);
    expect(onSubmit).toHaveBeenCalledTimes(1);
  });

  it("does not alter autoComplete or other native props", () => {
    render(
      <PasswordInput aria-label="Password" value="x" readOnly autoComplete="current-password" />
    );
    expect(screen.getByLabelText("Password")).toHaveAttribute("autocomplete", "current-password");
  });

  it("disables the toggle whenever the field itself is disabled", () => {
    render(<PasswordInput aria-label="Password" value="x" readOnly disabled />);
    expect(screen.getByLabelText("Password")).toBeDisabled();
    expect(screen.getByRole("button", { name: "Show password" })).toBeDisabled();
  });

  it("defaults spellCheck to false, but a caller can still override it", () => {
    render(<PasswordInput aria-label="Password" value="x" readOnly />);
    expect(screen.getByLabelText("Password")).toHaveAttribute("spellcheck", "false");

    render(<PasswordInput aria-label="Password 2" value="x" readOnly spellCheck />);
    expect(screen.getByLabelText("Password 2")).toHaveAttribute("spellcheck", "true");
  });
});
