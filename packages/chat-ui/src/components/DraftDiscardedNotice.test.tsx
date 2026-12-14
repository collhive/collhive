/**
 * The "Draft discarded · Undo" notice reports its hold (pointer over
 * Undo, focus moved there by the employee) and lets it go when it unmounts.
 */
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import DraftDiscardedNotice from "./DraftDiscardedNotice";

afterEach(cleanup);

describe("DraftDiscardedNotice", () => {
  it("releases a hold that is still on when it unmounts", () => {
    const onHold = vi.fn();
    const { unmount } = render(<DraftDiscardedNotice onUndo={() => {}} onHold={onHold} />);
    fireEvent.mouseEnter(screen.getByTestId("draft-undo"));
    expect(onHold).toHaveBeenLastCalledWith(true);
    unmount();
    expect(onHold).toHaveBeenLastCalledWith(false);
  });

  it("reports nothing on unmount when no hold began", () => {
    const onHold = vi.fn();
    const { unmount } = render(<DraftDiscardedNotice onUndo={() => {}} onHold={onHold} />);
    unmount();
    expect(onHold).not.toHaveBeenCalled();
  });
});
