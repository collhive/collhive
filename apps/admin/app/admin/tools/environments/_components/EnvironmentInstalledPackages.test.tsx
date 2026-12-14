/** The installed-versions block. Pure presentation. */
import { render, screen, within } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { EnvironmentInstalledPackages } from "./EnvironmentInstalledPackages";

describe("EnvironmentInstalledPackages", () => {
  it("lists each language's name and version", () => {
    render(
      <EnvironmentInstalledPackages
        installed={{
          pip: [
            { name: "numpy", version: "2.0.1" },
            { name: "pandas", version: "2.2.3" },
          ],
          npm: [{ name: "lodash", version: "4.17.21" }],
        }}
      />
    );
    const pip = screen.getByTestId("environment-installed-pip");
    expect(pip).toHaveTextContent("Python packages (2)");
    expect(within(pip).getByText("pandas 2.2.3")).toBeInTheDocument();
    expect(within(pip).getByText("numpy 2.0.1")).toBeInTheDocument();
    expect(screen.getByTestId("environment-installed-npm")).toHaveTextContent("lodash 4.17.21");
  });

  it("shows only the language that has packages", () => {
    render(
      <EnvironmentInstalledPackages installed={{ pip: [], npm: [{ name: "a", version: "1" }] }} />
    );
    expect(screen.queryByTestId("environment-installed-pip")).toBeNull();
    expect(screen.getByTestId("environment-installed-npm")).toBeInTheDocument();
  });

  it.each([null, undefined, { pip: [], npm: [] }])("renders nothing for %j", (installed) => {
    const { container } = render(<EnvironmentInstalledPackages installed={installed} />);
    expect(container).toBeEmptyDOMElement();
  });
});
