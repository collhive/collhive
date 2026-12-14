/**
 * Tests for StickySaveBar — dirty-state-aware Save/Cancel and the
 * "Unsaved changes" note.
 */
import { render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { StickySaveBar } from "./StickySaveBar";

describe("StickySaveBar", () => {
  it("disables Save/Cancel and hides the note when not dirty", () => {
    render(<StickySaveBar dirty={false} onCancel={vi.fn()} onSave={vi.fn()} />);
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Cancel" })).toBeDisabled();
    expect(screen.queryByText("Unsaved changes")).not.toBeInTheDocument();
  });

  it("enables Save/Cancel and shows the note when dirty", () => {
    render(<StickySaveBar dirty onCancel={vi.fn()} onSave={vi.fn()} />);
    expect(screen.getByRole("button", { name: "Save" })).toBeEnabled();
    expect(screen.getByRole("button", { name: "Cancel" })).toBeEnabled();
    expect(screen.getByText("Unsaved changes")).toBeInTheDocument();
  });

  it("calls onSave/onCancel when clicked", () => {
    const onSave = vi.fn();
    const onCancel = vi.fn();
    render(<StickySaveBar dirty onCancel={onCancel} onSave={onSave} />);
    screen.getByRole("button", { name: "Save" }).click();
    screen.getByRole("button", { name: "Cancel" }).click();
    expect(onSave).toHaveBeenCalledTimes(1);
    expect(onCancel).toHaveBeenCalledTimes(1);
  });

  it("shows Saving… and disables Save while saving", () => {
    render(<StickySaveBar dirty saving onCancel={vi.fn()} onSave={vi.fn()} />);
    expect(screen.getByRole("button", { name: "Saving…" })).toBeDisabled();
  });

  it("keeps the aria-live region mounted even when not dirty — only its TEXT toggles", () => {
    // A screen reader needs the live region present BEFORE its content
    // changes to announce the change; conditionally mounting the whole
    // element on the same render `dirty` flips true can go unannounced.
    const { rerender } = render(
      <StickySaveBar dirty={false} onCancel={vi.fn()} onSave={vi.fn()} />
    );
    const liveRegion = document.querySelector('[aria-live="polite"]');
    expect(liveRegion).not.toBeNull();
    expect(liveRegion).toHaveTextContent("");

    rerender(<StickySaveBar dirty onCancel={vi.fn()} onSave={vi.fn()} />);
    // Same element identity, only its text content changed.
    expect(document.querySelector('[aria-live="polite"]')).toBe(liveRegion);
    expect(liveRegion).toHaveTextContent("Unsaved changes");
  });
});

describe("StickySaveBar — cancelAlwaysEnabled", () => {
  it("keeps Cancel enabled on a clean edit-mode form when cancelAlwaysEnabled is set — Save still gated on dirty", () => {
    render(<StickySaveBar dirty={false} onCancel={vi.fn()} onSave={vi.fn()} cancelAlwaysEnabled />);
    expect(screen.getByRole("button", { name: "Cancel" })).toBeEnabled();
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
  });

  it("still disables Cancel while saving even with cancelAlwaysEnabled — no navigating away mid-request", () => {
    render(
      <StickySaveBar dirty={false} saving onCancel={vi.fn()} onSave={vi.fn()} cancelAlwaysEnabled />
    );
    expect(screen.getByRole("button", { name: "Cancel" })).toBeDisabled();
  });

  it("defaults to false — Cancel stays dirty-gated for every existing caller that doesn't pass it", () => {
    render(<StickySaveBar dirty={false} onCancel={vi.fn()} onSave={vi.fn()} />);
    expect(screen.getByRole("button", { name: "Cancel" })).toBeDisabled();
  });
});

describe('StickySaveBar — mode="create"', () => {
  it("is always submittable — no dirty gate — and stays that way regardless of `dirty`", () => {
    render(<StickySaveBar mode="create" onCancel={vi.fn()} onSave={vi.fn()} />);
    expect(screen.getByRole("button", { name: "Save" })).toBeEnabled();
    expect(screen.getByRole("button", { name: "Cancel" })).toBeEnabled();

    // Passing `dirty` in create mode is a no-op — it's simply ignored.
    render(<StickySaveBar mode="create" dirty={false} onCancel={vi.fn()} onSave={vi.fn()} />);
    expect(screen.getAllByRole("button", { name: "Save" }).at(-1)).toBeEnabled();
  });

  it("disables Save/Cancel only while saving, not for any dirty-related reason", () => {
    render(<StickySaveBar mode="create" saving onCancel={vi.fn()} onSave={vi.fn()} />);
    expect(screen.getByRole("button", { name: "Saving…" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Cancel" })).toBeDisabled();
  });

  it("has no default note — the aria-live region is empty unless the caller passes one", () => {
    render(<StickySaveBar mode="create" onCancel={vi.fn()} onSave={vi.fn()} />);
    expect(document.querySelector('[aria-live="polite"]')).toHaveTextContent("");
  });

  it("shows the caller's own note text, and its own save/cancel labels", () => {
    render(
      <StickySaveBar
        mode="create"
        note="Nothing is created until you press Create."
        saveLabel="Create user"
        savingLabel="Creating…"
        onCancel={vi.fn()}
        onSave={vi.fn()}
      />
    );
    expect(screen.getByText("Nothing is created until you press Create.")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Create user" })).toBeInTheDocument();
  });

  it("validates on click, not before — the caller's onSave runs even with nothing filled in", () => {
    const onSave = vi.fn();
    render(<StickySaveBar mode="create" onCancel={vi.fn()} onSave={onSave} />);
    screen.getByRole("button", { name: "Save" }).click();
    expect(onSave).toHaveBeenCalledTimes(1);
  });

  it("renders a note-only bar with no buttons when onSave/onCancel are both omitted", () => {
    render(<StickySaveBar mode="create" note="Nothing is created until you press Register." />);
    expect(screen.getByText("Nothing is created until you press Register.")).toBeInTheDocument();
    expect(screen.queryByRole("button")).not.toBeInTheDocument();
  });
});
