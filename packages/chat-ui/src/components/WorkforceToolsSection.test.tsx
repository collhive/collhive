import { fireEvent, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { getSetting } from "../localUserSettings";
import WorkforceToolsSection from "./WorkforceToolsSection";

const SERVERS = [
  {
    mcp_server_id: "s1",
    display_name: "GitHub",
    tools: [
      { name: "open_pr", description: null, restricted: true },
      { name: "search", description: "Search code", restricted: false },
    ],
  },
];

beforeEach(() => window.localStorage.clear());
afterEach(() => vi.restoreAllMocks());

function toggle() {
  return screen.getByRole("button", { name: /tools/i });
}

describe("WorkforceToolsSection", () => {
  it("is collapsed by default: the list is hidden and the toggle says so", () => {
    render(<WorkforceToolsSection personaId="p1" servers={SERVERS} />);
    expect(toggle().getAttribute("aria-expanded")).toBe("false");
    expect(screen.getByTestId("workforce-tools-list").hidden).toBe(true);
    expect(toggle().getAttribute("aria-controls")).toBe(
      screen.getByTestId("workforce-tools-list").id
    );
  });

  it("expands on click, listing tools by server and marking restricted ones", async () => {
    render(<WorkforceToolsSection personaId="p1" servers={SERVERS} />);
    await userEvent.click(toggle());
    expect(toggle().getAttribute("aria-expanded")).toBe("true");
    const section = screen.getByTestId("workforce-tools");
    expect(screen.getByTestId("workforce-tools-list").hidden).toBe(false);
    expect(section.textContent).toContain("GitHub");
    expect(section.textContent).toContain("open_pr (restricted)");
    expect(screen.getByTitle("Search code").textContent).toContain("search");
    await userEvent.click(toggle());
    expect(screen.getByTestId("workforce-tools-list").hidden).toBe(true);
  });

  it("is operable from the keyboard", async () => {
    render(<WorkforceToolsSection personaId="p1" servers={SERVERS} />);
    await userEvent.tab();
    expect(document.activeElement).toBe(toggle());
    await userEvent.keyboard("{Enter}");
    expect(toggle().getAttribute("aria-expanded")).toBe("true");
    await userEvent.keyboard(" ");
    expect(toggle().getAttribute("aria-expanded")).toBe("false");
  });

  it("shows a focus ring on keyboard focus (brand token outline)", async () => {
    render(<WorkforceToolsSection personaId="p1" servers={SERVERS} />);
    expect(toggle().style.outline).toBe("none");
    await userEvent.tab();
    expect(toggle().style.outline).toContain("var(--color-accent-text)");
    fireEvent.blur(toggle());
    expect(toggle().style.outline).toBe("none");
  });

  it("shows no focus ring after a mouse click, but does once a key is pressed", async () => {
    render(<WorkforceToolsSection personaId="p1" servers={SERVERS} />);
    await userEvent.click(toggle());
    expect(toggle().style.outline).toBe("none");
    await userEvent.keyboard(" ");
    expect(toggle().style.outline).toContain("var(--color-accent-text)");
  });

  it("remembers the choice per persona across a remount", async () => {
    const first = render(<WorkforceToolsSection personaId="p1" servers={SERVERS} />);
    await userEvent.click(toggle());
    first.unmount();

    render(<WorkforceToolsSection personaId="p1" servers={SERVERS} />);
    expect(toggle().getAttribute("aria-expanded")).toBe("true");
  });

  it("does not leak one persona's choice to another", async () => {
    const first = render(<WorkforceToolsSection personaId="p1" servers={SERVERS} />);
    await userEvent.click(toggle());
    first.unmount();
    render(<WorkforceToolsSection personaId="p2" servers={SERVERS} />);
    expect(toggle().getAttribute("aria-expanded")).toBe("false");
  });

  it("forgets the choice once collapsed again", async () => {
    const first = render(<WorkforceToolsSection personaId="p1" servers={SERVERS} />);
    await userEvent.click(toggle());
    expect(getSetting("expandedPersonaTools")?.p1).toBe(true);
    await userEvent.click(toggle());
    expect(getSetting("expandedPersonaTools") ?? {}).not.toHaveProperty("p1");
    expect(window.localStorage.getItem("collhive.user-settings") ?? "").not.toContain("p1");
    first.unmount();
    render(<WorkforceToolsSection personaId="p1" servers={SERVERS} />);
    expect(toggle().getAttribute("aria-expanded")).toBe("false");
  });

  it("treats an unreadable or garbage stored value as collapsed", () => {
    window.localStorage.setItem("collhive.user-settings", "{not json");
    render(<WorkforceToolsSection personaId="p1" servers={SERVERS} />);
    expect(toggle().getAttribute("aria-expanded")).toBe("false");
  });

  it("still toggles when storage throws on read and write", async () => {
    vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => {
      throw new Error("denied");
    });
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new Error("quota");
    });
    render(<WorkforceToolsSection personaId="p1" servers={SERVERS} />);
    expect(toggle().getAttribute("aria-expanded")).toBe("false");
    await userEvent.click(toggle());
    expect(toggle().getAttribute("aria-expanded")).toBe("true");
  });

  it("renders nothing when the persona attaches no server", () => {
    const { container } = render(<WorkforceToolsSection personaId="p1" servers={[]} />);
    expect(container.innerHTML).toBe("");
  });
});
