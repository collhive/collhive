/**
 * Sociable tests for the Try it tab of `/admin/tools/services/[id]`.
 *
 * Cluster: ServiceEditPageInner -> ServiceTryTab / TryToolInfo / TryResult /
 * TryConnectPrompt (CredentialForm from chat-ui, OwnAdminOAuthConnect) /
 * ConfirmTryRunModal (ConfirmModal) -> useClient (real) -> fetch (seam).
 * External seams mocked: fetch, next/navigation.
 *
 * Behaviour verified:
 *   1. The version (draft by default) and tool selects; the arguments start
 *      from a skeleton of the tool's input schema; the tool's description and
 *      parameters are listed beside it; the note about running as you.
 *   2. Invalid JSON is shown inline and nothing is sent; Run sends the tool,
 *      the arguments and (for a chosen version) its id.
 *   3. A tool that is not read-only asks first in a plain confirm.
 *   4. The result: Input, Output, Logs (and dropped lines), the crash with a
 *      traceback, stderr, duration and the version run; a failure is an alert
 *      with the outcome in plain words.
 *   5. needs_credential shows the Connect form and runs again once connected;
 *      needs_oauth shows the connect prompt.
 */
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeAll, beforeEach, describe, expect, it, vi } from "vitest";
import { AuthProvider } from "@/lib/auth";
import {
  BASE,
  calls,
  installReplaceState,
  jsonResponse,
  nav,
  revision,
  routeFetch,
  service,
  tool,
} from "../testSupport";
import { ServiceEditPageInner } from "./ServiceEditPageInner";

const fetchStub = vi.hoisted(() => {
  const stub = vi.fn();
  vi.stubGlobal("fetch", stub);
  return stub;
});
vi.mock("next/navigation", async () => {
  const support = await import("../testSupport");
  return support.navigationMock("/admin/tools/services/svc-1");
});

process.env.NEXT_PUBLIC_API_URL = "http://localhost:8000";

const SVC = `${BASE}/svc-1`;
const V1 = revision({ id: "rev-1", number: 1 });
const V2 = revision({ id: "rev-2", number: 2 });

const WIPE = tool({
  name: "wipe",
  description: "Erase a record.",
  read_only: false,
  destructive: true,
  input_schema: {
    type: "object",
    properties: { record_id: { type: "integer", description: "Which record." } },
    required: ["record_id"],
  },
});

function tryResponse(over: Record<string, unknown> = {}) {
  return {
    outcome: "ok",
    ok: true,
    result: { message: "Hello, world!" },
    error: null,
    logs: [],
    logs_dropped: 0,
    crash: null,
    stderr_tail: null,
    duration_ms: 12,
    revision_id: "rev-2",
    revision_number: 2,
    source_hash: "h",
    needs_credential: null,
    needs_oauth: false,
    ...over,
  };
}

function serve(extra: Record<string, () => unknown> = {}) {
  routeFetch(fetchStub, {
    [`GET ${SVC}`]: () => service({ tools: [tool(), WIPE] }),
    [`GET ${SVC}/revisions`]: () => [V1, V2],
    [`GET ${SVC}/revisions/rev-1`]: () => ({
      ...V1,
      source: "v1",
      tools: [tool({ name: "old_greet", description: "From v1." })],
      diff_from_previous: null,
      previous_number: null,
      diff_truncated: false,
      published: true,
    }),
    [`POST ${SVC}/try`]: () => tryResponse(),
    ...extra,
  });
}

function renderPage() {
  localStorage.setItem("collhive_token", "test-token");
  nav.set("tab=try");
  return render(
    <AuthProvider>
      <ServiceEditPageInner serviceId="svc-1" />
    </AuthProvider>
  );
}

const tries = () => calls(fetchStub, "POST", `${SVC}/try`);

beforeAll(() => installReplaceState());
beforeEach(() => {
  fetchStub.mockReset();
  localStorage.clear();
});

