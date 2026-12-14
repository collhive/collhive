/**
 * Tests for the admin portal's SetupClient — set-first-password form for
 * the bootstrap-admin one-time setup link.
 * External seam: fetch only.
 */
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import SetupClient from "./SetupClient";

const fetchStub = vi.hoisted(() => {
  const stub = vi.fn();
  vi.stubGlobal("fetch", stub);
  return stub;
});

describe("SetupClient (admin)", () => {
  beforeEach(() => {
    fetchStub.mockReset();
  });

  it("renders the password fields and submit button", () => {
    render(<SetupClient token="abc123" />);
    expect(screen.getByLabelText("New password")).toBeInTheDocument();
    expect(screen.getByLabelText("Confirm password")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Set password" })).toBeInTheDocument();
  });

  it("rejects a too-short password before calling the API", async () => {
    render(<SetupClient token="abc123" />);
    await userEvent.type(screen.getByLabelText("New password"), "short");
    await userEvent.type(screen.getByLabelText("Confirm password"), "short");
    await userEvent.click(screen.getByRole("button", { name: "Set password" }));

    expect(screen.getByText(/at least 12 characters/)).toBeInTheDocument();
    expect(fetchStub).not.toHaveBeenCalled();
  });

  it("rejects mismatched passwords before calling the API", async () => {
    render(<SetupClient token="abc123" />);
    await userEvent.type(screen.getByLabelText("New password"), "a-long-enough-password");
    await userEvent.type(screen.getByLabelText("Confirm password"), "a-different-password-1");
    await userEvent.click(screen.getByRole("button", { name: "Set password" }));

    expect(screen.getByText("Passwords do not match")).toBeInTheDocument();
    expect(fetchStub).not.toHaveBeenCalled();
  });

  it("posts the token in the BODY (never the URL) to /api/auth/local/setup and shows the sign-in link on success", async () => {
    fetchStub.mockResolvedValue(new Response(JSON.stringify({ ok: true }), { status: 200 }));

    render(<SetupClient token="my-token-value" />);
    await userEvent.type(screen.getByLabelText("New password"), "a-long-enough-password");
    await userEvent.type(screen.getByLabelText("Confirm password"), "a-long-enough-password");
    await userEvent.click(screen.getByRole("button", { name: "Set password" }));

    // The token must never appear in the URL (it
    // would land in every access-log/exception-log line) — only in the body.
    expect(fetchStub).toHaveBeenCalledWith(
      "/api/auth/local/setup",
      expect.objectContaining({
        method: "POST",
        body: JSON.stringify({ token: "my-token-value", password: "a-long-enough-password" }),
      })
    );
    const [calledUrl] = fetchStub.mock.calls[0];
    expect(calledUrl).not.toContain("my-token-value");
    expect(await screen.findByRole("link", { name: "Go to sign in" })).toHaveAttribute(
      "href",
      "/admin/login"
    );
  });

  it("shows the server's error detail when the token is invalid or expired", async () => {
    fetchStub.mockResolvedValue(
      new Response(JSON.stringify({ detail: "Invalid or expired setup link" }), { status: 400 })
    );

    render(<SetupClient token="bad-token" />);
    await userEvent.type(screen.getByLabelText("New password"), "a-long-enough-password");
    await userEvent.type(screen.getByLabelText("Confirm password"), "a-long-enough-password");
    await userEvent.click(screen.getByRole("button", { name: "Set password" }));

    expect(await screen.findByText("Invalid or expired setup link")).toBeInTheDocument();
  });
});
