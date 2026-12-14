/**
 * The "Python and Node.js" card: the checkboxes, the lists they
 * reveal, the "added for ..." prerequisites, the install-scripts switch, the
 * confirmation before unchecking a box whose list is not empty, and the
 * per-entry messages. A controlled wrapper stands in for the form's draft.
 */
import { fireEvent, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useState } from "react";
import { describe, expect, it } from "vitest";
import {
  EMPTY_ENVIRONMENT_DRAFT,
  type EnvironmentDraft,
  type EnvironmentErrors,
  newPackage,
  validateEnvironmentDraft,
} from "@/lib/executionEnvironments";
import { LanguagePackagesCard } from "./LanguagePackagesCard";

let last: EnvironmentDraft = EMPTY_ENVIRONMENT_DRAFT();

function Harness({
  initial,
  errors,
}: {
  initial: Partial<EnvironmentDraft>;
  errors?: EnvironmentErrors;
}) {
  const [draft, setDraft] = useState({ ...EMPTY_ENVIRONMENT_DRAFT(), ...initial });
  last = draft;
  const shown = errors ?? validateEnvironmentDraft(draft);
  return (
    <LanguagePackagesCard
      draft={draft}
      errors={shown}
      onChange={(patch) => setDraft((d) => ({ ...d, ...patch }))}
    />
  );
}

const python = () => screen.getByRole("checkbox", { name: "Python" });
const node = () => screen.getByRole("checkbox", { name: "Node.js" });

describe("LanguagePackagesCard", () => {
  it("starts with both boxes off and nothing revealed", () => {
    render(<Harness initial={{}} />);
    expect(python()).not.toBeChecked();
    expect(node()).not.toBeChecked();
    expect(screen.queryByTestId("environment-python-section")).toBeNull();
    expect(screen.queryByTestId("environment-node-section")).toBeNull();
    expect(screen.queryByText("Allow install scripts")).toBeNull();
  });

  it("checking Python reveals the pip list and what is added for it", async () => {
    const user = userEvent.setup();
    render(<Harness initial={{}} />);
    await user.click(python());
    expect(last.pythonEnabled).toBe(true);
    expect(screen.getByTestId("environment-python-added")).toHaveTextContent(
      "Added for Python: python3, python3-venv"
    );
    expect(screen.getByRole("button", { name: /Add pip package/ })).toBeInTheDocument();
    expect(screen.queryByTestId("environment-node-section")).toBeNull();
  });

  it("checking Node.js reveals the npm list and what is added for it", async () => {
    const user = userEvent.setup();
    render(<Harness initial={{}} />);
    await user.click(node());
    expect(last.nodeEnabled).toBe(true);
    expect(screen.getByTestId("environment-node-added")).toHaveTextContent(
      "Added for Node.js: nodejs, npm"
    );
    await user.click(screen.getByRole("button", { name: /Add npm package/ }));
    expect(last.npmPackages).toHaveLength(1);
  });

  it("shows the install-scripts switch while either box is checked, off by default", async () => {
    const user = userEvent.setup();
    render(<Harness initial={{}} />);
    await user.click(node());
    const toggle = screen.getByRole("switch", { name: "Allow install scripts" });
    expect(toggle).not.toBeChecked();
    expect(screen.getByTestId("environment-install-scripts-note")).toHaveTextContent(
      "npm runs no install scripts and pip installs prebuilt wheels only"
    );
    await user.click(toggle);
    expect(last.allowInstallScripts).toBe(true);
    await user.click(node());
    expect(screen.queryByRole("switch", { name: "Allow install scripts" })).toBeNull();
  });

  it("unchecking a box with an empty list needs no confirmation", async () => {
    const user = userEvent.setup();
    render(<Harness initial={{ pythonEnabled: true }} />);
    await user.click(python());
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(last.pythonEnabled).toBe(false);
  });

  it("unchecking a box with packages asks first, and Cancel keeps everything", async () => {
    const user = userEvent.setup();
    render(
      <Harness initial={{ pythonEnabled: true, pipPackages: [newPackage("pandas==2.2.3")] }} />
    );
    await user.click(python());
    const dialog = screen.getByRole("dialog");
    expect(dialog).toHaveTextContent("Turn off Python?");
    expect(dialog).toHaveTextContent("clears the pip package list (1 package)");
    expect(last.pythonEnabled).toBe(true);
    await user.click(within(dialog).getByRole("button", { name: "Cancel" }));
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(last.pythonEnabled).toBe(true);
    expect(last.pipPackages.map((p) => p.value)).toEqual(["pandas==2.2.3"]);
  });

  it("confirming turns the box off and clears its list, leaving the other language alone", async () => {
    const user = userEvent.setup();
    render(
      <Harness
        initial={{
          pythonEnabled: true,
          nodeEnabled: true,
          pipPackages: [newPackage("a"), newPackage("b")],
          npmPackages: [newPackage("lodash")],
        }}
      />
    );
    await user.click(python());
    expect(screen.getByRole("dialog")).toHaveTextContent("(2 packages)");
    await user.click(screen.getByRole("button", { name: "Turn off Python" }));
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(last.pythonEnabled).toBe(false);
    expect(last.pipPackages).toEqual([]);
    expect(last.nodeEnabled).toBe(true);
    expect(last.npmPackages.map((p) => p.value)).toEqual(["lodash"]);
    expect(screen.queryByTestId("environment-python-section")).toBeNull();
  });

  it("says which entry is wrong and why, as the admin types", () => {
    render(
      <Harness
        initial={{
          pythonEnabled: true,
          nodeEnabled: true,
          pipPackages: [newPackage("pandas"), newPackage("git+https://evil/x")],
          npmPackages: [newPackage("lodash@https://x/y.tgz"), newPackage("lodash")],
        }}
      />
    );
    expect(screen.getByText(/'git\+https:\/\/evil\/x' is not a pip package/)).toBeInTheDocument();
    expect(
      screen.getByText(/'lodash@https:\/\/x\/y\.tgz' is not an npm package/)
    ).toBeInTheDocument();
  });

  it("shows a server refusal under its row", () => {
    render(
      <Harness
        initial={{ pythonEnabled: true, pipPackages: [newPackage("a"), newPackage("b")] }}
        errors={{ "pip_packages[1]": "'b' is not on PyPI." }}
      />
    );
    expect(screen.getByText("'b' is not on PyPI.")).toBeInTheDocument();
  });

  it("edits an entry in place", () => {
    render(<Harness initial={{ pythonEnabled: true, pipPackages: [newPackage("pandas")] }} />);
    fireEvent.change(screen.getByLabelText("pip package 1"), { target: { value: "pandas==2" } });
    expect(last.pipPackages.map((p) => p.value)).toEqual(["pandas==2"]);
  });
});
