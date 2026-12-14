/**
 * Tests for StatusBadge — renders the correct label for known and unknown statuses.
 */
import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { StatusBadge } from "./StatusBadge";

describe("StatusBadge", () => {
  it.each([
    ["success", "Success"],
    ["error", "Error"],
    ["rbac_denied", "RBAC Denied"],
    ["skill_unavailable", "Skill Unavailable"],
    ["policy_blocked", "Policy Blocked"],
    ["clarification_requested", "Clarification"],
    ["confirmed", "Confirmed"],
    ["rejected", "Rejected"],
    ["failed", "Failed"],
    ["pending", "Pending"],
  ])("renders label '%s' for status '%s'", (status, label) => {
    render(<StatusBadge status={status} />);
    expect(screen.getByText(label)).toBeInTheDocument();
  });

  it("renders the raw status string for unknown statuses", () => {
    render(<StatusBadge status="unknown_custom_status" />);
    expect(screen.getByText("unknown_custom_status")).toBeInTheDocument();
  });

  // Error/rbac_denied/failed must read the
  // --color-error-on-elevated token, not --color-error — see this
  // component's own header comment for the double-nested-wash contrast
  // failure (4.23-4.25:1 in dark) this guards against.
  it.each([
    "error",
    "rbac_denied",
    "failed",
  ])("status '%s' reads --color-error-on-elevated, not --color-error", (status) => {
    render(<StatusBadge status={status} />);
    const badge = screen.getByText(
      status === "rbac_denied" ? "RBAC Denied" : status === "failed" ? "Failed" : "Error"
    );
    expect(badge.style.color).toBe("var(--color-error-on-elevated)");
  });
});
