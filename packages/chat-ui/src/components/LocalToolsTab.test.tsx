/**
 * Sociable tests for LocalToolsTab (work item 8).
 *
 * Renders the REAL component; the only seam is the onRevoke callback (the
 * adapter/IPC boundary), which we assert against.
 */

import type { GrantedLocalConsent } from "@collhive/chat-core";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import LocalToolsTab from "./LocalToolsTab";

const consents: GrantedLocalConsent[] = [
  { serverId: "id-blender", displayName: "blender-local", grantedAt: "2026-06-01T10:00:00.000Z" },
  { serverId: "id-autocad", displayName: "autocad-local", grantedAt: "2026-06-02T10:00:00.000Z" },
];

describe("LocalToolsTab", () => {
  it("renders an empty state when there are no granted servers", () => {
    render(<LocalToolsTab consents={[]} onRevoke={vi.fn()} />);
    expect(screen.getByText("No remembered local tool servers.")).toBeTruthy();
  });

  it("lists each granted server", () => {
    render(<LocalToolsTab consents={consents} onRevoke={vi.fn()} />);
    expect(screen.getByText("blender-local")).toBeTruthy();
    expect(screen.getByText("autocad-local")).toBeTruthy();
  });

  it("calls onRevoke with the server name after confirming", async () => {
    const user = userEvent.setup();
    const onRevoke = vi.fn().mockResolvedValue(undefined);
    render(
      <LocalToolsTab
        consents={[
          {
            serverId: "id-blender",
            displayName: "blender-local",
            grantedAt: "2026-06-01T10:00:00.000Z",
          },
        ]}
        onRevoke={onRevoke}
      />
    );

    // First click reveals the confirm row; it must NOT revoke yet.
    await user.click(screen.getByRole("button", { name: "Revoke" }));
    expect(onRevoke).not.toHaveBeenCalled();
    expect(screen.getByText("Revoke access for this server?")).toBeTruthy();

    // Confirm.
    await user.click(screen.getByRole("button", { name: "Revoke" }));
    expect(onRevoke).toHaveBeenCalledWith("id-blender");
  });

  it("does not revoke when the confirmation is cancelled", async () => {
    const user = userEvent.setup();
    const onRevoke = vi.fn().mockResolvedValue(undefined);
    render(
      <LocalToolsTab
        consents={[
          {
            serverId: "id-blender",
            displayName: "blender-local",
            grantedAt: "2026-06-01T10:00:00.000Z",
          },
        ]}
        onRevoke={onRevoke}
      />
    );

    await user.click(screen.getByRole("button", { name: "Revoke" }));
    await user.click(screen.getByRole("button", { name: "Cancel" }));
    expect(onRevoke).not.toHaveBeenCalled();
  });
});
