/**
 * The "Starting «…» environment…" lines in the real
 * MessageBubble, against hand-built `Turn` fixtures.
 */
import type { Turn } from "@collhive/chat-core";
import { render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import MessageBubble from "./MessageBubble";

function turn(overrides: Partial<Turn> = {}): Turn {
  return {
    id: "turn-1",
    userText: "render the scene",
    traceEvents: [],
    responseText: "",
    errorDetail: null,
    status: "pending",
    persona: null,
    consentState: null,
    credentialState: null,
    ...overrides,
  };
}

function bubble(t: Turn, detailedView = false) {
  return (
    <MessageBubble
      turn={t}
      detailedView={detailedView}
      appDisplayName="Acme Assistant"
      popupCount={0}
      onInlineConnect={vi.fn()}
    />
  );
}

describe("EnvironmentStartLines", () => {
  it("shows a muted starting line, one per environment, whatever the Detailed view", () => {
    for (const detailed of [false, true]) {
      const { unmount } = render(
        bubble(
          turn({
            environmentStarts: [
              { key: "Blender", environment: "Blender", state: "starting" },
              { key: "Python", environment: "Python", state: "starting" },
            ],
          }),
          detailed
        )
      );
      const lines = screen.getAllByTestId("environment-start-line");
      expect(lines.map((l) => l.textContent)).toEqual([
        "Starting «Blender» environment…",
        "Starting «Python» environment…",
      ]);
      unmount();
    }
  });

  it("shows the failure message as the line", () => {
    render(
      bubble(
        turn({
          environmentStarts: [
            { key: "Blender", environment: "Blender", state: "failed", message: "No capacity." },
          ],
        })
      )
    );
    const line = screen.getByTestId("environment-start-line");
    expect(line.textContent).toBe("No capacity.");
    expect(line.getAttribute("data-state")).toBe("failed");
  });

  it("renders no line when nothing is starting, and none once the turn ended", () => {
    const { rerender } = render(bubble(turn()));
    expect(screen.queryByTestId("environment-start-line")).toBeNull();
    rerender(
      bubble(
        turn({
          status: "done",
          responseText: "ok",
          environmentStarts: [{ key: "Blender", environment: "Blender", state: "starting" }],
        })
      )
    );
    expect(screen.queryByTestId("environment-start-line")).toBeNull();
    expect(screen.queryByTestId("environment-start-lines")).toBeNull();
  });

  it("announces through a polite live region that already exists when the line arrives, and keeps the same node on re-render", () => {
    const { rerender } = render(bubble(turn()));
    const region = screen.getByTestId("environment-start-lines");
    expect(region.getAttribute("aria-live")).toBe("polite");
    expect(region.textContent).toBe("");

    const starting = turn({
      environmentStarts: [{ key: "Blender", environment: "Blender", state: "starting" }],
    });
    rerender(bubble(starting));
    expect(screen.getByTestId("environment-start-lines")).toBe(region);
    const line = screen.getByTestId("environment-start-line");
    expect(region.textContent).toBe("Starting «Blender» environment…");

    // An unrelated re-render (streamed text) neither re-creates nor changes it.
    rerender(bubble({ ...starting, responseText: "Working on it" }));
    expect(screen.getByTestId("environment-start-line")).toBe(line);
    expect(region.textContent).toBe("Starting «Blender» environment…");
  });
});
