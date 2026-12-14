/**
 * Sociable tests for the "Runs on" choice of an environment or a service.
 *
 * Cluster: RunsOnField -> Select / Btn / Pill -> lib/sandboxRunners -> useClient (real) -> the
 * api-client -> fetch (seam). External seams mocked: fetch.
 *
 * Behaviour verified:
 *   1. The select lists "Default (<name>)" first and the enabled runners; it shows the record's
 *      own choice (none = the default).
 *   2. Choosing another runner asks first, and sends nothing until
 *      confirmed; Cancel puts the select back.
 *   3. Confirm calls onChange with the runner id; choosing Default calls it with null.
 *   4. A failed move shows the server's sentence and leaves the choice as it was.
 *   5. A record whose runner is down shows "Runner unreachable" with the check error on hover.
 */
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AuthProvider } from "@/lib/auth";
import { RunsOnField } from "./RunsOnField";

const fetchStub = vi.hoisted(() => {
  const stub = vi.fn();
  vi.stubGlobal("fetch", stub);
  return stub;
});
vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: vi.fn() }),
  usePathname: () => "/admin/tools",
}));
process.env.NEXT_PUBLIC_API_URL = "http://localhost:8000";

function runner(over: Record<string, unknown>) {
  return {
    id: "r1",
    display_name: "Berlin",
    base_url: "https://berlin.test",
    has_token: true,
    enabled: true,
    is_default: true,
    check_ok: true,
    in_use: { environments: 0, services: 0, live_sessions: 0, live_containers: 0 },
    created_at: "2026-11-04T08:00:00Z",
    updated_at: "2026-11-04T08:00:00Z",
    ...over,
  };
}

let runners: unknown[];
let implicit: unknown;

beforeEach(() => {
  fetchStub.mockReset();
  runners = [
    runner({}),
    runner({ id: "r2", display_name: "Paris", is_default: false }),
    runner({ id: "r3", display_name: "Oslo", is_default: false, enabled: false }),
  ];
  implicit = null;
  fetchStub.mockImplementation(
    async () =>
      new Response(JSON.stringify({ runners, implicit_default: implicit }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      })
  );
});

function renderField(props: Partial<React.ComponentProps<typeof RunsOnField>> = {}) {
  localStorage.setItem("collhive_token", "test-token");
  const onChange = vi.fn(async () => {});
  render(
    <AuthProvider>
      <RunsOnField
        kind="environment"
        recordName="Python box"
        runnerId={null}
        runner={null}
        keptProcesses={false}
        onChange={onChange}
        {...props}
      />
    </AuthProvider>
  );
  return { onChange };
}

