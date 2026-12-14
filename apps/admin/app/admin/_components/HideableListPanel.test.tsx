/**
 * Sociable tests for HideableListPanel.
 *
 * The cluster under test: HideableListPanel (no external seams — no fetch, no routing).
 * localStorage is handled by jsdom. No mocks needed.
 *
 * Behaviour verified:
 *   1. Renders expanded by default: header title + children visible.
 *   2. Hide button (ChevronLeft, aria-expanded=true) is present when expanded.
 *   3. Clicking Hide collapses the panel: children gone, Show button appears
 *      with aria-expanded=false.
 *   4. Clicking Show restores: children visible, Hide button reappears.
 *   5. Collapsed state is persisted to the given storageKey.
 *   6. Initial state is read from localStorage on mount.
 *   7. headerActions are rendered in the header when expanded.
 *   8. footer is rendered below the body when expanded.
 */

import { act, fireEvent, render, screen } from "@testing-library/react";
import { beforeEach, describe, expect, it } from "vitest";
import { HideableListPanel } from "./HideableListPanel";

function renderPanel({
  storageKey = "test_panel_collapsed",
  title = "Items",
  headerActions,
  children = <span>List content</span>,
  footer,
}: {
  storageKey?: string;
  title?: string;
  headerActions?: React.ReactNode;
  children?: React.ReactNode;
  footer?: React.ReactNode;
} = {}) {
  return render(
    <HideableListPanel
      storageKey={storageKey}
      title={title}
      headerActions={headerActions}
      footer={footer}
    >
      {children}
    </HideableListPanel>
  );
}

beforeEach(() => {
  localStorage.clear();
});

// ── 1. Expanded by default ─────────────────────────────────────────────────────

describe("HideableListPanel — expanded by default", () => {
  it("renders the title in the header", () => {
    renderPanel({ title: "Servers" });
    expect(screen.getByText("Servers")).toBeInTheDocument();
  });

  it("renders children when expanded", () => {
    renderPanel({ children: <span>My list</span> });
    expect(screen.getByText("My list")).toBeInTheDocument();
  });

  it("shows the Hide button with aria-expanded=true", () => {
    renderPanel({ title: "Items" });
    const hideBtn = screen.getByRole("button", { name: /hide items list/i });
    expect(hideBtn).toHaveAttribute("aria-expanded", "true");
  });

  it("does NOT show a Show button when expanded", () => {
    renderPanel({ title: "Items" });
    expect(screen.queryByRole("button", { name: /show items list/i })).not.toBeInTheDocument();
  });
});

// ── 2. Collapse on Hide ────────────────────────────────────────────────────────

describe("HideableListPanel — collapse", () => {
  it("hides children after clicking Hide", async () => {
    renderPanel({ title: "Items", children: <span>My list</span> });
    const hideBtn = screen.getByRole("button", { name: /hide items list/i });

    await act(async () => {
      fireEvent.click(hideBtn);
    });

    expect(screen.queryByText("My list")).not.toBeInTheDocument();
  });

  it("hides the title after clicking Hide", async () => {
    renderPanel({ title: "Items" });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /hide items list/i }));
    });
    expect(screen.queryByText("Items")).not.toBeInTheDocument();
  });

  it("shows the Show button with aria-expanded=false after collapsing", async () => {
    renderPanel({ title: "Items" });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /hide items list/i }));
    });
    const showBtn = screen.getByRole("button", { name: /show items list/i });
    expect(showBtn).toHaveAttribute("aria-expanded", "false");
  });

  it("hides headerActions after collapsing", async () => {
    renderPanel({
      title: "Items",
      headerActions: <button type="button">Add</button>,
    });
    expect(screen.getByRole("button", { name: "Add" })).toBeInTheDocument();

    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /hide items list/i }));
    });

    expect(screen.queryByRole("button", { name: "Add" })).not.toBeInTheDocument();
  });
});

// ── 3. Restore on Show ────────────────────────────────────────────────────────

describe("HideableListPanel — restore", () => {
  it("restores children after clicking Show", async () => {
    renderPanel({ title: "Items", children: <span>My list</span> });

    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /hide items list/i }));
    });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /show items list/i }));
    });

    expect(screen.getByText("My list")).toBeInTheDocument();
  });

  it("restores the Hide button after expanding", async () => {
    renderPanel({ title: "Items" });

    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /hide items list/i }));
    });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /show items list/i }));
    });

    expect(screen.getByRole("button", { name: /hide items list/i })).toBeInTheDocument();
  });
});

// ── 4. localStorage persistence ───────────────────────────────────────────────

describe("HideableListPanel — localStorage persistence", () => {
  it("writes '1' to storageKey when collapsed", async () => {
    renderPanel({ storageKey: "my_panel", title: "Items" });

    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /hide items list/i }));
    });

    expect(localStorage.getItem("my_panel")).toBe("1");
  });

  it("writes '0' to storageKey when re-expanded", async () => {
    renderPanel({ storageKey: "my_panel", title: "Items" });

    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /hide items list/i }));
    });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /show items list/i }));
    });

    expect(localStorage.getItem("my_panel")).toBe("0");
  });

  it("honours storageKey='1' on mount (starts collapsed)", () => {
    localStorage.setItem("my_panel", "1");
    renderPanel({ storageKey: "my_panel", title: "Items", children: <span>My list</span> });

    expect(screen.queryByText("My list")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: /show items list/i })).toBeInTheDocument();
  });

  it("honours storageKey='0' on mount (starts expanded)", () => {
    localStorage.setItem("my_panel", "0");
    renderPanel({ storageKey: "my_panel", title: "Items", children: <span>My list</span> });

    expect(screen.getByText("My list")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /hide items list/i })).toBeInTheDocument();
  });
});

// ── 5. Footer slot ────────────────────────────────────────────────────────────

describe("HideableListPanel — footer", () => {
  it("renders footer content when expanded", () => {
    renderPanel({ footer: <div>Footer content</div> });
    expect(screen.getByText("Footer content")).toBeInTheDocument();
  });

  it("hides footer content when collapsed", async () => {
    renderPanel({ title: "Items", footer: <div>Footer content</div> });

    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /hide items list/i }));
    });

    expect(screen.queryByText("Footer content")).not.toBeInTheDocument();
  });
});

// ── 6. headerActions slot ─────────────────────────────────────────────────────

describe("HideableListPanel — headerActions", () => {
  it("renders headerActions when expanded", () => {
    renderPanel({ headerActions: <button type="button">New Group</button> });
    expect(screen.getByRole("button", { name: "New Group" })).toBeInTheDocument();
  });
});
