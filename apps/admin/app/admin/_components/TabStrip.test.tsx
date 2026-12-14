/**
 * TabStrip — a WAI-ARIA tab list: `tablist` / `tab` roles, only
 * the selected tab in the Tab order, Left / Right (wrapping) / Home / End move
 * focus and selection together, each tab names its panel, a marked tab says
 * it has unsaved changes.
 */
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useState } from "react";
import { describe, expect, it, vi } from "vitest";
import { TabStrip, type TabStripItem } from "./TabStrip";

const TABS: TabStripItem[] = [
  { key: "a", label: "Alpha" },
  { key: "b", label: "Beta", marked: true },
  { key: "c", label: "Gamma" },
];

function Harness({ onSelect }: { onSelect?: (key: string) => void }) {
  const [selected, setSelected] = useState("a");
  return (
    <TabStrip
      aria-label="Letters"
      idPrefix="t"
      tabs={TABS}
      selected={selected}
      onSelect={(key) => {
        onSelect?.(key);
        setSelected(key);
      }}
    />
  );
}

describe("TabStrip", () => {
  it("is a tablist of tabs, one selected and in the Tab order", () => {
    render(<Harness />);
    expect(screen.getByRole("tablist", { name: "Letters" })).toBeInTheDocument();
    const tabs = screen.getAllByRole("tab");
    expect(tabs.map((t) => t.getAttribute("aria-selected"))).toEqual(["true", "false", "false"]);
    expect(tabs.map((t) => t.getAttribute("tabindex"))).toEqual(["0", "-1", "-1"]);
    // Each tab names the panel the page gives `id="t-panel-<key>"`.
    expect(tabs[1]).toHaveAttribute("aria-controls", "t-panel-b");
    expect(tabs[1]).toHaveAttribute("id", "t-tab-b");
  });

  it("selects on click", async () => {
    const onSelect = vi.fn();
    render(<Harness onSelect={onSelect} />);
    await userEvent.setup().click(screen.getByRole("tab", { name: /Gamma/ }));
    expect(onSelect).toHaveBeenCalledWith("c");
    expect(screen.getByRole("tab", { name: /Gamma/ })).toHaveAttribute("aria-selected", "true");
  });

  it("moves with Left / Right (wrapping), Home and End; selection follows focus", async () => {
    const user = userEvent.setup();
    render(<Harness />);
    screen.getByRole("tab", { name: /Alpha/ }).focus();
    await user.keyboard("{ArrowLeft}");
    expect(screen.getByRole("tab", { name: /Gamma/ })).toHaveFocus();
    expect(screen.getByRole("tab", { name: /Gamma/ })).toHaveAttribute("aria-selected", "true");
    await user.keyboard("{ArrowRight}");
    expect(screen.getByRole("tab", { name: /Alpha/ })).toHaveFocus();
    await user.keyboard("{End}");
    expect(screen.getByRole("tab", { name: /Gamma/ })).toHaveFocus();
    await user.keyboard("{Home}");
    expect(screen.getByRole("tab", { name: /Alpha/ })).toHaveFocus();
    await user.keyboard("{ArrowRight}{ArrowRight}");
    expect(screen.getByRole("tab", { name: /Gamma/ })).toHaveAttribute("aria-selected", "true");
  });

  it("says a marked tab has unsaved changes", () => {
    render(<Harness />);
    expect(screen.getByRole("tab", { name: "Beta, unsaved changes" })).toBeInTheDocument();
    expect(screen.getByRole("tab", { name: "Alpha" })).toBeInTheDocument();
  });

  it("says a tab with an error has errors", () => {
    render(
      <TabStrip
        aria-label="Letters"
        idPrefix="t"
        tabs={[
          { key: "a", label: "Alpha", error: true },
          { key: "b", label: "Beta" },
        ]}
        selected="b"
        onSelect={() => {}}
      />
    );
    expect(screen.getByRole("tab", { name: "Alpha, has errors" })).toBeInTheDocument();
    expect(screen.getByRole("tab", { name: "Beta" })).toBeInTheDocument();
  });
});