describe("Try it: setting up a run", () => {
  it("defaults to the draft and the first tool, with a skeleton and the tool described beside it", async () => {
    serve();
    renderPage();
    expect(await screen.findByLabelText("Version")).toHaveValue("draft");
    await screen.findByLabelText("Arguments (JSON)");
    expect(
      within(screen.getByLabelText("Version")).getByRole("option", { name: "Draft (version 2)" })
    ).toBeInTheDocument();
    expect(screen.getByLabelText("Tool")).toHaveValue("greet");
    expect(
      JSON.parse((screen.getByLabelText("Arguments (JSON)") as HTMLTextAreaElement).value)
    ).toEqual({
      name: "world",
    });
    const info = screen.getByTestId("try-tool-info");
    expect(info).toHaveTextContent("Say hello to someone.");
    expect(info).toHaveTextContent("name string, optional - Who to greet.");
    expect(
      screen.getByText(
        "Runs as you, with your own credential or account - exactly like an employee's call. Nothing is stored: the logs exist only on this screen."
      )
    ).toBeInTheDocument();
  });

  it("builds a new skeleton when another tool is chosen: required properties first", async () => {
    serve();
    const user = userEvent.setup();
    renderPage();
    await user.selectOptions(await screen.findByLabelText("Tool"), "wipe");
    expect(
      JSON.parse((screen.getByLabelText("Arguments (JSON)") as HTMLTextAreaElement).value)
    ).toEqual({
      record_id: 0,
    });
    expect(screen.getByTestId("try-tool-info")).toHaveTextContent(
      "record_id integer, required - Which record."
    );
  });

  it("lists the succeeded versions, and reads the tools of a chosen one", async () => {
    serve();
    const user = userEvent.setup();
    renderPage();
    const version = await screen.findByLabelText("Version");
    await waitFor(() =>
      expect(
        within(version).getByRole("option", { name: "Version 1 (published)" })
      ).toBeInTheDocument()
    );
    await user.selectOptions(version, "rev-1");
    await waitFor(() => expect(screen.getByLabelText("Tool")).toHaveValue("old_greet"));
    await user.click(screen.getByRole("button", { name: "Run" }));
    await waitFor(() => expect(tries()).toHaveLength(1));
    expect(tries()[0].body).toEqual({
      tool: "old_greet",
      arguments: { name: "world" },
      revision_id: "rev-1",
    });
  });

  it("says when the draft has no tools yet", async () => {
    serve({ [`GET ${SVC}`]: () => service({ tools: [] }) });
    renderPage();
    expect(await screen.findByText(/The draft has no tools yet/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Run" })).toBeDisabled();
  });
});

describe("Try it: running", () => {
  it("refuses invalid JSON inline without sending anything", async () => {
    serve();
    const user = userEvent.setup();
    renderPage();
    const args = await screen.findByLabelText("Arguments (JSON)");
    await user.clear(args);
    await user.type(args, "{{oops");
    await user.click(screen.getByRole("button", { name: "Run" }));
    expect(await screen.findByText(/^Not valid JSON/)).toBeInTheDocument();
    expect(args).toHaveAttribute("aria-invalid", "true");
    expect(tries()).toEqual([]);
  });

  it("runs a read-only tool at once and shows input, output, logs and the version run", async () => {
    serve({
      [`POST ${SVC}/try`]: () =>
        tryResponse({ logs: ["greeting world for ada@example.com", "done"], logs_dropped: 3 }),
    });
    const user = userEvent.setup();
    renderPage();
    await user.click(await screen.findByRole("button", { name: "Run" }));

    const input = await screen.findByTestId("try-input");
    expect(input).toHaveTextContent('"name": "world"');
    expect(screen.getByTestId("try-output")).toHaveTextContent('"message": "Hello, world!"');
    const logs = screen.getByTestId("try-logs");
    expect(logs).toHaveTextContent("greeting world for ada@example.com");
    expect(logs).toHaveTextContent("3 more lines were dropped.");
    expect(screen.getByTestId("try-footer")).toHaveTextContent("12 ms");
    expect(screen.getByTestId("try-footer")).toHaveTextContent("Ran version 2 as you");
    // In that order: Input, Output, Logs.
    const order = ["try-input", "try-output", "try-logs"].map((id) => screen.getByTestId(id));
    expect(
      order[0].compareDocumentPosition(order[1]) & Node.DOCUMENT_POSITION_FOLLOWING
    ).toBeTruthy();
    expect(
      order[1].compareDocumentPosition(order[2]) & Node.DOCUMENT_POSITION_FOLLOWING
    ).toBeTruthy();
    // The request for the draft names no version.
    expect(tries()[0].body).toEqual({ tool: "greet", arguments: { name: "world" } });
  });

  it("says when there are no log lines", async () => {
    serve();
    const user = userEvent.setup();
    renderPage();
    await user.click(await screen.findByRole("button", { name: "Run" }));
    expect(await screen.findByText("No log lines.")).toBeInTheDocument();
  });

  it("disables Run and says it is running while the request is out", async () => {
    let release: () => void = () => {};
    const gate = new Promise<void>((resolve) => {
      release = resolve;
    });
    serve();
    const base = fetchStub.getMockImplementation() as (
      u: string,
      i?: RequestInit
    ) => Promise<Response>;
    fetchStub.mockImplementation((url: string, init?: RequestInit) =>
      (url as string).endsWith("/try")
        ? gate.then(() => jsonResponse(tryResponse()))
        : base(url, init)
    );
    const user = userEvent.setup();
    renderPage();
    await user.click(await screen.findByRole("button", { name: "Run" }));
    const running = await screen.findByRole("button", { name: "Running…" });
    expect(running).toBeDisabled();
    release();
    expect(await screen.findByTestId("try-result")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Run" })).toBeEnabled();
  });

  it("shows a failed call as an alert with the outcome in plain words", async () => {
    serve({
      [`POST ${SVC}/try`]: () =>
        tryResponse({ outcome: "tool_error", ok: false, result: null, error: "No such record: 7" }),
    });
    const user = userEvent.setup();
    renderPage();
    await user.click(await screen.findByRole("button", { name: "Run" }));
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent(
      "The tool refused the call with an error. The model would see this message."
    );
    expect(alert).toHaveTextContent("No such record: 7");
  });

  it("shows a crash with its traceback and the end of stderr", async () => {
    serve({
      [`POST ${SVC}/try`]: () =>
        tryResponse({
          outcome: "crash",
          ok: false,
          result: null,
          error: "The tool crashed.",
          crash: {
            type: "KeyError",
            message: "'API_KEY'",
            traceback: "Traceback (most recent call last):\n  File service.py, line 9",
          },
          stderr_tail: "warning: something on stderr",
        }),
    });
    const user = userEvent.setup();
    renderPage();
    await user.click(await screen.findByRole("button", { name: "Run" }));
    const crash = await screen.findByTestId("try-crash");
    expect(crash).toHaveTextContent("KeyError: 'API_KEY'");
    expect(within(crash).getByText(/File service.py, line 9/)).toBeInTheDocument();
    expect(screen.getByTestId("try-stderr")).toHaveTextContent("warning: something on stderr");
  });

  it("shows a request that failed outright", async () => {
    serve({
      [`POST ${SVC}/try`]: () =>
        jsonResponse(
          {
            detail: {
              code: "arguments_too_large",
              field: "arguments",
              message: "The arguments are too large.",
            },
          },
          422
        ),
    });
    const user = userEvent.setup();
    renderPage();
    await user.click(await screen.findByRole("button", { name: "Run" }));
    expect(await screen.findByText("The arguments are too large.")).toBeInTheDocument();
  });
});

describe("Try it: a tool that is not read-only", () => {
  it("asks first, in a plain confirm; Cancel runs nothing, confirming runs it", async () => {
    serve();
    const user = userEvent.setup();
    renderPage();
    await user.selectOptions(await screen.findByLabelText("Tool"), "wipe");
    const args = screen.getByLabelText("Arguments (JSON)");
    await user.clear(args);
    await user.type(args, '{{"record_id": 7}');
    await user.click(screen.getByRole("button", { name: "Run" }));

    const dialog = await screen.findByRole("dialog");
    expect(dialog).toHaveTextContent(
      "This tool is not marked read-only. Try it runs it for real, as you, against the real system."
    );
    expect(within(dialog).queryByRole("textbox")).not.toBeInTheDocument();
    await user.click(within(dialog).getByRole("button", { name: "Cancel" }));
    expect(tries()).toEqual([]);

    await user.click(screen.getByRole("button", { name: "Run" }));
    await user.click(
      within(await screen.findByRole("dialog")).getByRole("button", { name: "Run it" })
    );
    await waitFor(() => expect(tries()).toHaveLength(1));
    expect(tries()[0].body).toEqual({ tool: "wipe", arguments: { record_id: 7 } });
  });
});

describe("Try it: connecting your own account", () => {
  const NEEDS_CREDENTIAL = tryResponse({
    outcome: "needs_credential",
    ok: false,
    result: null,
    needs_credential: {
      server_id: "svc-1",
      server_name: "Customer lookup",
      credential_scheme: "bearer",
    },
  });

  it("shows the Connect form, stores the credential, then runs again", async () => {
    let attempts = 0;
    serve({
      [`POST ${SVC}/try`]: () => {
        attempts += 1;
        return attempts === 1 ? NEEDS_CREDENTIAL : tryResponse({ result: { ok: "second run" } });
      },
      "PUT /api/me/tokens/svc-1": () => jsonResponse(null, 204),
    });
    const user = userEvent.setup();
    renderPage();
    await user.click(await screen.findByRole("button", { name: "Run" }));

    expect(
      await screen.findByText(
        "To try this as yourself, connect your own account for Customer lookup. Employees get the same prompt."
      )
    ).toBeInTheDocument();
    expect(screen.queryByTestId("try-result")).not.toBeInTheDocument();
    await user.type(screen.getByLabelText("Credential"), "my-token");
    await user.click(screen.getByRole("button", { name: "Connect" }));

    expect(await screen.findByTestId("try-output")).toHaveTextContent("second run");
    expect(calls(fetchStub, "PUT")[0]).toMatchObject({
      path: "/api/me/tokens/svc-1",
      body: { credential: "my-token" },
    });
    expect(tries()).toHaveLength(2);
    // The same arguments the first run used.
    expect(tries()[1].body).toEqual(tries()[0].body);
    expect(screen.queryByLabelText("Credential")).not.toBeInTheDocument();
  });

  it("shows the OAuth connect prompt", async () => {
    serve({
      [`POST ${SVC}/try`]: () =>
        tryResponse({ outcome: "needs_oauth", ok: false, result: null, needs_oauth: true }),
    });
    const user = userEvent.setup();
    renderPage();
    await user.click(await screen.findByRole("button", { name: "Run" }));
    const prompt = await screen.findByTestId("try-connect-oauth");
    expect(prompt).toHaveTextContent(
      "To try this as yourself, connect your own account for Customer lookup. Employees get the same prompt."
    );
    expect(within(prompt).getByRole("button", { name: "Connect your account" })).toBeEnabled();
    await user.click(within(prompt).getByRole("button", { name: "Dismiss" }));
    expect(screen.queryByTestId("try-connect-oauth")).not.toBeInTheDocument();
  });
});
