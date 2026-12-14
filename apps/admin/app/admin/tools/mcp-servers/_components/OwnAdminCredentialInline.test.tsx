/**
 * Direct-render tests for OwnAdminCredentialInline's gate. McpServersPageInner.test.tsx already exercises this component
 * through the full page for native_mcp rows, but a wrapper/local row's
 * own row-menu NEVER offers a "Test Connection" item at all
 * (McpServersPageInner.tsx's rowMenuItemsFor) — there is no way to reach
 * this component's "test-connection" InlinePanel state for those kinds
 * through user interaction, so the `kind === "native_mcp"` half of the
 * gate had zero coverage. These tests render the
 * component directly instead.
 */
import type { McpServerResponse, McpTestResult } from "@collhive/types";
import { render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { OwnAdminCredentialInline } from "./OwnAdminCredentialInline";

function makeServer(overrides: Partial<McpServerResponse> = {}): McpServerResponse {
  return {
    id: "s-1",
    name: "server",
    display_name: "Server",
    base_url: "https://mcp.example.com",
    kind: "native_mcp",
    auth_type: "static_api_key",
    enabled: true,
    credential_scope: "per_user",
    credential_scheme: "bearer",
    credential_header: "Authorization",
    has_static_api_key: false,
    manifest_refreshed_at: null,
    created_at: "2026-01-01T00:00:00Z",
    updated_at: "2026-01-01T00:00:00Z",
    ...overrides,
  } as McpServerResponse;
}

const REACHABLE_RESULT: McpTestResult = {
  reachable: true,
  tool_count: 1,
  latency_ms: 3,
  needs_admin_credential: false,
};

describe("OwnAdminCredentialInline — gate", () => {
  it("renders for the genuine shape: native_mcp + static_api_key + per_user + no shared key", () => {
    render(
      <OwnAdminCredentialInline
        server={makeServer()}
        testResult={REACHABLE_RESULT}
        onSetCredential={vi.fn()}
        onRemoveCredential={vi.fn()}
      />
    );
    expect(screen.getByText("Using your own stored credential.")).toBeInTheDocument();
  });

  it("still renders for a per_user server whose row holds a stored shared key — the backend ignores that key", () => {
    render(
      <OwnAdminCredentialInline
        server={makeServer({ has_static_api_key: true })}
        testResult={{ ...REACHABLE_RESULT, reachable: false, needs_admin_credential: true }}
        onSetCredential={vi.fn()}
        onRemoveCredential={vi.fn()}
      />
    );
    expect(screen.getByRole("button", { name: "Connect" })).toBeInTheDocument();
  });

  it("renders nothing for a shared server with a stored key, even on a reachable result", () => {
    render(
      <OwnAdminCredentialInline
        server={makeServer({ credential_scope: "shared", has_static_api_key: true })}
        testResult={REACHABLE_RESULT}
        onSetCredential={vi.fn()}
        onRemoveCredential={vi.fn()}
      />
    );
    expect(screen.queryByText("Using your own stored credential.")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Remove my credential" })).not.toBeInTheDocument();
  });

  it("renders nothing for kind=wrapper, even with auth_type=static_api_key/credential_scope=per_user", () => {
    render(
      <OwnAdminCredentialInline
        server={makeServer({ kind: "wrapper" })}
        testResult={REACHABLE_RESULT}
        onSetCredential={vi.fn()}
        onRemoveCredential={vi.fn()}
      />
    );
    expect(screen.queryByText("Using your own stored credential.")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Remove my credential" })).not.toBeInTheDocument();
  });

  it("renders nothing for kind=local, even with auth_type=static_api_key/credential_scope=per_user", () => {
    render(
      <OwnAdminCredentialInline
        server={makeServer({ kind: "local" })}
        testResult={REACHABLE_RESULT}
        onSetCredential={vi.fn()}
        onRemoveCredential={vi.fn()}
      />
    );
    expect(screen.queryByText("Using your own stored credential.")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Remove my credential" })).not.toBeInTheDocument();
  });
});
