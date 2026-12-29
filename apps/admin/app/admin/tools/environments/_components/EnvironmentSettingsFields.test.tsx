/**
 * The workspace settings of a workspace that takes secrets: the Exec tool switch is off and
 * cannot be turned on, and the page says why. No seams: a pure presentational component.
 */
import { render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import {
  EMPTY_ENVIRONMENT_DRAFT,
  newTool,
  WORKSPACE_TAKES_SECRETS_NOTICE,
} from "@/lib/executionEnvironments";
import { EnvironmentSettingsFields } from "./EnvironmentSettingsFields";

function draft(withSecret: boolean) {
  const base = EMPTY_ENVIRONMENT_DRAFT();
  const tool = {
    ...newTool(),
    storedSchema: withSecret
      ? { type: "object", properties: { password: { type: "string", "x-collhive-secret": true } } }
      : { type: "object", properties: { path: { type: "string" } } },
  };
  return { ...base, execToolEnabled: true, tools: [tool] };
}

describe("EnvironmentSettingsFields — a workspace that takes secrets", () => {
  it("turns the Exec tool off, locks it and says why", () => {
    render(<EnvironmentSettingsFields draft={draft(true)} errors={{}} onChange={vi.fn()} />);
    const toggle = screen.getByRole("switch", { name: "Exec tool" });
    expect(toggle).toBeDisabled();
    expect(toggle).toHaveAttribute("aria-checked", "false");
    expect(screen.getByTestId("environment-secrets-note")).toHaveTextContent(
      WORKSPACE_TAKES_SECRETS_NOTICE
    );
    expect(WORKSPACE_TAKES_SECRETS_NOTICE).toBe(
      "The command tool, file writing and helpers are off because this workspace takes secrets."
    );
  });

  it("leaves the switch alone when no tool takes a secret", () => {
    render(<EnvironmentSettingsFields draft={draft(false)} errors={{}} onChange={vi.fn()} />);
    const toggle = screen.getByRole("switch", { name: "Exec tool" });
    expect(toggle).toBeEnabled();
    expect(toggle).toHaveAttribute("aria-checked", "true");
    expect(screen.queryByTestId("environment-secrets-note")).toBeNull();
  });
});
