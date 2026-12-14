/**
 * A closed row never builds its expanded arguments block.
 * chat-core's `traceEventArgumentsBlock` is wrapped in a spy around the real function.
 */
import type { TraceEventFrame } from "@collhive/types";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";

const blockSpy = vi.hoisted(() => vi.fn());

vi.mock("@collhive/chat-core", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@collhive/chat-core")>();
  blockSpy.mockImplementation(actual.traceEventArgumentsBlock);
  return { ...actual, traceEventArgumentsBlock: blockSpy };
});

import TracePanel from "./TracePanel";

const events = [1, 2, 3].map(
  (sequence): TraceEventFrame => ({
    type: "trace_event",
    event_type: "tool_called",
    sequence,
    actor: "subagent",
    payload: { tool: "fetch_page", arguments: { n: sequence } },
  })
);

describe("TracePanel - the arguments block is built only while open", () => {
  it("builds nothing for closed rows, only the opened row's block", async () => {
    const { rerender } = render(<TracePanel events={events} done={false} />);
    rerender(<TracePanel events={events} done={false} />);
    expect(blockSpy).not.toHaveBeenCalled();

    await userEvent.click(screen.getAllByRole("button", { name: "Show arguments" })[1]);
    expect(blockSpy).toHaveBeenCalled();
    for (const call of blockSpy.mock.calls) {
      expect((call[1] as { arguments: { n: number } }).arguments.n).toBe(2);
    }
  });
});
