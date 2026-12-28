/**
 * The "Daemons" card: what daemons are, the empty state, adding rows up to the maximum, the
 * fields of a row, the messages under them and the server's own refusal text.
 */
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useState } from "react";
import { describe, expect, it } from "vitest";
import { newDaemon } from "@/lib/environmentDaemons";
import {
  EMPTY_ENVIRONMENT_DRAFT,
  type EnvironmentDraft,
  type EnvironmentErrors,
  environmentBodyOf,
  validateEnvironmentDraft,
} from "@/lib/executionEnvironments";
import { EnvironmentDaemonsCard } from "./EnvironmentDaemonsCard";

let last: EnvironmentDraft = EMPTY_ENVIRONMENT_DRAFT();

function Harness({
  initial,
  errors,
}: {
  initial?: Partial<EnvironmentDraft>;
  errors?: EnvironmentErrors;
}) {
  const [draft, setDraft] = useState({ ...EMPTY_ENVIRONMENT_DRAFT(), ...initial });
  last = draft;
  return (
    <EnvironmentDaemonsCard
      draft={draft}
      errors={errors ?? validateEnvironmentDraft(draft)}
      onChange={(patch) => setDraft((d) => ({ ...d, ...patch }))}
    />
  );
}

describe("EnvironmentDaemonsCard", () => {
  it("says what daemons are and starts empty", () => {
    render(<Harness errors={{}} />);
    expect(screen.getByText(/stopped with the session/)).toBeInTheDocument();
    expect(screen.getByText(/a command that times out leaves them/)).toBeInTheDocument();
    expect(screen.getByText("No daemons.")).toBeInTheDocument();
  });

  it("adds a daemon, checks it as the admin types and sends it in the body", async () => {
    const user = userEvent.setup();
    render(<Harness />);
    await user.click(screen.getByRole("button", { name: "Add daemon" }));
    expect(screen.getByText("Enter the command.")).toBeInTheDocument();
    await user.type(screen.getByLabelText("Daemon 1 name"), "browser");
    await user.type(screen.getByLabelText("Daemon 1 command"), "chromium{enter}--headless");
    await user.selectOptions(screen.getByLabelText("Daemon 1 is ready when"), "port");
    await user.type(screen.getByLabelText("Daemon 1 ready port"), "9222");
    expect(screen.queryByText("Enter the command.")).not.toBeInTheDocument();
    const [daemon] = environmentBodyOf(last).daemons ?? [];
    expect(daemon).toMatchObject({
      name: "browser",
      command: ["chromium", "--headless"],
      ready: { port: 9222, timeout_seconds: 60 },
      restart: "on_failure",
    });
  });

  it("offers no Add once the maximum is reached", () => {
    const daemons = ["a", "b", "c", "d"].map((name) => newDaemon({ name, command: "x" }));
    render(<Harness initial={{ daemons }} />);
    expect(screen.queryByRole("button", { name: "Add daemon" })).not.toBeInTheDocument();
  });

  it("shows the server's own refusal under the field", () => {
    render(
      <Harness
        initial={{ daemons: [newDaemon({ name: "browser", command: "x" })] }}
        errors={{ "daemons[0].memory_mib": "The daemons leave the sandbox too little memory." }}
      />
    );
    expect(
      screen.getByText("The daemons leave the sandbox too little memory.")
    ).toBeInTheDocument();
  });
});
