/**
 * Tests for DataTable — headers/rows, sortable header cells
 * (click + aria-sort), pagination label/boundaries, loading/empty
 * states, and the optional kebab RowMenu column.
 */
import { act, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { DataTable } from "./DataTable";

interface Row {
  id: string;
  name: string;
  role: string;
}

const ROWS: Row[] = [
  { id: "1", name: "Dana Whitfield", role: "Marketing" },
  { id: "2", name: "Priya Nair", role: "Sales" },
];

const COLUMNS = [
  { key: "name", header: "User", sortable: true, render: (r: Row) => r.name },
  { key: "role", header: "Role", render: (r: Row) => r.role },
];

describe("DataTable", () => {
  it("a column's own className fully controls its cell's font-size/colour — no inline default beats it", () => {
    const columnsWithCustomCell = [
      ...COLUMNS,
      {
        key: "lastLogin",
        header: "Last login",
        className: "font-mono text-xs text-[var(--color-text-secondary)]",
        render: () => "Never",
      },
    ];
    render(
      <DataTable
        columns={columnsWithCustomCell}
        rows={ROWS}
        getRowId={(r) => r.id}
        page={1}
        pageSize={50}
        totalCount={2}
        onPageChange={vi.fn()}
      />
    );
    const cell = screen.getAllByText("Never")[0];
    // No inline style at all on this cell beyond structural padding/
    // alignment — font-size/colour come ENTIRELY from the className,
    // which an inline default would always have beaten.
    expect(cell.style.fontSize).toBe("");
    expect(cell.style.color).toBe("");
    expect(cell.className).toBe("font-mono text-xs text-[var(--color-text-secondary)]");
  });

  it("every row carries tabIndex={-1} on its own data-agent-id — programmatically focusable for focus_element, never Tab-reachable", () => {
    render(
      <DataTable
        columns={COLUMNS}
        rows={ROWS}
        getRowId={(r) => r.id}
        page={1}
        pageSize={50}
        totalCount={2}
        onPageChange={vi.fn()}
      />
    );
    const row = document.querySelector('[data-agent-id="1"]') as HTMLElement;
    expect(row).not.toBeNull();
    expect(row).toHaveAttribute("tabindex", "-1");

    // Focusable via a direct .focus() call (what the admin-assistant's
    // focus_element handler does)...
    row.focus();
    expect(document.activeElement).toBe(row);

    // ...but NOT part of the page's own forward-Tab sequence — jsdom
    // doesn't implement real Tab-order traversal, so this asserts the
    // contract the -1 value itself carries rather than simulating Tab.
    expect(row.tabIndex).toBe(-1);
  });

  it("a renderRowContent override row also carries tabIndex={-1} on its data-agent-id", () => {
    render(
      <DataTable
        columns={COLUMNS}
        rows={ROWS}
        getRowId={(r) => r.id}
        page={1}
        pageSize={50}
        totalCount={2}
        onPageChange={vi.fn()}
        renderRowContent={(r) => (r.id === "1" ? <span>overridden</span> : null)}
      />
    );
    const row = document.querySelector('[data-agent-id="1"]') as HTMLElement;
    expect(row).not.toBeNull();
    expect(row).toHaveAttribute("tabindex", "-1");
  });

  it("a column with no className falls back to the default cell styling", () => {
    render(
      <DataTable
        columns={COLUMNS}
        rows={ROWS}
        getRowId={(r) => r.id}
        page={1}
        pageSize={50}
        totalCount={2}
        onPageChange={vi.fn()}
      />
    );
    const cell = screen.getByText("Dana Whitfield").closest("td") as HTMLElement;
    expect(cell.className).toContain("text-sm");
  });

  it("renders column headers and row cells", () => {
    render(
      <DataTable
        columns={COLUMNS}
        rows={ROWS}
        getRowId={(r) => r.id}
        page={1}
        pageSize={50}
        totalCount={2}
        onPageChange={vi.fn()}
      />
    );
    expect(screen.getByRole("columnheader", { name: "User" })).toBeInTheDocument();
    expect(screen.getByText("Dana Whitfield")).toBeInTheDocument();
    expect(screen.getByText("Sales")).toBeInTheDocument();
  });

  it("clicking a sortable header calls onSortChange with its key, and aria-sort reflects state", () => {
    const onSortChange = vi.fn();
    render(
      <DataTable
        columns={COLUMNS}
        rows={ROWS}
        getRowId={(r) => r.id}
        sortKey="name"
        sortDirection="asc"
        onSortChange={onSortChange}
        page={1}
        pageSize={50}
        totalCount={2}
        onPageChange={vi.fn()}
      />
    );
    const userHeader = screen.getByRole("columnheader", { name: "User" });
    expect(userHeader).toHaveAttribute("aria-sort", "ascending");
    const roleHeader = screen.getByRole("columnheader", { name: "Role" });
    expect(roleHeader).not.toHaveAttribute("aria-sort");
    screen.getByRole("button", { name: "User" }).click();
    expect(onSortChange).toHaveBeenCalledWith("name");
  });

  it("renders the '1–N of Total' pagination label and disables boundaries", () => {
    render(
      <DataTable
        columns={COLUMNS}
        rows={ROWS}
        getRowId={(r) => r.id}
        page={1}
        pageSize={50}
        totalCount={2}
        onPageChange={vi.fn()}
      />
    );
    expect(screen.getByText("1–2 of 2")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Previous page" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Next page" })).toBeDisabled();
  });

  it("hideFooter suppresses the pagination footer entirely", () => {
    render(
      <DataTable
        columns={COLUMNS}
        rows={ROWS}
        getRowId={(r) => r.id}
        page={1}
        pageSize={50}
        totalCount={2}
        onPageChange={vi.fn()}
        hideFooter
      />
    );
    expect(screen.queryByText("1–2 of 2")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Previous page" })).not.toBeInTheDocument();
  });

  it("hideHeader suppresses the column-header row entirely", () => {
    render(
      <DataTable
        columns={COLUMNS}
        rows={ROWS}
        getRowId={(r) => r.id}
        page={1}
        pageSize={50}
        totalCount={2}
        onPageChange={vi.fn()}
        hideHeader
      />
    );
    expect(screen.queryByRole("columnheader", { name: "User" })).not.toBeInTheDocument();
    // The rows themselves are unaffected.
    expect(screen.getByText("Dana Whitfield")).toBeInTheDocument();
  });

  it("enables Next when there is a further page, and calls onPageChange", () => {
    const onPageChange = vi.fn();
    render(
      <DataTable
        columns={COLUMNS}
        rows={ROWS}
        getRowId={(r) => r.id}
        page={1}
        pageSize={1}
        totalCount={2}
        onPageChange={onPageChange}
      />
    );
    expect(screen.getByText("1–1 of 2")).toBeInTheDocument();
    const next = screen.getByRole("button", { name: "Next page" });
    expect(next).toBeEnabled();
    next.click();
    expect(onPageChange).toHaveBeenCalledWith(2);
  });

  it("shows a loading state instead of rows", () => {
    render(
      <DataTable
        columns={COLUMNS}
        rows={[]}
        getRowId={(r: Row) => r.id}
        page={1}
        pageSize={50}
        totalCount={0}
        onPageChange={vi.fn()}
        loading
      />
    );
    expect(screen.getByRole("status")).toHaveTextContent("Loading…");
  });

  it("shows the empty state with a message and optional action", () => {
    const onClear = vi.fn();
    render(
      <DataTable
        columns={COLUMNS}
        rows={[]}
        getRowId={(r: Row) => r.id}
        page={1}
        pageSize={50}
        totalCount={0}
        onPageChange={vi.fn()}
        emptyMessage="No users match these filters."
        emptyAction={{ label: "Clear filters", onClick: onClear }}
      />
    );
    expect(screen.getByText("No users match these filters.")).toBeInTheDocument();
    screen.getByRole("button", { name: "Clear filters" }).click();
    expect(onClear).toHaveBeenCalledTimes(1);
    expect(screen.getByText("0 of 0")).toBeInTheDocument();
  });

  it("renderBelowRow adds an extra full-width row beneath the matching row only", () => {
    render(
      <DataTable
        columns={COLUMNS}
        rows={ROWS}
        getRowId={(r) => r.id}
        page={1}
        pageSize={50}
        totalCount={2}
        onPageChange={vi.fn()}
        renderBelowRow={(r) => (r.id === "1" ? <span>Editing {r.name}</span> : null)}
      />
    );
    expect(screen.getByText("Editing Dana Whitfield")).toBeInTheDocument();
    expect(screen.queryByText("Editing Priya Nair")).not.toBeInTheDocument();
    // Dana Whitfield's own row cells still render — the band is IN
    // ADDITION to the row, not a replacement.
    expect(screen.getByText("Marketing")).toBeInTheDocument();
  });

  it("renderRowContent replaces the matching row's own cells entirely", () => {
    render(
      <DataTable
        columns={COLUMNS}
        rows={ROWS}
        getRowId={(r) => r.id}
        page={1}
        pageSize={50}
        totalCount={2}
        onPageChange={vi.fn()}
        renderRowContent={(r) => (r.id === "2" ? <span>Setup link for {r.name}</span> : null)}
      />
    );
    expect(screen.getByText("Setup link for Priya Nair")).toBeInTheDocument();
    // Priya Nair's own row cells are gone — replaced, not appended.
    expect(screen.queryByText("Sales")).not.toBeInTheDocument();
    // The other row is unaffected.
    expect(screen.getByText("Dana Whitfield")).toBeInTheDocument();
  });

  it("renders a trailing kebab RowMenu column when rowMenu is given", () => {
    const onDeactivate = vi.fn();
    render(
      <DataTable
        columns={COLUMNS}
        rows={ROWS}
        getRowId={(r) => r.id}
        page={1}
        pageSize={50}
        totalCount={2}
        onPageChange={vi.fn()}
        rowMenu={() => [{ label: "Deactivate", onSelect: onDeactivate }]}
        rowMenuLabel={(r) => `Actions for ${r.name}`}
      />
    );
    const trigger = screen.getByRole("button", { name: "Actions for Dana Whitfield" });
    fireEvent.click(trigger);
    fireEvent.click(screen.getByRole("menuitem", { name: "Deactivate" }));
    expect(onDeactivate).toHaveBeenCalledTimes(1);
  });

  describe('layout="fixed" + selectedRowId', () => {
    it("defaults to table-layout:auto and renders no colgroup, unchanged from before these props existed", () => {
      render(
        <DataTable
          columns={COLUMNS}
          rows={ROWS}
          getRowId={(r) => r.id}
          page={1}
          pageSize={50}
          totalCount={2}
          onPageChange={vi.fn()}
        />
      );
      const table = screen.getByRole("table");
      expect(table).toHaveStyle({ tableLayout: "auto" });
      expect(table.querySelector("colgroup")).toBeNull();
    });

    it('layout="fixed" sets table-layout:fixed and renders a <col> per column (+ one for the kebab, sized by rowMenuColumnWidth)', () => {
      const widthedColumns = [
        { ...COLUMNS[0], width: undefined },
        { ...COLUMNS[1], width: "64px" },
      ];
      render(
        <DataTable
          columns={widthedColumns}
          rows={ROWS}
          getRowId={(r) => r.id}
          page={1}
          pageSize={50}
          totalCount={2}
          onPageChange={vi.fn()}
          layout="fixed"
          rowMenu={() => [{ label: "Deactivate", onSelect: vi.fn() }]}
          rowMenuColumnWidth="40px"
        />
      );
      const table = screen.getByRole("table");
      expect(table).toHaveStyle({ tableLayout: "fixed" });
      const cols = table.querySelectorAll("colgroup col");
      expect(cols).toHaveLength(3); // name (no width) + role (64px) + kebab (40px)
      expect((cols[0] as HTMLElement).style.width).toBe("");
      expect(cols[1]).toHaveStyle({ width: "64px" });
      expect(cols[2]).toHaveStyle({ width: "40px" });
    });

    it("selectedRowId applies the same background wash as a hovered row, to exactly that row", () => {
      render(
        <DataTable
          columns={COLUMNS}
          rows={ROWS}
          getRowId={(r) => r.id}
          page={1}
          pageSize={50}
          totalCount={2}
          onPageChange={vi.fn()}
          selectedRowId="2"
        />
      );
      const selectedRow = screen.getByText("Priya Nair").closest("tr") as HTMLElement;
      const otherRow = screen.getByText("Dana Whitfield").closest("tr") as HTMLElement;
      expect(selectedRow.style.background).toContain("color-mix");
      expect(otherRow.style.background).toBe("");
    });

    it("omitting selectedRowId (the default) leaves every row's background alone", () => {
      render(
        <DataTable
          columns={COLUMNS}
          rows={ROWS}
          getRowId={(r) => r.id}
          page={1}
          pageSize={50}
          totalCount={2}
          onPageChange={vi.fn()}
        />
      );
      const row = screen.getByText("Priya Nair").closest("tr") as HTMLElement;
      expect(row.style.background).toBe("");
    });
  });

  it("scrolls sideways in its own frame, adds no tab stop before the row controls, and keeps the border on the frame", () => {
    render(
      <DataTable
        columns={COLUMNS}
        rows={ROWS}
        getRowId={(r) => r.id}
        page={1}
        pageSize={50}
        totalCount={2}
        onPageChange={() => {}}
      />
    );
    const frame = screen.getByTestId("data-table-frame");
    expect(frame.style.overflowX).toBe("auto");
    expect(frame.hasAttribute("tabindex")).toBe(false);
    expect(frame.style.border).not.toBe("");
    expect(frame).toContainElement(screen.getByRole("table"));
  });

  describe("keyboard reach of the frame", () => {
    afterEach(() => vi.unstubAllGlobals());

    function renderObserved(scrollWidth: number, clientWidth: number) {
      let trigger: () => void = () => {};
      class FakeResizeObserver {
        constructor(cb: () => void) {
          trigger = cb;
        }
        observe() {}
        disconnect() {}
      }
      vi.stubGlobal("ResizeObserver", FakeResizeObserver);
      let sw = scrollWidth;
      vi.spyOn(HTMLElement.prototype, "scrollWidth", "get").mockImplementation(() => sw);
      vi.spyOn(HTMLElement.prototype, "clientWidth", "get").mockReturnValue(clientWidth);
      render(
        <DataTable
          aria-label="Users"
          columns={COLUMNS}
          rows={ROWS}
          getRowId={(r) => r.id}
          page={1}
          pageSize={50}
          totalCount={2}
          onPageChange={() => {}}
        />
      );
      return {
        resize(next: number) {
          sw = next;
          act(() => trigger());
        },
      };
    }

    it("is a labelled, focusable region while the table is wider than the frame", () => {
      renderObserved(900, 300);
      const frame = screen.getByTestId("data-table-frame");
      expect(frame).toHaveAttribute("tabindex", "0");
      expect(frame).toHaveAttribute("role", "region");
      expect(frame).toHaveAttribute("aria-label", "Users");
    });

    it("adds no tab stop while the table fits, and follows a resize both ways", () => {
      const view = renderObserved(300, 300);
      const frame = screen.getByTestId("data-table-frame");
      expect(frame).not.toHaveAttribute("tabindex");
      expect(frame).not.toHaveAttribute("role");
      view.resize(900);
      expect(frame).toHaveAttribute("tabindex", "0");
      view.resize(300);
      expect(frame).not.toHaveAttribute("tabindex");
    });
  });

  it("renders the row menu popover outside the scroll frame, so the frame cannot clip it", () => {
    render(
      <DataTable
        columns={COLUMNS}
        rows={ROWS}
        getRowId={(r) => r.id}
        rowMenu={() => [{ label: "Deactivate", onSelect: () => {} }]}
        page={1}
        pageSize={50}
        totalCount={2}
        onPageChange={() => {}}
      />
    );
    fireEvent.click(screen.getAllByRole("button", { name: "Row actions" })[0]);
    const menu = screen.getByRole("menu");
    expect(screen.getByTestId("data-table-frame")).not.toContainElement(menu);
    expect(menu.style.position).toBe("fixed");
  });
});
