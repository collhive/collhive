/**
 * Sociable tests for `/admin/tools/services/[id]`: the header,
 * the tab strip, the Code tab and Publish.
 *
 * Cluster: ServiceEditPageInner -> ServiceHeader / TabStrip / ServiceCodeTab /
 * ServiceExtractionState / useServicePolling (useJobPolling) /
 * PublishRevisionModal (ConfirmModal) / the other tabs -> useClient (real) ->
 * fetch (seam). External seams mocked: fetch, next/navigation (a small
 * stand-in whose `useSearchParams` follows `history.replaceState`), time
 * (vitest fake timers for polling).
 *
 * Behaviour verified:
 *   1. The header: name, language, "Published: v1" or "Not published ...",
 *      "Unpublished changes", and the nine tabs in order; the selected tab is
 *      in the URL (default Code, an unknown value is Code).
 *   2. Code: Save as new version is disabled until an edit and sends only
 *      `source`; the note says it is a draft and which version employees keep;
 *      the page re-reads the service while the tools are extracted and then
 *      lists them; a failed extraction names its line and "Go to line"
 *      selects it (also from the Status tab); unsaved code survives tab
 *      switches.
 *   3. Publish: a plain confirm with the tool changes, POST publish, the
 *      header updates; disabled with the reason while the draft is not ready
 *      or already published; a server refusal stays inline.
 *   4. An assistant navigate keeps unsaved edits and says so, or re-seeds a
 *      clean editor. Under StrictMode the editor is seeded once.
 */
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { StrictMode } from "react";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";
import { AGENT_NAVIGATE_EVENT } from "@/lib/agentEvents";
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
const routerPush = vi.hoisted(() => vi.fn());
vi.mock("next/navigation", async () => {
  const support = await import("../testSupport");
  return support.navigationMock("/admin/tools/services/svc-1", routerPush);
});

process.env.NEXT_PUBLIC_API_URL = "http://localhost:8000";

const SVC = `${BASE}/svc-1`;

function renderPage(strict = false) {
  localStorage.setItem("collhive_token", "test-token");
  const page = (
    <AuthProvider>
      <ServiceEditPageInner serviceId="svc-1" />
    </AuthProvider>
  );
  return render(strict ? <StrictMode>{page}</StrictMode> : page);
}

beforeAll(() => installReplaceState());

beforeEach(() => {
  fetchStub.mockReset();
  routerPush.mockReset();
  localStorage.clear();
  nav.set("");
});

afterEach(() => {
  vi.useRealTimers();
});

