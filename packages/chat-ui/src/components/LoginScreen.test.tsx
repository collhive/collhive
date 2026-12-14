/**
 * Tests for LoginScreen — presentational login card.
 * Sociable: renders the real component; no mocking (no external seams here).
 */
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import LoginScreen from "./LoginScreen";

describe("LoginScreen", () => {
  const noop = () => {};

  // ── SSO button ───────────────────────────────────────────────────────────

  it("renders the SSO button with the default label", () => {
    render(<LoginScreen onSsoSignIn={noop} />);
    expect(screen.getByRole("button", { name: "Sign in with SSO" })).toBeInTheDocument();
  });

  it("renders the SSO button with a custom label", () => {
    render(<LoginScreen onSsoSignIn={noop} ssoLabel="Sign in with Okta" />);
    expect(screen.getByRole("button", { name: "Sign in with Okta" })).toBeInTheDocument();
  });

  it("calls onSsoSignIn when the SSO button is clicked", async () => {
    const onSsoSignIn = vi.fn();
    render(<LoginScreen onSsoSignIn={onSsoSignIn} />);
    await userEvent.click(screen.getByRole("button", { name: "Sign in with SSO" }));
    expect(onSsoSignIn).toHaveBeenCalledTimes(1);
  });

  // ── Dev section ──────────────────────────────────────────────────────────

  it("hides the dev banner and dev button when onDevSignIn is absent", () => {
    render(<LoginScreen onSsoSignIn={noop} />);
    expect(screen.queryByRole("button", { name: "Sign in as dev admin" })).not.toBeInTheDocument();
    expect(
      screen.queryByText("Dev bypass mode — do not use in production")
    ).not.toBeInTheDocument();
  });

  it("shows the dev banner and dev button when onDevSignIn is provided", () => {
    render(<LoginScreen onSsoSignIn={noop} onDevSignIn={noop} />);
    expect(screen.getByRole("button", { name: "Sign in as dev admin" })).toBeInTheDocument();
    expect(screen.getByText("Dev bypass mode — do not use in production")).toBeInTheDocument();
  });

  it("calls onDevSignIn when the dev button is clicked", async () => {
    const onDevSignIn = vi.fn();
    render(<LoginScreen onSsoSignIn={noop} onDevSignIn={onDevSignIn} />);
    await userEvent.click(screen.getByRole("button", { name: "Sign in as dev admin" }));
    expect(onDevSignIn).toHaveBeenCalledTimes(1);
  });

  // ── Change workspace button ──────────────────────────────────────────────

  it("hides 'Use a different workspace' when onChangeWorkspace is absent", () => {
    render(<LoginScreen onSsoSignIn={noop} />);
    expect(
      screen.queryByRole("button", { name: "Use a different workspace" })
    ).not.toBeInTheDocument();
  });

  it("shows 'Use a different workspace' when onChangeWorkspace is provided", () => {
    render(<LoginScreen onSsoSignIn={noop} onChangeWorkspace={noop} />);
    expect(screen.getByRole("button", { name: "Use a different workspace" })).toBeInTheDocument();
  });

  it("calls onChangeWorkspace when the button is clicked", async () => {
    const onChangeWorkspace = vi.fn();
    render(<LoginScreen onSsoSignIn={noop} onChangeWorkspace={onChangeWorkspace} />);
    await userEvent.click(screen.getByRole("button", { name: "Use a different workspace" }));
    expect(onChangeWorkspace).toHaveBeenCalledTimes(1);
  });

  // ── Workspace URL label ──────────────────────────────────────────────────

  it("hides the workspace label when workspaceUrl is absent", () => {
    render(<LoginScreen onSsoSignIn={noop} />);
    expect(screen.queryByText(/https?:\/\//)).not.toBeInTheDocument();
  });

  it("shows the workspace label when workspaceUrl is provided", () => {
    render(<LoginScreen onSsoSignIn={noop} workspaceUrl="https://collhive.example.com" />);
    expect(screen.getByText("https://collhive.example.com")).toBeInTheDocument();
  });

  // ── App display name ─────────────────────────────────────────────────────

  it("hides appDisplayName when absent", () => {
    render(<LoginScreen onSsoSignIn={noop} />);
    // The only text should be "COLLHIVE", "Sign in", and the SSO button label.
    expect(
      screen.queryByText(/^(?!COLLHIVE$|Sign in$|Sign in with SSO$).+/)
    ).not.toBeInTheDocument();
  });

  it("shows appDisplayName when provided", () => {
    render(<LoginScreen onSsoSignIn={noop} appDisplayName="Acme Assistant" />);
    expect(screen.getByText("Acme Assistant")).toBeInTheDocument();
  });

  // ── Error box ────────────────────────────────────────────────────────────

  it("does not render an error box when error is absent", () => {
    render(<LoginScreen onSsoSignIn={noop} />);
    expect(screen.queryByText(/sign-in failed/i)).not.toBeInTheDocument();
  });

  it("renders the error message when error is set", () => {
    render(<LoginScreen onSsoSignIn={noop} error="Sign-in failed — try again." />);
    expect(screen.getByText("Sign-in failed — try again.")).toBeInTheDocument();
  });

  // ── Loading state ────────────────────────────────────────────────────────

  it("disables the SSO button when loading", () => {
    render(<LoginScreen onSsoSignIn={noop} loading />);
    expect(screen.getByRole("button", { name: "Sign in with SSO" })).toBeDisabled();
  });

  it("disables the dev button when loading", () => {
    render(<LoginScreen onSsoSignIn={noop} onDevSignIn={noop} loading />);
    expect(screen.getByRole("button", { name: "Sign in as dev admin" })).toBeDisabled();
  });

  it("disables the change-workspace button when loading", () => {
    render(<LoginScreen onSsoSignIn={noop} onChangeWorkspace={noop} loading />);
    expect(screen.getByRole("button", { name: "Use a different workspace" })).toBeDisabled();
  });

  it("shows a loading spinner on the SSO button when loading", () => {
    render(<LoginScreen onSsoSignIn={noop} loading />);
    // The spinner is a span with role="status" and aria-label="Loading"
    const spinners = screen.getAllByRole("status", { name: "Loading" });
    expect(spinners.length).toBeGreaterThanOrEqual(1);
  });

  // ── Local login form ────────────────────────────────────

  it("hides the SSO button when onSsoSignIn is absent", () => {
    render(<LoginScreen onLocalSignIn={async () => {}} />);
    expect(screen.queryByRole("button", { name: "Sign in with SSO" })).not.toBeInTheDocument();
  });

  it("hides the local form when onLocalSignIn is absent", () => {
    render(<LoginScreen onSsoSignIn={noop} />);
    expect(screen.queryByLabelText("Email")).not.toBeInTheDocument();
    expect(screen.queryByLabelText("Password")).not.toBeInTheDocument();
  });

  it("shows the local form when onLocalSignIn is provided", () => {
    render(<LoginScreen onSsoSignIn={noop} onLocalSignIn={async () => {}} />);
    expect(screen.getByLabelText("Email")).toBeInTheDocument();
    expect(screen.getByLabelText("Password")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Sign in" })).toBeInTheDocument();
  });

  it("shows the 'or' divider only when both local and SSO are present", () => {
    render(<LoginScreen onSsoSignIn={noop} onLocalSignIn={async () => {}} />);
    expect(screen.getByText("or")).toBeInTheDocument();
  });

  it("hides the 'or' divider when only the local form is present", () => {
    render(<LoginScreen onLocalSignIn={async () => {}} />);
    expect(screen.queryByText("or")).not.toBeInTheDocument();
  });

  it("submits email/password to onLocalSignIn", async () => {
    const onLocalSignIn = vi.fn().mockResolvedValue(undefined);
    render(<LoginScreen onSsoSignIn={noop} onLocalSignIn={onLocalSignIn} />);

    await userEvent.type(screen.getByLabelText("Email"), "admin@example.com");
    await userEvent.type(screen.getByLabelText("Password"), "correct-horse-battery");
    await userEvent.click(screen.getByRole("button", { name: "Sign in" }));

    expect(onLocalSignIn).toHaveBeenCalledWith("admin@example.com", "correct-horse-battery");
  });

  it("shows the error message returned by onLocalSignIn", async () => {
    const onLocalSignIn = vi.fn().mockResolvedValue("Invalid email or password");
    render(<LoginScreen onSsoSignIn={noop} onLocalSignIn={onLocalSignIn} />);

    await userEvent.type(screen.getByLabelText("Email"), "admin@example.com");
    await userEvent.type(screen.getByLabelText("Password"), "wrong-password");
    await userEvent.click(screen.getByRole("button", { name: "Sign in" }));

    expect(await screen.findByText("Invalid email or password")).toBeInTheDocument();
  });
});