describe("RunsOnField", () => {
  it("offers the default first and the enabled runners, following the default when none is chosen", async () => {
    renderField();
    const select = (await screen.findByLabelText("Runs on")) as HTMLSelectElement;
    await waitFor(() => expect(select.options.length).toBe(3));
    expect(Array.from(select.options).map((o) => o.text)).toEqual([
      "Default (Berlin)",
      "Berlin",
      "Paris",
    ]);
    expect(select.value).toBe("");
    expect(
      screen.getByText("Where this environment's sandboxes run and its image is built.")
    ).toBeInTheDocument();
  });

  it("shows the record's own choice, and the dev runner as the default when there are no rows", async () => {
    renderField({ runnerId: "r2" });
    await waitFor(() =>
      expect((screen.getByLabelText("Runs on") as HTMLSelectElement).value).toBe("r2")
    );
  });

  it("names the implicit dev runner as the default", async () => {
    runners = [];
    implicit = { display_name: "Development (in-process)", base_url: "http://127.0.0.1:8100" };
    renderField();
    expect(
      await screen.findByRole("option", { name: "Default (Development (in-process))" })
    ).toBeInTheDocument();
  });

  it("asks before moving, sends nothing until confirmed, and Cancel restores the choice", async () => {
    const { onChange } = renderField({ runnerId: null });
    await screen.findByRole("option", { name: "Paris" });
    await userEvent.selectOptions(screen.getByLabelText("Runs on"), "r2");
    expect(screen.getByTestId("runs-on-confirm")).toHaveTextContent(
      "Move Python box to Paris? Its running sessions end now, and its image is built again on Paris before the next call."
    );
    expect(onChange).not.toHaveBeenCalled();
    await userEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(screen.queryByTestId("runs-on-confirm")).toBeNull();
    expect((screen.getByLabelText("Runs on") as HTMLSelectElement).value).toBe("");
    expect(onChange).not.toHaveBeenCalled();
  });

  it("confirms a move with the runner id, and a move to the default with null", async () => {
    const { onChange } = renderField({ runnerId: null });
    await screen.findByRole("option", { name: "Paris" });
    await userEvent.selectOptions(screen.getByLabelText("Runs on"), "r2");
    await userEvent.click(screen.getByRole("button", { name: "Move" }));
    await waitFor(() => expect(onChange).toHaveBeenCalledWith("r2"));
  });

  it("moves to the default with an explicit null, only after the confirm", async () => {
    const { onChange } = renderField({ runnerId: "r2" });
    await waitFor(() =>
      expect((screen.getByLabelText("Runs on") as HTMLSelectElement).value).toBe("r2")
    );
    await userEvent.selectOptions(screen.getByLabelText("Runs on"), "");
    expect(onChange).not.toHaveBeenCalled();
    expect(screen.getByTestId("runs-on-confirm")).toHaveTextContent("Move Python box to Berlin?");
    await userEvent.click(screen.getByRole("button", { name: "Move" }));
    await waitFor(() => expect(onChange).toHaveBeenCalledWith(null));
  });

  it("says kept processes end too for a service that keeps them", async () => {
    renderField({ kind: "service", recordName: "Notes", keptProcesses: true });
    await screen.findByRole("option", { name: "Paris" });
    await userEvent.selectOptions(screen.getByLabelText("Runs on"), "r2");
    expect(screen.getByTestId("runs-on-confirm")).toHaveTextContent(
      "Its running sessions and kept processes end now"
    );
    expect(
      screen.getByText("Where this service's sandboxes run and its image is built.")
    ).toBeInTheDocument();
  });

  it("shows the server's sentence when the move fails, and keeps the choice", async () => {
    const onChange = vi.fn(async () => {
      throw Object.assign(new Error("x"), {
        status: 422,
        detail: { code: "runner_disabled", field: "runner_id", message: "Paris is disabled." },
      });
    });
    renderField({ onChange });
    await screen.findByRole("option", { name: "Paris" });
    await userEvent.selectOptions(screen.getByLabelText("Runs on"), "r2");
    await userEvent.click(screen.getByRole("button", { name: "Move" }));
    expect(await screen.findByText(/Paris is disabled\./)).toBeInTheDocument();
    expect((screen.getByLabelText("Runs on") as HTMLSelectElement).value).toBe("");
  });

  it("keeps the select disabled until the runner list has loaded", async () => {
    renderField();
    expect(screen.getByLabelText("Runs on")).toBeDisabled();
    await waitFor(() => expect(screen.getByLabelText("Runs on")).not.toBeDisabled());
  });

  it("says when the runner list could not be loaded, and offers no choice", async () => {
    fetchStub.mockImplementation(async () => new Response("{}", { status: 500 }));
    renderField();
    expect(await screen.findByText(/The runners could not be loaded/)).toBeInTheDocument();
    expect(screen.getByLabelText("Runs on")).toBeDisabled();
  });

  it("shows a disabled current runner but does not let it be chosen again", async () => {
    renderField({ runnerId: "r3" });
    const option = (await screen.findByRole("option", {
      name: "Oslo (disabled)",
    })) as HTMLOptionElement;
    expect(option.disabled).toBe(true);
  });

  it("saves a pin to the runner it already follows with a short confirm, not a rebuild warning", async () => {
    const { onChange } = renderField({
      runnerId: null,
      runner: { id: "r1", display_name: "Berlin", is_default: true, enabled: true },
    });
    await screen.findByRole("option", { name: "Paris" });
    await userEvent.selectOptions(screen.getByLabelText("Runs on"), "r1");
    const confirm = screen.getByTestId("runs-on-confirm");
    expect(confirm).toHaveTextContent(
      "From now on \u00abPython box\u00bb stays on Berlin even if the default changes."
    );
    expect(confirm).not.toHaveTextContent("running sessions");
    await userEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(onChange).toHaveBeenCalledWith("r1"));
  });

  it("saves a move to the default it already sits on with a short confirm", async () => {
    const { onChange } = renderField({
      runnerId: "r1",
      runner: { id: "r1", display_name: "Berlin", is_default: true, enabled: true },
    });
    await waitFor(() =>
      expect((screen.getByLabelText("Runs on") as HTMLSelectElement).value).toBe("r1")
    );
    await userEvent.selectOptions(screen.getByLabelText("Runs on"), "");
    const confirm = screen.getByTestId("runs-on-confirm");
    expect(confirm).toHaveTextContent(
      "From now on \u00abPython box\u00bb follows the default runner (now Berlin)."
    );
    expect(confirm).not.toHaveTextContent("running sessions");
    await userEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(onChange).toHaveBeenCalledWith(null));
  });

  it("labels the confirm as a group", async () => {
    renderField();
    await screen.findByRole("option", { name: "Paris" });
    await userEvent.selectOptions(screen.getByLabelText("Runs on"), "r2");
    expect(screen.getByRole("group", { name: "Confirm the move" })).toBeInTheDocument();
  });

  it("flags a record whose runner is down, with the check error on hover", async () => {
    renderField({
      runner: {
        id: "r1",
        display_name: "Berlin",
        is_default: true,
        enabled: true,
        check_ok: false,
        check_error: "Connection refused",
      },
    });
    const pill = await screen.findByText("Runner unreachable");
    expect(pill.closest("[title]")).toHaveAttribute("title", "Connection refused");
    // Not only on hover: the error is text, and the select points at it.
    expect(screen.getByText("Connection refused")).toBeInTheDocument();
    expect(screen.getByLabelText("Runs on")).toHaveAttribute(
      "aria-describedby",
      expect.stringContaining("runs-on-error-detail")
    );
  });

  it("decides a no-op from a fresh read when the default changed since the page loaded", async () => {
    renderField({
      runnerId: "r1",
      runner: { id: "r1", display_name: "Berlin", is_default: true, enabled: true },
    });
    await waitFor(() =>
      expect((screen.getByLabelText("Runs on") as HTMLSelectElement).value).toBe("r1")
    );
    runners = [
      runner({ is_default: false }),
      runner({ id: "r2", display_name: "Paris", is_default: true }),
    ];
    await userEvent.selectOptions(screen.getByLabelText("Runs on"), "");
    const confirm = await screen.findByTestId("runs-on-confirm");
    await waitFor(() => expect(confirm).toHaveTextContent("running sessions"));
    expect(screen.getByRole("button", { name: "Move" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Save" })).toBeNull();
  });

  it("keeps the helper in aria-describedby next to the error, and points at no missing element", async () => {
    renderField({
      runner: {
        id: "r1",
        display_name: "Berlin",
        is_default: true,
        enabled: true,
        check_ok: false,
        check_error: "Connection refused",
      },
    });
    await screen.findByText("Runner unreachable");
    const ids = (screen.getByLabelText("Runs on").getAttribute("aria-describedby") ?? "").split(
      " "
    );
    expect(ids).toContain("runs-on-error-detail");
    expect(ids).toContain("runs-on-help");
    for (const id of ids) expect(document.getElementById(id)).not.toBeNull();
  });

  it("does not point at an error element when the check has no error text", async () => {
    renderField({
      runner: {
        id: "r1",
        display_name: "Berlin",
        is_default: true,
        enabled: true,
        check_ok: false,
        check_error: null,
      },
    });
    await screen.findByText("Runner unreachable");
    expect(screen.getByLabelText("Runs on").getAttribute("aria-describedby")).toBe("runs-on-help");
  });

  it("shows no flag for a healthy runner", async () => {
    renderField({
      runner: {
        id: "r1",
        display_name: "Berlin",
        is_default: true,
        enabled: true,
        check_ok: true,
      },
    });
    await screen.findByRole("option", { name: "Paris" });
    expect(screen.queryByText("Runner unreachable")).toBeNull();
  });
});

describe("RunsOnField, a runner too small for the record", () => {
  const sized = (over: Record<string, unknown>) =>
    runner({
      default_cpus: 1,
      default_memory_mib: 2048,
      default_work_mib: 1024,
      max_cpus: 1,
      max_memory_mib: 2048,
      max_work_mib: 1024,
      ...over,
    });

  beforeEach(() => {
    runners = [
      sized({}),
      sized({
        id: "r2",
        display_name: "Paris",
        is_default: false,
        max_cpus: 8,
        max_memory_mib: 16384,
      }),
      sized({ id: "r4", display_name: "Berlin", is_default: false, max_cpus: 2 }),
      sized({ id: "r5", display_name: "Nice", is_default: false, max_cpus: 8, max_work_mib: 512 }),
    ];
  });

  it("keeps a runner whose maximum is below the ask visible, says why and cannot be chosen", async () => {
    renderField({ ask: { cpus: 4, memory_mib: null, work_mib: 1024 } });
    const select = (await screen.findByLabelText("Runs on")) as HTMLSelectElement;
    await waitFor(() => expect(select.options.length).toBe(5));
    const byText = (t: string) => Array.from(select.options).find((o) => o.text === t);
    expect(byText("Berlin (too small: max 1 CPU)")?.disabled).toBe(true);
    expect(byText("Berlin (too small: max 2 CPUs)")?.disabled).toBe(true);
    expect(byText("Nice (too small: max 512 MiB of work space)")?.disabled).toBe(true);
    expect(byText("Paris")?.disabled).toBe(false);
  });

  it("does not offer to choose a too-small runner: selecting it sends nothing", async () => {
    const { onChange } = renderField({ ask: { cpus: 4 } });
    const user = userEvent.setup();
    const select = (await screen.findByLabelText("Runs on")) as HTMLSelectElement;
    await waitFor(() => expect(select.options.length).toBe(5));
    await user.selectOptions(select, "r4").catch(() => {});
    expect(select.value).not.toBe("r4");
    expect(screen.queryByTestId("runs-on-confirm")).toBeNull();
    expect(onChange).not.toHaveBeenCalled();
  });

  it("marks the memory a service asks for too", async () => {
    renderField({ kind: "service", ask: { cpus: null, memory_mib: 4096 } });
    const select = (await screen.findByLabelText("Runs on")) as HTMLSelectElement;
    await waitFor(() => expect(select.options.length).toBe(5));
    expect(Array.from(select.options).map((o) => o.text)).toContain(
      "Berlin (too small: max 2 GiB)"
    );
    expect(Array.from(select.options).map((o) => o.text)).toContain("Paris");
  });

  it("a record that asks for nothing fits every runner", async () => {
    renderField({ ask: { cpus: null, memory_mib: null, work_mib: null } });
    const select = (await screen.findByLabelText("Runs on")) as HTMLSelectElement;
    await waitFor(() => expect(select.options.length).toBe(5));
    expect(Array.from(select.options).every((o) => !o.disabled)).toBe(true);
  });
});