describe("header and tabs", () => {
  it("names the service, its language and what employees call", async () => {
    routeFetch(fetchStub, { [`GET ${SVC}`]: () => service() });
    renderPage();
    expect(await screen.findByRole("heading", { name: "Customer lookup" })).toBeInTheDocument();
    expect(screen.getByText("Python")).toBeInTheDocument();
    expect(screen.getByTestId("service-publish-state")).toHaveTextContent("Published: v1");
    expect(screen.getByText("Unpublished changes")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Publish" })).toBeEnabled();
  });

  it("says plainly that nothing is published yet", async () => {
    routeFetch(fetchStub, {
      [`GET ${SVC}`]: () =>
        service({ published_revision: null, published_at: null, has_unpublished_changes: true }),
    });
    renderPage();
    expect(await screen.findByTestId("service-publish-state")).toHaveTextContent(
      "Not published - employees cannot use this service yet"
    );
    expect(screen.queryByText("Unpublished changes")).not.toBeInTheDocument();
  });

  it("shows no 'Unpublished changes' once the draft is the published version", async () => {
    const v2 = revision({ id: "rev-2", number: 2 });
    routeFetch(fetchStub, {
      [`GET ${SVC}`]: () =>
        service({ published_revision: v2, draft_revision: v2, has_unpublished_changes: false }),
    });
    renderPage();
    await screen.findByRole("heading", { name: "Customer lookup" });
    expect(screen.queryByText("Unpublished changes")).not.toBeInTheDocument();
    const publish = screen.getByRole("button", { name: "Publish" });
    expect(publish).toBeDisabled();
    expect(publish).toHaveAttribute("title", "Version 2 is already published.");
  });

  it("lists the nine tabs in order, each with an agent id; Code is the default", async () => {
    routeFetch(fetchStub, { [`GET ${SVC}`]: () => service() });
    renderPage();
    await screen.findByRole("heading", { name: "Customer lookup" });
    const tabs = screen.getAllByRole("tab");
    expect(tabs.map((t) => t.textContent)).toEqual([
      "Code",
      "Packages",
      "Network",
      "Auth",
      "Settings",
      "Secrets",
      "Versions",
      "Try it",
      "Status",
    ]);
    expect(tabs.map((t) => t.getAttribute("data-agent-id"))).toEqual([
      "service-tab-code",
      "service-tab-packages",
      "service-tab-network",
      "service-tab-auth",
      "service-tab-settings",
      "service-tab-secrets",
      "service-tab-versions",
      "service-tab-try",
      "service-tab-status",
    ]);
    expect(screen.getByRole("tab", { name: "Code" })).toHaveAttribute("aria-selected", "true");
    expect(screen.getByRole("textbox", { name: /^Code/ })).toBeVisible();
  });

  it("follows ?tab= in the URL and writes the URL when a tab is chosen", async () => {
    routeFetch(fetchStub, {
      [`GET ${SVC}`]: () => service(),
      [`GET ${SVC}/secrets`]: () => ({ secrets: [], referenced: [], missing: [] }),
    });
    nav.set("tab=network");
    renderPage();
    await screen.findByRole("heading", { name: "Customer lookup" });
    expect(screen.getByRole("tab", { name: "Network" })).toHaveAttribute("aria-selected", "true");
    expect(screen.getByLabelText("Network allowlist")).toBeVisible();
    expect(screen.getByRole("textbox", { name: /^Code/, hidden: true })).not.toBeVisible();

    const user = userEvent.setup();
    await user.click(screen.getByRole("tab", { name: "Secrets" }));
    expect(nav.get().get("tab")).toBe("secrets");
    expect(await screen.findByRole("table", { name: "Secrets" })).toBeInTheDocument();
  });

  it("treats an unknown tab as Code", async () => {
    routeFetch(fetchStub, { [`GET ${SVC}`]: () => service() });
    nav.set("tab=nonsense");
    renderPage();
    await screen.findByRole("heading", { name: "Customer lookup" });
    expect(screen.getByRole("tab", { name: "Code" })).toHaveAttribute("aria-selected", "true");
  });

  it("shows the server's sentence when the service cannot be loaded", async () => {
    routeFetch(fetchStub, {
      [`GET ${SVC}`]: () => jsonResponse({ detail: "Service not found" }, 404),
    });
    renderPage();
    expect(await screen.findByText("Service not found")).toBeInTheDocument();
  });
});

describe("Code tab", () => {
  it("shows the draft's code and saves only `source` as a new version", async () => {
    const saved = service({
      source: "new code",
      latest_revision: revision({ id: "rev-3", number: 3, status: "queued" }),
      draft_revision: revision({ id: "rev-2", number: 2 }),
    });
    routeFetch(fetchStub, {
      [`GET ${SVC}`]: () => service(),
      [`PATCH ${SVC}`]: () => saved,
    });
    const user = userEvent.setup();
    renderPage();
    const code = await screen.findByRole("textbox", { name: /^Code/ });
    expect(code).toHaveValue(service().source);
    expect(code).toHaveAttribute("wrap", "off");
    expect(code).toHaveAttribute("spellcheck", "false");

    const save = screen.getByRole("button", { name: /Save as new version/ });
    expect(save).toBeDisabled();
    expect(save).toHaveTextContent("Save as new version (v3)");
    expect(
      screen.getByText(/context\.user.*context\.credential.*context\.oauth_token.*context\.log/)
    ).toBeInTheDocument();

    await user.clear(code);
    await user.type(code, "new code");
    expect(save).toBeEnabled();
    await user.click(save);

    expect(await screen.findByTestId("service-code-saved")).toHaveTextContent(
      "Saved as version 3. It is a draft: employees keep calling version 1 until you publish it."
    );
    expect(calls(fetchStub, "PATCH")[0].body).toEqual({ source: "new code" });
    expect(screen.getByText("Extracting tools…")).toBeInTheDocument();
  });

  it("tells a first save that nobody can call the service until a version is published", async () => {
    routeFetch(fetchStub, {
      [`GET ${SVC}`]: () => service({ published_revision: null, published_at: null }),
      [`PATCH ${SVC}`]: () =>
        service({
          published_revision: null,
          source: "x",
          latest_revision: revision({ id: "rev-3", number: 3, status: "succeeded" }),
        }),
    });
    const user = userEvent.setup();
    renderPage();
    const code = await screen.findByRole("textbox", { name: /^Code/ });
    await user.type(code, "x");
    await user.click(screen.getByRole("button", { name: /Save as new version/ }));
    expect(await screen.findByTestId("service-code-saved")).toHaveTextContent(
      "Saved as version 3. It is a draft: nobody can call this service until you publish a version."
    );
  });

  it("warns, without blocking, about a credential written in the code", async () => {
    const warnings = [
      {
        line: 2,
        kind: "stored_secret",
        message:
          'Line 2 contains the value of the secret API_KEY. Remove it and read context.secrets["API_KEY"] instead.',
      },
      {
        line: 5,
        kind: "credential_literal",
        message:
          'Line 5 looks like a password, key or token written in the code. Put it in the Secrets tab and read it as context.secrets["NAME"].',
      },
    ];
    routeFetch(fetchStub, {
      [`GET ${SVC}`]: () => service(),
      [`PATCH ${SVC}`]: () =>
        service({
          source: "x",
          source_warnings: warnings,
          latest_revision: revision({ id: "rev-3", number: 3, status: "succeeded" }),
        }),
    });
    const user = userEvent.setup();
    renderPage();
    await user.type(await screen.findByRole("textbox", { name: /^Code/ }), "x");
    await user.click(screen.getByRole("button", { name: /Save as new version/ }));
    // The save went through ...
    expect(await screen.findByTestId("service-code-saved")).toHaveTextContent("Saved as version 3");
    // ... and each warning is listed with its line.
    const list = await screen.findByTestId("service-source-warnings");
    expect(within(list).getAllByRole("listitem")).toHaveLength(2);
    expect(list).toHaveTextContent("Line 2 contains the value of the secret API_KEY");
    expect(list).toHaveTextContent("Line 5 looks like a password, key or token");
    expect(within(list).getByRole("button", { name: "Go to line 5" })).toBeInTheDocument();
    expect(list).not.toHaveAttribute("role", "alert");
    // It does not claim a save: the same list shows when the warnings come from a read.
    expect(list).not.toHaveTextContent(/save went through/i);
  });

  it("says so when a save changed nothing", async () => {
    routeFetch(fetchStub, {
      [`GET ${SVC}`]: () => service(),
      [`PATCH ${SVC}`]: () => service({ source: "same" }),
    });
    const user = userEvent.setup();
    renderPage();
    await user.type(await screen.findByRole("textbox", { name: /^Code/ }), "z");
    await user.click(screen.getByRole("button", { name: /Save as new version/ }));
    expect(await screen.findByTestId("service-code-saved")).toHaveTextContent(
      "No change: the code is the same as version 2."
    );
  });

  it("shows a refused save under the editor", async () => {
    routeFetch(fetchStub, {
      [`GET ${SVC}`]: () => service(),
      [`PATCH ${SVC}`]: () =>
        jsonResponse(
          { detail: { code: "source_too_large", field: "source", message: "Too big." } },
          422
        ),
    });
    const user = userEvent.setup();
    renderPage();
    await user.type(await screen.findByRole("textbox", { name: /^Code/ }), "z");
    await user.click(screen.getByRole("button", { name: /Save as new version/ }));
    expect(await screen.findByText("Too big.")).toBeInTheDocument();
  });

  it("re-reads the service while the tools are extracted, then lists them", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const queued = service({
      latest_revision: revision({ id: "rev-3", number: 3, status: "queued" }),
    });
    const done = service({
      latest_revision: revision({ id: "rev-3", number: 3, status: "succeeded" }),
      draft_revision: revision({ id: "rev-3", number: 3 }),
      tools: [
        tool({ name: "greet" }),
        tool({ name: "wipe", read_only: false, destructive: true, description: "Erase it." }),
      ],
    });
    let reads = 0;
    routeFetch(fetchStub, {
      [`GET ${SVC}`]: () => {
        reads += 1;
        return reads < 3 ? queued : done;
      },
    });
    renderPage();
    expect(await screen.findByText("Extracting tools…")).toBeInTheDocument();
    await act(async () => {
      await vi.advanceTimersByTimeAsync(2_100);
    });
    expect(reads).toBe(2);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(2_100);
    });
    const list = await screen.findByRole("list", { name: "Tools" });
    expect(within(list).getByText("wipe")).toBeInTheDocument();
    expect(within(list).getByText("Read-only")).toBeInTheDocument();
    expect(within(list).getByText("Destructive")).toBeInTheDocument();
    expect(within(list).getByText("Erase it.")).toBeInTheDocument();
    // It stops once the version has finished.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(10_000);
    });
    expect(reads).toBe(3);
  });

  describe("an error that names a line", () => {
    const SOURCE = "line one\nline two\nline three";
    const FAILED = service({
      source: SOURCE,
      latest_revision: revision({
        id: "rev-3",
        number: 3,
        status: "failed",
        error: "SyntaxError (line 2): invalid syntax",
      }),
      tools: [],
    });

    it("shows the error, the line, and selects that line in the code", async () => {
      routeFetch(fetchStub, { [`GET ${SVC}`]: () => FAILED });
      const user = userEvent.setup();
      renderPage();
      expect(await screen.findByTestId("service-extraction-error")).toHaveTextContent(
        "SyntaxError (line 2): invalid syntax"
      );
      expect(screen.getByTestId("error-line-hint")).toHaveTextContent("line 2");
      await user.click(screen.getByRole("button", { name: "Go to line 2" }));
      const code = screen.getByRole("textbox", { name: /^Code/ }) as HTMLTextAreaElement;
      expect(code).toHaveFocus();
      expect(code.value.slice(code.selectionStart, code.selectionEnd)).toBe("line two");
    });

    it("also works from the Status tab, which switches to Code", async () => {
      routeFetch(fetchStub, {
        [`GET ${SVC}`]: () => FAILED,
        [`GET ${SVC}/containers`]: () => [],
      });
      routeFetch(fetchStub, {
        [`GET ${SVC}`]: () => FAILED,
        [`GET ${BASE}/containers`]: () => [],
      });
      nav.set("tab=status");
      const user = userEvent.setup();
      renderPage();
      await user.click(await screen.findByRole("button", { name: "Go to line 2" }));
      expect(nav.get().get("tab")).toBe("code");
      const code = screen.getByRole("textbox", { name: /^Code/ }) as HTMLTextAreaElement;
      await waitFor(() => expect(code).toHaveFocus());
      expect(code.value.slice(code.selectionStart, code.selectionEnd)).toBe("line two");
    });

    it("offers no button when the error names no line", async () => {
      routeFetch(fetchStub, {
        [`GET ${SVC}`]: () =>
          service({
            latest_revision: revision({ id: "r", number: 3, status: "failed", error: "timed out" }),
          }),
      });
      renderPage();
      expect(await screen.findByTestId("service-extraction-error")).toHaveTextContent("timed out");
      expect(screen.queryByRole("button", { name: /Go to line/ })).not.toBeInTheDocument();
    });
  });

  it("keeps unsaved code when another tab is opened and closed", async () => {
    routeFetch(fetchStub, { [`GET ${SVC}`]: () => service() });
    const user = userEvent.setup();
    renderPage();
    const code = await screen.findByRole("textbox", { name: /^Code/ });
    fireEvent.change(code, { target: { value: "unsaved work" } });
    expect(screen.getByRole("tab", { name: /Code/ })).toHaveTextContent("unsaved changes");

    await user.click(screen.getByRole("tab", { name: "Network" }));
    await user.click(screen.getByRole("tab", { name: /Code/ }));
    expect(screen.getByRole("textbox", { name: /^Code/ })).toHaveValue("unsaved work");
  });
});

