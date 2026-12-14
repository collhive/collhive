/**
 * Tests for CredentialForm — the per-user static-credential prompt: one field for bearer/header schemes, username+password (combined
 * into "user:password") for basic, client-side required-field validation,
 * and the submit/dismiss callbacks.
 */

import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import CredentialForm from "./CredentialForm";

describe("CredentialForm", () => {
  it("bearer scheme shows one Credential field, no username field", () => {
    render(
      <CredentialForm
        serverName="Acme API"
        scheme="bearer"
        onSubmit={vi.fn()}
        onDismiss={vi.fn()}
      />
    );
    expect(screen.getByLabelText("Credential")).toBeInTheDocument();
    expect(screen.queryByLabelText("Username")).not.toBeInTheDocument();
    expect(screen.queryByLabelText("Password")).not.toBeInTheDocument();
  });

  it("header scheme also shows one Credential field", () => {
    render(
      <CredentialForm
        serverName="Acme API"
        scheme="header"
        onSubmit={vi.fn()}
        onDismiss={vi.fn()}
      />
    );
    expect(screen.getByLabelText("Credential")).toBeInTheDocument();
  });

  it("basic scheme shows Username + Password fields, not the single Credential field", () => {
    render(
      <CredentialForm serverName="Acme API" scheme="basic" onSubmit={vi.fn()} onDismiss={vi.fn()} />
    );
    expect(screen.getByLabelText("Username")).toBeInTheDocument();
    expect(screen.getByLabelText("Password")).toBeInTheDocument();
    expect(screen.queryByLabelText("Credential")).not.toBeInTheDocument();
  });

  it("bearer submit calls onSubmit with the typed value verbatim", async () => {
    const user = userEvent.setup();
    const onSubmit = vi.fn().mockResolvedValue(undefined);
    render(
      <CredentialForm
        serverName="Acme API"
        scheme="bearer"
        onSubmit={onSubmit}
        onDismiss={vi.fn()}
      />
    );

    await user.type(screen.getByLabelText("Credential"), "sk-my-token");
    await user.click(screen.getByRole("button", { name: "Connect" }));

    expect(onSubmit).toHaveBeenCalledWith("sk-my-token");
  });

  it("basic submit combines username:password into one credential", async () => {
    const user = userEvent.setup();
    const onSubmit = vi.fn().mockResolvedValue(undefined);
    render(
      <CredentialForm
        serverName="Acme API"
        scheme="basic"
        onSubmit={onSubmit}
        onDismiss={vi.fn()}
      />
    );

    await user.type(screen.getByLabelText("Username"), "alice");
    await user.type(screen.getByLabelText("Password"), "hunter2");
    await user.click(screen.getByRole("button", { name: "Connect" }));

    expect(onSubmit).toHaveBeenCalledWith("alice:hunter2");
  });

  it("basic scheme rejects a username containing ':' (RFC 7617)", async () => {
    const user = userEvent.setup();
    const onSubmit = vi.fn();
    render(
      <CredentialForm
        serverName="Acme API"
        scheme="basic"
        onSubmit={onSubmit}
        onDismiss={vi.fn()}
      />
    );

    await user.type(screen.getByLabelText("Username"), "a:b");
    await user.type(screen.getByLabelText("Password"), "pass");
    await user.click(screen.getByRole("button", { name: "Connect" }));

    expect(onSubmit).not.toHaveBeenCalled();
    expect(screen.getByText('Username must not contain ":".')).toBeInTheDocument();
  });

  it("basic scheme requires both username and password before submitting", async () => {
    const user = userEvent.setup();
    const onSubmit = vi.fn();
    render(
      <CredentialForm
        serverName="Acme API"
        scheme="basic"
        onSubmit={onSubmit}
        onDismiss={vi.fn()}
      />
    );

    await user.type(screen.getByLabelText("Username"), "alice");
    await user.click(screen.getByRole("button", { name: "Connect" }));

    expect(onSubmit).not.toHaveBeenCalled();
    expect(screen.getByText("Username and password are both required.")).toBeInTheDocument();
  });

  it("bearer scheme requires a non-empty credential before submitting", async () => {
    const user = userEvent.setup();
    const onSubmit = vi.fn();
    render(
      <CredentialForm
        serverName="Acme API"
        scheme="bearer"
        onSubmit={onSubmit}
        onDismiss={vi.fn()}
      />
    );

    await user.click(screen.getByRole("button", { name: "Connect" }));

    expect(onSubmit).not.toHaveBeenCalled();
    expect(screen.getByText("This field is required.")).toBeInTheDocument();
  });

  it("shows the error message returned by a failed onSubmit", async () => {
    const user = userEvent.setup();
    const onSubmit = vi.fn().mockResolvedValue("Invalid credential");
    render(
      <CredentialForm
        serverName="Acme API"
        scheme="bearer"
        onSubmit={onSubmit}
        onDismiss={vi.fn()}
      />
    );

    await user.type(screen.getByLabelText("Credential"), "bad-token");
    await user.click(screen.getByRole("button", { name: "Connect" }));

    expect(await screen.findByText("Invalid credential")).toBeInTheDocument();
  });

  it("Dismiss calls onDismiss without calling onSubmit", async () => {
    const user = userEvent.setup();
    const onSubmit = vi.fn();
    const onDismiss = vi.fn();
    render(
      <CredentialForm
        serverName="Acme API"
        scheme="bearer"
        onSubmit={onSubmit}
        onDismiss={onDismiss}
      />
    );

    await user.click(screen.getByRole("button", { name: "Dismiss" }));

    expect(onDismiss).toHaveBeenCalledTimes(1);
    expect(onSubmit).not.toHaveBeenCalled();
  });

  it("names the server in the prompt copy", () => {
    render(
      <CredentialForm
        serverName="Jira Cloud"
        scheme="bearer"
        onSubmit={vi.fn()}
        onDismiss={vi.fn()}
      />
    );
    expect(screen.getByText(/Jira Cloud/)).toBeInTheDocument();
  });
});
