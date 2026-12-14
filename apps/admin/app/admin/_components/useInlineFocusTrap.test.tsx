/**
 * Tests for useInlineFocusTrap — mount-time focus (incl. the InlinePanel
 * "content over header" case), Tab/Shift+Tab wrapping, Escape invoking
 * the CURRENT handler, and
 * `contentReady` deferring initial focus for an async panel until its
 * real content exists.
 */
import { fireEvent, render, screen } from "@testing-library/react";
import { useRef, useState } from "react";
import { describe, expect, it, vi } from "vitest";
import { useInlineFocusTrap } from "./useInlineFocusTrap";

/** One flexible harness (lint:components forbids a second component in
 * this file) — `withContentRef` switches between the plain 3-button
 * case and the InlinePanel-shaped "header control before content" case. */
function Harness({
  onEscape,
  withContentRef = false,
  contentReady = true,
}: {
  onEscape?: () => void;
  withContentRef?: boolean;
  contentReady?: boolean;
}) {
  const containerRef = useRef<HTMLDivElement>(null);
  const contentRef = useRef<HTMLDivElement>(null);
  useInlineFocusTrap(containerRef, onEscape, withContentRef ? contentRef : undefined, contentReady);

  if (withContentRef) {
    return (
      <div ref={containerRef}>
        <button type="button">HeaderClose</button>
        <div ref={contentRef}>
          {contentReady ? (
            <>
              <input aria-label="Name" />
              <button type="button">Save</button>
            </>
          ) : (
            <span>Loading…</span>
          )}
        </div>
      </div>
    );
  }

  return (
    <div ref={containerRef}>
      <button type="button">First</button>
      <button type="button">Second</button>
      <button type="button">Last</button>
    </div>
  );
}

describe("useInlineFocusTrap", () => {
  it("focuses the first focusable control on mount", () => {
    render(<Harness onEscape={vi.fn()} />);
    expect(screen.getByRole("button", { name: "First" })).toHaveFocus();
  });

  it("focuses the first control inside initialFocusRef, not an earlier header control (InlinePanel's own Close-before-content layout)", () => {
    render(<Harness withContentRef />);
    expect(screen.getByLabelText("Name")).toHaveFocus();
  });

  it("Tab from the last control wraps to the first", () => {
    render(<Harness onEscape={vi.fn()} />);
    screen.getByRole("button", { name: "Last" }).focus();
    fireEvent.keyDown(screen.getByRole("button", { name: "Last" }), { key: "Tab" });
    expect(screen.getByRole("button", { name: "First" })).toHaveFocus();
  });

  it("Shift+Tab from the first control wraps to the last", () => {
    render(<Harness onEscape={vi.fn()} />);
    screen.getByRole("button", { name: "First" }).focus();
    fireEvent.keyDown(screen.getByRole("button", { name: "First" }), {
      key: "Tab",
      shiftKey: true,
    });
    expect(screen.getByRole("button", { name: "Last" })).toHaveFocus();
  });

  it("Escape calls onEscape", () => {
    const onEscape = vi.fn();
    render(<Harness onEscape={onEscape} />);
    fireEvent.keyDown(screen.getByRole("button", { name: "First" }), { key: "Escape" });
    expect(onEscape).toHaveBeenCalledTimes(1);
  });

  it("Escape calls the CURRENT onEscape, not the one captured at mount", () => {
    function Wrapper() {
      const [count, setCount] = useState(0);
      const calls: number[] = [];
      (Wrapper as unknown as { calls: number[] }).calls = calls;
      return (
        <>
          <Harness onEscape={() => calls.push(count)} />
          <button type="button" onClick={() => setCount((c) => c + 1)}>
            bump
          </button>
        </>
      );
    }
    render(<Wrapper />);
    fireEvent.click(screen.getByRole("button", { name: "bump" }));
    fireEvent.keyDown(screen.getByRole("button", { name: "First" }), { key: "Escape" });
    expect((Wrapper as unknown as { calls: number[] }).calls).toEqual([1]);
  });

  it("contentReady=false skips the initial-focus step entirely — never falls back to the header control", () => {
    render(<Harness withContentRef contentReady={false} />);
    expect(document.body).toHaveFocus();
    expect(screen.queryByRole("button", { name: "HeaderClose" })).not.toHaveFocus();
  });

  it("flipping contentReady from false to true re-runs the initial-focus step against the NOW-real content — the exact async-panel bug", () => {
    function AsyncHarness() {
      const [ready, setReady] = useState(false);
      return (
        <>
          <Harness withContentRef contentReady={ready} />
          <button type="button" onClick={() => setReady(true)}>
            finish loading
          </button>
        </>
      );
    }
    render(<AsyncHarness />);
    expect(screen.queryByLabelText("Name")).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "finish loading" }));

    expect(screen.getByLabelText("Name")).toHaveFocus();
  });

  it("contentReady defaults to true — every pre-existing caller's mount-time focus is unaffected", () => {
    render(<Harness withContentRef />);
    expect(screen.getByLabelText("Name")).toHaveFocus();
  });
});