describe("Publish", () => {
  const V1_TOOLS = [tool({ name: "greet" }), tool({ name: "old_tool" })];
  const DRAFT_TOOLS = [tool({ name: "greet" }), tool({ name: "new_tool" })];

  function serve(extra: Record<string, () => unknown> = {}) {
    const published = service({
      published_revision: revision({ id: "rev-2", number: 2 }),
      has_unpublished_changes: false,
      tools: DRAFT_TOOLS,
      manifest_tool_names: ["greet", "new_tool"],
    });
    routeFetch(fetchStub, {
      [`GET ${SVC}`]: () => service({ tools: DRAFT_TOOLS }),
      [`GET ${SVC}/revisions/rev-1`]: () => ({
        ...revision(),
        source: "v1",
        tools: V1_TOOLS,
        diff_from_previous: null,
        previous_number: null,
        diff_truncated: false,
        published: true,
      }),
      [`POST ${SVC}/revisions/rev-2/publish`]: () => published,
      ...extra,
    });
  }

  it("asks plainly, lists the tool changes, publishes and updates the header", async () => {
    serve();
    const user = userEvent.setup();
    renderPage();
    await user.click(await screen.findByRole("button", { name: "Publish" }));

    const dialog = await screen.findByRole("dialog");
    expect(dialog).toHaveTextContent(
      "Publish version 2? Every new call from employees moves to it. A call already running finishes on the version it started with. You can roll back by publishing an older version."
    );
    expect(within(dialog).queryByRole("textbox")).not.toBeInTheDocument();
    const changes = await within(dialog).findByTestId("publish-tool-changes");
    await waitFor(() => expect(changes).toHaveTextContent("Added: new_tool"));
    expect(changes).toHaveTextContent("Removed: old_tool");

    await user.click(within(dialog).getByRole("button", { name: "Publish" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    expect(calls(fetchStub, "POST").map((c) => c.path)).toEqual([`${SVC}/revisions/rev-2/publish`]);
    expect(screen.getByTestId("service-publish-state")).toHaveTextContent("Published: v2");
    expect(screen.queryByText("Unpublished changes")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Publish" })).toBeDisabled();
  });

  it("Cancel publishes nothing", async () => {
    serve();
    const user = userEvent.setup();
    renderPage();
    await user.click(await screen.findByRole("button", { name: "Publish" }));
    await user.click(
      within(await screen.findByRole("dialog")).getByRole("button", { name: "Cancel" })
    );
    expect(calls(fetchStub, "POST")).toEqual([]);
  });

  it("keeps the confirm open with the server's refusal", async () => {
    serve({
      [`POST ${SVC}/revisions/rev-2/publish`]: () =>
        jsonResponse(
          {
            detail: {
              code: "revision_not_succeeded",
              field: null,
              message: "Only a succeeded version can be published.",
            },
          },
          422
        ),
    });
    const user = userEvent.setup();
    renderPage();
    await user.click(await screen.findByRole("button", { name: "Publish" }));
    const dialog = await screen.findByRole("dialog");
    await user.click(within(dialog).getByRole("button", { name: "Publish" }));
    expect(await screen.findByTestId("publish-error")).toHaveTextContent(
      "Only a succeeded version can be published."
    );
    expect(screen.getByRole("dialog")).toBeInTheDocument();
  });

  it("is disabled, with the reason, while the draft's tools are being extracted", async () => {
    routeFetch(fetchStub, {
      [`GET ${SVC}`]: () =>
        service({
          draft_revision: revision({ id: "rev-3", number: 3, status: "running" }),
          latest_revision: revision({ id: "rev-3", number: 3, status: "running" }),
        }),
    });
    renderPage();
    const publish = await screen.findByRole("button", { name: "Publish" });
    expect(publish).toBeDisabled();
    expect(publish).toHaveAttribute(
      "title",
      "The tools of this version are still being extracted."
    );
  });

  it("is disabled when the draft failed", async () => {
    routeFetch(fetchStub, {
      [`GET ${SVC}`]: () =>
        service({ draft_revision: revision({ id: "rev-3", number: 3, status: "failed" }) }),
    });
    renderPage();
    const publish = await screen.findByRole("button", { name: "Publish" });
    expect(publish).toBeDisabled();
    expect(publish).toHaveAttribute("title", "This version failed, so it cannot be published.");
  });

  it("publishes a first version with its own wording and no comparison to make", async () => {
    routeFetch(fetchStub, {
      [`GET ${SVC}`]: () => service({ published_revision: null, published_at: null }),
      [`POST ${SVC}/revisions/rev-2/publish`]: () => service(),
    });
    const user = userEvent.setup();
    renderPage();
    await user.click(await screen.findByRole("button", { name: "Publish" }));
    const dialog = await screen.findByRole("dialog");
    expect(dialog).toHaveTextContent(
      "Publish version 2? Employees can call this service's tools from then on."
    );
    await waitFor(() => expect(dialog).toHaveTextContent("Added: greet"));
  });
});

describe("an assistant navigate", () => {
  function agentNavigate() {
    act(() => {
      window.dispatchEvent(
        new CustomEvent(AGENT_NAVIGATE_EVENT, { detail: { route: "/admin/tools/services/svc-1" } })
      );
    });
  }

  it("re-seeds a clean editor from the reloaded service", async () => {
    let current = service();
    routeFetch(fetchStub, { [`GET ${SVC}`]: () => current });
    renderPage();
    expect(await screen.findByRole("textbox", { name: /^Code/ })).toHaveValue(current.source);
    current = service({ source: "changed by the assistant", display_name: "Renamed" });
    agentNavigate();
    await waitFor(() =>
      expect(screen.getByRole("textbox", { name: /^Code/ })).toHaveValue("changed by the assistant")
    );
    expect(screen.queryByTestId("service-stale-notice")).not.toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "Renamed" })).toBeInTheDocument();
  });

  it("keeps unsaved edits and says so", async () => {
    let current = service();
    routeFetch(fetchStub, { [`GET ${SVC}`]: () => current });
    renderPage();
    const code = await screen.findByRole("textbox", { name: /^Code/ });
    fireEvent.change(code, { target: { value: "my unsaved code" } });
    current = service({ source: "changed by the assistant", display_name: "Renamed" });
    agentNavigate();
    expect(await screen.findByTestId("service-stale-notice")).toHaveTextContent(
      "The assistant changed this service. Your unsaved edits are kept."
    );
    expect(screen.getByRole("textbox", { name: /^Code/ })).toHaveValue("my unsaved code");
    // The header still shows the assistant's change.
    expect(screen.getByRole("heading", { name: "Renamed" })).toBeInTheDocument();
  });
});

describe("StrictMode", () => {
  it("seeds the editor once: a second read never overwrites what was typed", async () => {
    let reads = 0;
    let releaseSecond: () => void = () => {};
    const second = new Promise<void>((resolve) => {
      releaseSecond = resolve;
    });
    fetchStub.mockImplementation((url: string) => {
      if ((url as string).endsWith(SVC)) {
        reads += 1;
        if (reads === 1) return Promise.resolve(jsonResponse(service({ source: "first read" })));
        return second.then(() => jsonResponse(service({ source: "second read" })));
      }
      return Promise.resolve(jsonResponse({ detail: "unrouted" }, 404));
    });
    renderPage(true);
    const code = await screen.findByRole("textbox", { name: /^Code/ });
    expect(code).toHaveValue("first read");
    fireEvent.change(code, { target: { value: "typed meanwhile" } });
    releaseSecond();
    await act(async () => {
      await Promise.resolve();
    });
    expect(screen.getByRole("textbox", { name: /^Code/ })).toHaveValue("typed meanwhile");
  });
});

describe("Export definition", () => {
  it("opens the export panel from the header, suggesting the id and the imported version", async () => {
    routeFetch(fetchStub, {
      [`GET ${SVC}`]: () =>
        service({
          imported_from: {
            id: "imp-1",
            kind: "service",
            definition_id: "customer-lookup",
            definition_version: "2.3.0",
            source: null,
            files: [],
            service_revision_id: null,
            imported_by: null,
            imported_by_name: null,
            imported_at: "2026-10-30T09:00:00Z",
          },
        }),
      [`GET ${SVC}/revisions`]: () => [revision()],
    });
    renderPage();
    await screen.findByRole("heading", { name: "Customer lookup" });
    expect(screen.queryByTestId("export-definition-panel")).not.toBeInTheDocument();

    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: "Export definition" }));
    expect(screen.getByTestId("export-definition-panel")).toBeInTheDocument();
    expect(screen.getByLabelText("Definition id")).toHaveValue("customer-lookup");
    expect(screen.getByLabelText("Version")).toHaveValue("2.3.0");
    expect(await screen.findByLabelText("Code to export")).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Close" }));
    expect(screen.queryByTestId("export-definition-panel")).not.toBeInTheDocument();
  });
});

