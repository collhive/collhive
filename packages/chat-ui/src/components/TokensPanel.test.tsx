/**
 * Sociable tests for TokensPanel tab gating (work item 8).
 *
 * The "Local Tools" tab (and the tab bar) must appear ONLY when the Electron-only
 * localConsents + onRevokeLocal props are supplied — so web/mobile, which
 * don't pass them, keep the single-view "Connected Integrations" panel.
 */

import type { GrantedLocalConsent } from "@collhive/chat-core";
import type { MeTokenOut } from "@collhive/types";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import TokensPanel from "./TokensPanel";

const STATIC_TOKEN: MeTokenOut = {
  mcp_server_id: "srv-static-1",
  server_display_name: "Acme API",
  scopes: [],
  expires_at: null,
  last_refreshed_at: null,
  valid: true,
  is_static_credential: true,
  credential_scheme: "bearer",
};

const OAUTH_TOKEN: MeTokenOut = {
  mcp_server_id: "srv-oauth-1",
  server_display_name: "Google Calendar",
  scopes: ["read"],
  expires_at: null,
  last_refreshed_at: null,
  valid: true,
  is_static_credential: false,
  credential_scheme: null,
};

const localConsents: GrantedLocalConsent[] = [
  { serverId: "id-blender", displayName: "blender-local", grantedAt: "2026-06-01T10:00:00.000Z" },
];

describe("TokensPanel — tab gating", () => {
  it("shows the tab bar with a Local Tools tab when local-consent props are supplied", () => {
    render(
      <TokensPanel
        tokens={[]}
        loading={false}
        onDisconnect={vi.fn()}
        onClose={vi.fn()}
        localConsents={localConsents}
        onRevokeLocal={vi.fn()}
      />
    );
    expect(screen.getByRole("button", { name: "Integrations" })).toBeTruthy();
    expect(screen.getByRole("button", { name: "Local Tools" })).toBeTruthy();
  });

  it("renders a single view (no tabs) when local-consent props are absent", () => {
    render(<TokensPanel tokens={[]} loading={false} onDisconnect={vi.fn()} onClose={vi.fn()} />);
    expect(screen.queryByRole("button", { name: "Local Tools" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Integrations" })).toBeNull();
  });

  it("switches to the Local Tools tab and shows the granted server", async () => {
    const user = userEvent.setup();
    render(
      <TokensPanel
        tokens={[]}
        loading={false}
        onDisconnect={vi.fn()}
        onClose={vi.fn()}
        localConsents={localConsents}
        onRevokeLocal={vi.fn()}
      />
    );
    await user.click(screen.getByRole("button", { name: "Local Tools" }));
    expect(screen.getByText("blender-local")).toBeTruthy();
  });
});

// Thin caller test on top of the shared ConfirmModal
// (custom-footer mode) — ConfirmModal's own Escape/focus-trap/
// focus-restore behavior (incl. Escape-to-close) is covered by its own
// test in this same package.
describe("TokensPanel — ConfirmModal wiring", () => {
  it("renders an accessible dialog titled 'Connected Integrations', and the header Close calls onClose", async () => {
    const user = userEvent.setup();
    const onClose = vi.fn();
    render(<TokensPanel tokens={[]} loading={false} onDisconnect={vi.fn()} onClose={onClose} />);

    expect(screen.getByRole("dialog")).toHaveAccessibleName("Connected Integrations");

    await user.click(screen.getByRole("button", { name: "Close" }));
    expect(onClose).toHaveBeenCalledTimes(1);
  });
});

// "replace" entry point for a per-user
// static credential row (next to Disconnect), since Disconnect-then-
// re-trigger-the-prompt was the only way to change a stored value.
describe("TokensPanel — Replace a static credential", () => {
  it("shows Replace next to Disconnect for a static-credential row, not for a real OAuth row", () => {
    render(
      <TokensPanel
        tokens={[STATIC_TOKEN, OAUTH_TOKEN]}
        loading={false}
        onDisconnect={vi.fn()}
        onClose={vi.fn()}
        onSetCredential={vi.fn()}
      />
    );
    expect(screen.getAllByRole("button", { name: "Replace" })).toHaveLength(1);
    expect(screen.getAllByRole("button", { name: "Disconnect" })).toHaveLength(2);
  });

  it("clicking Replace opens CredentialForm and submitting calls onSetCredential with the server id", async () => {
    const user = userEvent.setup();
    const onSetCredential = vi.fn().mockResolvedValue(undefined);
    render(
      <TokensPanel
        tokens={[STATIC_TOKEN]}
        loading={false}
        onDisconnect={vi.fn()}
        onClose={vi.fn()}
        onSetCredential={onSetCredential}
      />
    );

    await user.click(screen.getByRole("button", { name: "Replace" }));
    expect(screen.getByLabelText("Credential")).toBeInTheDocument();

    await user.type(screen.getByLabelText("Credential"), "new-key-123");
    await user.click(screen.getByRole("button", { name: "Connect" }));

    expect(onSetCredential).toHaveBeenCalledWith("srv-static-1", "new-key-123");
  });

  it("a successful Replace closes the form so the just-typed secret leaves the field", async () => {
    const user = userEvent.setup();
    const onSetCredential = vi.fn().mockResolvedValue(undefined);
    render(
      <TokensPanel
        tokens={[STATIC_TOKEN]}
        loading={false}
        onDisconnect={vi.fn()}
        onClose={vi.fn()}
        onSetCredential={onSetCredential}
      />
    );

    await user.click(screen.getByRole("button", { name: "Replace" }));
    await user.type(screen.getByLabelText("Credential"), "new-key-123");
    await user.click(screen.getByRole("button", { name: "Connect" }));

    expect(onSetCredential).toHaveBeenCalledWith("srv-static-1", "new-key-123");
    // The form (and the secret it held) must be gone, not left open.
    expect(screen.queryByLabelText("Credential")).not.toBeInTheDocument();
    expect(screen.queryByDisplayValue("new-key-123")).not.toBeInTheDocument();
    // Replace is available again for a further replace.
    expect(screen.getByRole("button", { name: "Replace" })).toBeInTheDocument();
  });

  it("a failed Replace leaves the form open with the error, so the employee can retry", async () => {
    const user = userEvent.setup();
    const onSetCredential = vi.fn().mockResolvedValue("Invalid credential");
    render(
      <TokensPanel
        tokens={[STATIC_TOKEN]}
        loading={false}
        onDisconnect={vi.fn()}
        onClose={vi.fn()}
        onSetCredential={onSetCredential}
      />
    );

    await user.click(screen.getByRole("button", { name: "Replace" }));
    await user.type(screen.getByLabelText("Credential"), "bad-key");
    await user.click(screen.getByRole("button", { name: "Connect" }));

    expect(await screen.findByText("Invalid credential")).toBeInTheDocument();
    // The form stays open — the employee can fix the value and retry.
    expect(screen.getByLabelText("Credential")).toBeInTheDocument();
  });

  it("Dismiss on the replace form closes it without calling onSetCredential", async () => {
    const user = userEvent.setup();
    const onSetCredential = vi.fn();
    render(
      <TokensPanel
        tokens={[STATIC_TOKEN]}
        loading={false}
        onDisconnect={vi.fn()}
        onClose={vi.fn()}
        onSetCredential={onSetCredential}
      />
    );

    await user.click(screen.getByRole("button", { name: "Replace" }));
    await user.click(screen.getByRole("button", { name: "Dismiss" }));

    expect(screen.queryByLabelText("Credential")).not.toBeInTheDocument();
    expect(onSetCredential).not.toHaveBeenCalled();
  });
});
