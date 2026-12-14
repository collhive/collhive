import { describe, expect, it, vi } from "vitest";
import { pollAutomationRunUntilTerminal } from "./pollAutomationRun";

function makeClient(responses: unknown[][]) {
  const listAutomationRuns = vi.fn();
  for (const r of responses) {
    listAutomationRuns.mockResolvedValueOnce(r);
  }
  return { listAutomationRuns } as unknown as {
    listAutomationRuns: typeof listAutomationRuns;
  };
}

describe("pollAutomationRunUntilTerminal", () => {
  it("resolves true immediately when the first poll already shows a new terminal run", async () => {
    const startedAfter = "2026-09-04T09:00:00.000Z";
    const client = makeClient([
      [
        {
          id: "run-1",
          started_at: "2026-09-04T09:00:01.000Z",
          status: "success",
        },
      ],
    ]);

    const result = await pollAutomationRunUntilTerminal(client, "auto-1", startedAfter, {
      intervalMs: 1,
      timeoutMs: 1000,
    });

    expect(result).toBe(true);
    expect(client.listAutomationRuns).toHaveBeenCalledWith("auto-1", { limit: 1 });
  });

  it("keeps polling while the new run is still 'running', then resolves true once terminal", async () => {
    const startedAfter = "2026-09-04T09:00:00.000Z";
    const client = makeClient([
      [{ id: "run-1", started_at: "2026-09-04T09:00:01.000Z", status: "running" }],
      [{ id: "run-1", started_at: "2026-09-04T09:00:01.000Z", status: "running" }],
      [{ id: "run-1", started_at: "2026-09-04T09:00:01.000Z", status: "success" }],
    ]);

    const result = await pollAutomationRunUntilTerminal(client, "auto-1", startedAfter, {
      intervalMs: 1,
      timeoutMs: 1000,
    });

    expect(result).toBe(true);
    expect(client.listAutomationRuns).toHaveBeenCalledTimes(3);
  });

  it("ignores a STALE prior run (started before startedAfter) and keeps polling", async () => {
    const startedAfter = "2026-09-04T09:00:00.000Z";
    const client = makeClient([
      // A terminal run, but from BEFORE the new run was started — must not
      // be mistaken for the new run's own completion (the mutation-proof
      // case: dropping the startedAfter comparison makes this resolve
      // true on the very first poll).
      [{ id: "old-run", started_at: "2026-09-04T08:00:00.000Z", status: "success" }],
      [{ id: "run-1", started_at: "2026-09-04T09:00:01.000Z", status: "success" }],
    ]);

    const result = await pollAutomationRunUntilTerminal(client, "auto-1", startedAfter, {
      intervalMs: 1,
      timeoutMs: 1000,
    });

    expect(result).toBe(true);
    expect(client.listAutomationRuns).toHaveBeenCalledTimes(2);
  });

  it("resolves false when the timeout elapses with no new terminal run", async () => {
    const startedAfter = "2026-09-04T09:00:00.000Z";
    const listAutomationRuns = vi
      .fn()
      .mockResolvedValue([
        { id: "run-1", started_at: "2026-09-04T09:00:01.000Z", status: "running" },
      ]);
    const client = { listAutomationRuns } as unknown as {
      listAutomationRuns: typeof listAutomationRuns;
    };

    const result = await pollAutomationRunUntilTerminal(client, "auto-1", startedAfter, {
      intervalMs: 5,
      timeoutMs: 20,
    });

    expect(result).toBe(false);
  });

  it("stops polling and resolves false once the signal aborts", async () => {
    const startedAfter = "2026-09-04T09:00:00.000Z";
    const controller = new AbortController();
    const listAutomationRuns = vi.fn().mockImplementation(() => {
      // Abort partway through, as if the component unmounted mid-poll.
      if (listAutomationRuns.mock.calls.length === 2) controller.abort();
      return Promise.resolve([
        { id: "run-1", started_at: "2026-09-04T09:00:01.000Z", status: "running" },
      ]);
    });
    const client = { listAutomationRuns } as unknown as {
      listAutomationRuns: typeof listAutomationRuns;
    };

    const result = await pollAutomationRunUntilTerminal(client, "auto-1", startedAfter, {
      intervalMs: 1,
      timeoutMs: 1000,
      signal: controller.signal,
    });

    expect(result).toBe(false);
    // The poll must not keep calling the client indefinitely after abort —
    // it stopped at (or immediately after) the call that triggered it.
    expect(listAutomationRuns.mock.calls.length).toBeLessThanOrEqual(3);
  });

  it("resolves false when the client throws", async () => {
    const client = {
      listAutomationRuns: vi.fn().mockRejectedValue(new Error("network")),
    } as unknown as { listAutomationRuns: () => Promise<unknown> };

    const result = await pollAutomationRunUntilTerminal(
      client as never,
      "auto-1",
      "2026-09-04T09:00:00.000Z",
      { intervalMs: 1, timeoutMs: 1000 }
    );

    expect(result).toBe(false);
  });
});