describe("An OAuth service without a client", () => {
  it("says so and marks the Auth tab until the client id is entered", async () => {
    routeFetch(fetchStub, {
      [`GET ${SVC}`]: () =>
        service({
          auth_type: "oauth",
          oauth_authorize_url: "https://idp.example.com/a",
          oauth_token_url: "https://idp.example.com/t",
          oauth_client_id: null,
          enabled: false,
        }),
    });
    renderPage();
    const note = await screen.findByTestId("service-oauth-client-missing");
    expect(note).toHaveTextContent(
      "This service has no OAuth client yet. Enter the client id and secret on the Auth tab before enabling it."
    );
    expect(screen.getByRole("tab", { name: /^Auth.*needs attention/ })).toBeInTheDocument();
    expect(screen.getByRole("tab", { name: "Code" })).toBeInTheDocument();
  });

  it("shows nothing once the client is set, or for other sign-in kinds", async () => {
    routeFetch(fetchStub, {
      [`GET ${SVC}`]: () =>
        service({ auth_type: "oauth", oauth_client_id: "cid", has_oauth_client_secret: true }),
    });
    renderPage();
    await screen.findByRole("heading", { name: "Customer lookup" });
    expect(screen.queryByTestId("service-oauth-client-missing")).not.toBeInTheDocument();
    expect(screen.queryByText(/needs attention/)).not.toBeInTheDocument();
  });
});

describe("Update available", () => {
  it("offers the reviewed update on a service imported from a source, and not otherwise", async () => {
    routeFetch(fetchStub, {
      [`GET ${SVC}`]: () =>
        service({
          update_available: { version: "1.2.0", source_id: "src-1", source_name: "Acme mirror" },
        }),
      [`GET ${SVC}/revisions`]: () => [revision()],
    });
    renderPage();
    await screen.findByRole("heading", { name: "Customer lookup" });
    expect(await screen.findByTestId("definition-update-note")).toHaveTextContent(
      "Update available: v1.2.0"
    );
  });

  it("shows no note when nothing is on offer", async () => {
    routeFetch(fetchStub, {
      [`GET ${SVC}`]: () => service(),
      [`GET ${SVC}/revisions`]: () => [revision()],
    });
    renderPage();
    await screen.findByRole("heading", { name: "Customer lookup" });
    expect(screen.queryByTestId("definition-update-note")).not.toBeInTheDocument();
  });
});
