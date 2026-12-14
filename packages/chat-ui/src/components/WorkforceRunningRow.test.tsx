import type { EmployeePersonaAutomation } from "@collhive/types";
import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { formatNextRunLabel } from "../scheduleFormat";
import WorkforceRunningRow from "./WorkforceRunningRow";

function auto(over: Partial<EmployeePersonaAutomation> = {}): EmployeePersonaAutomation {
  return {
    id: "a1",
    display_name: "Weekly Report",
    enabled: true,
    status: "active",
    next_run_at: new Date(Date.now() + 2 * 86_400_000).toISOString(),
    ...over,
  } as EmployeePersonaAutomation;
}

describe("WorkforceRunningRow", () => {
  it("shows the clock icon, the compact label, and the full text as title and name", () => {
    const a = auto();
    const label = formatNextRunLabel(a.next_run_at as string)!;
    render(<WorkforceRunningRow automation={a} onOpen={() => {}} />);
    expect(screen.getByTestId("next-run-icon")).toBeInTheDocument();
    expect(screen.getByText(label.short)).toBeInTheDocument();
    expect(screen.getByTitle(label.full)).toBeInTheDocument();
    expect(label.full).toMatch(/^Next run: /);
    expect(
      screen.getByRole("button", {
        name: `Open automation Weekly Report, next run ${label.when}`,
      })
    ).toBeInTheDocument();
  });

  it("paused has no icon and keeps the plain name", () => {
    render(
      <WorkforceRunningRow
        automation={auto({ enabled: false, status: "disabled", next_run_at: null })}
        onOpen={() => {}}
      />
    );
    expect(screen.getByText("paused")).toBeInTheDocument();
    expect(screen.queryByTestId("next-run-icon")).not.toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Open automation Weekly Report" })
    ).toBeInTheDocument();
  });

  it("an overdue run shows 'due' with the clock icon", () => {
    const a = auto({ next_run_at: new Date(Date.now() - 3600_000).toISOString() });
    render(<WorkforceRunningRow automation={a} onOpen={() => {}} />);
    expect(screen.getByText("due")).toBeInTheDocument();
    expect(screen.getByTestId("next-run-icon")).toBeInTheDocument();
    expect(screen.getByTitle(/^Next run: due since /)).toBeInTheDocument();
  });

  it("says 'needs approval' when a step has a tool its owner has not approved", () => {
    render(
      <WorkforceRunningRow automation={auto({ needs_tool_approval: true })} onOpen={() => {}} />
    );
    expect(screen.getByTestId("needs-tool-approval").textContent).toBe("needs approval");
    expect(
      screen.getByRole("button", { name: /Open automation Weekly Report.*needs tool approval$/ })
    ).toBeInTheDocument();
  });

  it("shows nothing extra when every tool is approved", () => {
    render(
      <WorkforceRunningRow automation={auto({ needs_tool_approval: false })} onOpen={() => {}} />
    );
    expect(screen.queryByTestId("needs-tool-approval")).not.toBeInTheDocument();
  });
});
