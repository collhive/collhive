/**
 * Thin test for SwitchAuthTypeModal on top of the shared ConfirmModal
 * — ConfirmModal's own accessibility behavior is
 * covered by its own test in packages/chat-ui.
 */
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import { SwitchAuthTypeModal } from "./SwitchAuthTypeModal";

describe("SwitchAuthTypeModal", () => {
  it("names the server and the target auth type, and calls onCancel/onConfirm", async () => {
    const user = userEvent.setup();
    const onCancel = vi.fn();
    const onConfirm = vi.fn();
    render(
      <SwitchAuthTypeModal
        serverName="Jira"
        toType="none"
        onCancel={onCancel}
        onConfirm={onConfirm}
      />
    );

    expect(screen.getByRole("dialog")).toHaveAccessibleName("Switch authentication type?");
    expect(screen.getByText("Jira")).toBeInTheDocument();
    expect(screen.getByText("None")).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Cancel" }));
    expect(onCancel).toHaveBeenCalledTimes(1);

    await user.click(screen.getByRole("button", { name: "Continue (deletes connections)" }));
    expect(onConfirm).toHaveBeenCalledTimes(1);
  });

  it("labels a switch to a static API key correctly", () => {
    render(
      <SwitchAuthTypeModal
        serverName="Jira"
        toType="static"
        onCancel={vi.fn()}
        onConfirm={vi.fn()}
      />
    );
    expect(screen.getByText("Static API Key")).toBeInTheDocument();
  });
});
