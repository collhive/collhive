/**
 * A sandbox's background processes on its View page: each daemon's state, start count, restarts,
 * exit code and log; Restart background processes (a plain confirm that calls the API and
 * refreshes the page); nothing for a sandbox without daemons.
 */
import type { EnvironmentSessionDetail } from "@collhive/types";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import { SandboxDaemons } from "./SandboxDaemons";

const restart = vi.fn();
vi.mock("@/lib/client", () => ({
  useClient: () => ({ admin: { restartEnvironmentSessionDaemons: restart } }),
}));

function detail(daemons: unknown): EnvironmentSessionDetail {
  return {
    id: "s1",
    environment: { id: "e1", display_name: "Browser" },
    user: { id: "u1", display_name: "Ada" },
    started_at: "2026-12-28T10:00:00Z",
    status: "running",
    live: { daemons },
  } as unknown as EnvironmentSessionDetail;
}

const DAEMONS = [
  {
    name: "browser",
    state: "ready",
    generation: 2,
    restart_count: 1,
    last_exit_code: 137,
    log_tail: "listening on 9222\n",
  },
  {
    name: "sidecar",
    state: "exhausted",
    generation: 5,
    restart_count: 4,
    last_exit_code: 1,
    log_tail: "",
  },
];

describe("SandboxDaemons", () => {
  it("shows nothing for a sandbox without background processes", () => {
    const { container } = render(<SandboxDaemons detail={detail(null)} onRestarted={() => {}} />);
    expect(container).toBeEmptyDOMElement();
  });

  it("lists each daemon with its state and numbers and shows its log on request", async () => {
    const user = userEvent.setup();
    render(<SandboxDaemons detail={detail(DAEMONS)} onRestarted={() => {}} />);
    const browser = screen.getByTestId("sandbox-daemon-browser");
    expect(browser).toHaveTextContent("Ready");
    expect(browser).toHaveTextContent("start 2 · 1 restart · last exit code 137");
    expect(screen.getByTestId("sandbox-daemon-sidecar")).toHaveTextContent("Out of restarts");
    expect(screen.queryByTestId("sandbox-daemon-log-browser")).not.toBeInTheDocument();
    await user.click(
      screen.getByTestId("sandbox-daemon-browser").querySelector("button") as HTMLElement
    );
    expect(screen.getByTestId("sandbox-daemon-log-browser")).toHaveTextContent("listening on 9222");
  });

  it("restarts after the confirm and tells the page to refresh", async () => {
    restart.mockResolvedValue({ id: "s1", daemons: DAEMONS });
    const onRestarted = vi.fn();
    const user = userEvent.setup();
    render(<SandboxDaemons detail={detail(DAEMONS)} onRestarted={onRestarted} />);
    await user.click(screen.getByRole("button", { name: "Restart background processes" }));
    expect(restart).not.toHaveBeenCalled();
    await user.click(screen.getByRole("button", { name: "Restart" }));
    await waitFor(() => expect(onRestarted).toHaveBeenCalledTimes(1));
    expect(restart).toHaveBeenCalledWith("s1");
  });

  it("shows the server's refusal and does not refresh", async () => {
    restart.mockRejectedValue(
      Object.assign(new Error("The sandbox is not running."), { status: 409 })
    );
    const onRestarted = vi.fn();
    const user = userEvent.setup();
    render(<SandboxDaemons detail={detail(DAEMONS)} onRestarted={onRestarted} />);
    await user.click(screen.getByRole("button", { name: "Restart background processes" }));
    await user.click(screen.getByRole("button", { name: "Restart" }));
    expect(await screen.findByTestId("restart-sandbox-daemons-error")).toBeInTheDocument();
    expect(onRestarted).not.toHaveBeenCalled();
  });
});
