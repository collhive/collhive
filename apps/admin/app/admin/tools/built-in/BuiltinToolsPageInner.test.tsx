/**
 * Sociable tests for the admin Built-in tab.
 *
 * Cluster: BuiltinToolsPageInner → BuiltinToolCard → Input / Btn / Pill →
 * lib/builtinTools → useClient (real) → fetch (seam). External seams
 * mocked: fetch, next/navigation.
 *
 * Behaviour verified:
 *   1. The tool, its description, read-only pill, "used by N personas" and
 *      the hint "Attach to a persona to make it available." render.
 *   2. The size limit field starts at the stored value, validates 1–64 inline
 *      (Save held back), and Save PUTs the whole settings object.
 *   3. A server refusal is shown inline and the field keeps the admin's value.
 *   4. Disable / Enable go through the generic MCP-server routes.
 *   5. Each tool card has an "Input schema" disclosure: closed
 *      by default, keyboard operable, showing the schema from the server's
 *      synthesised manifest; loading, error and absent-from-manifest states.
 */
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AuthProvider } from "@/lib/auth";
import { BuiltinToolsPageInner } from "./BuiltinToolsPageInner";

const fetchStub = vi.hoisted(() => {
  const stub = vi.fn();
  vi.stubGlobal("fetch", stub);
  return stub;
});

vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: vi.fn() }),
  usePathname: () => "/admin/tools/built-in",
}));

process.env.NEXT_PUBLIC_API_URL = "http://localhost:8000";

function jsonResponse(data: unknown, status = 200): Response {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function listing(over: Record<string, unknown> = {}, maxMb = 25) {
  return {
    server_id: "srv-1",
    server_name: "builtin",
    display_name: "Built-in tools",
    enabled: true,
    tools: [
      {
        name: "download_file",
        description: "Give the user a file to download.",
        read_only: true,
        persona_count: 2,
        settings: { max_file_mb: maxMb },
        settings_schema: {
          type: "object",
          properties: {
            max_file_mb: {
              type: "integer",
              minimum: 1,
              maximum: 64,
              default: 25,
              description: "The largest file the tool hands out, in MB.",
            },
          },
        },
      },
    ],
    always_on_tools: [
      {
        name: "read_more",
        description: "Read more of a tool result that was cut.",
        availability: "Always on — offered automatically when a tool result was cut",
        input_schema: READ_MORE_SCHEMA,
      },
    ],
    ...over,
  };
}

const READ_MORE_SCHEMA = {
  type: "object",
  properties: { call: { type: "string" }, from: { type: "integer", minimum: 0 } },
  required: ["call"],
};

const DOWNLOAD_SCHEMA = {
  type: "object",
  properties: { path: { type: "string" } },
  required: ["path"],
};

/** URL-routed fetch: the manifest route answers `manifest`, everything else the listing. */
function routeFetch(
  manifest: () => Response = () =>
    jsonResponse([
      {
        name: "download_file",
        description: "Give the user a file to download.",
        input_schema: DOWNLOAD_SCHEMA,
        mutating: false,
        used_by: [],
      },
    ]),
  rest: (url: string, init?: RequestInit) => Response = () => jsonResponse(listing())
) {
  fetchStub.mockImplementation(async (url: string, init?: RequestInit) => {
    if (/\/api\/admin\/tools\/mcp-servers\/[^/]+\/tools$/.test(String(url))) return manifest();
    return rest(String(url), init);
  });
}

function calls(method: string, suffix: string) {
  return fetchStub.mock.calls.filter(
    ([url, init]) =>
      String(url).endsWith(suffix) && ((init as RequestInit)?.method ?? "GET") === method
  );
}

function renderPage() {
  return render(
    <AuthProvider>
      <BuiltinToolsPageInner />
    </AuthProvider>
  );
}

beforeEach(() => {
  fetchStub.mockReset();
});

describe("BuiltinToolsPageInner", () => {
  it("lists the tool with its facts and the attach hint", async () => {
    routeFetch();
    renderPage();
    expect(await screen.findByText("download_file")).toBeInTheDocument();
    expect(screen.getByText("Give the user a file to download.")).toBeInTheDocument();
    expect(screen.getByText("Read-only")).toBeInTheDocument();
    expect(screen.getByTestId("builtin-tool-persona-count-download_file")).toHaveTextContent(
      "Used by 2 personas"
    );
    expect(screen.getByText(/Attach to a persona to make it available\./)).toBeInTheDocument();
    expect(screen.getByText("Enabled")).toBeInTheDocument();
    expect(screen.getByLabelText("Maximum file size (MB)")).toHaveValue(25);
  });

  it("lists read_more as always on, with no settings, persona count or Save", async () => {
    routeFetch();
    renderPage();
    const row = await screen.findByRole("region", { name: "read_more" });
    expect(within(row).getByText("Always on")).toBeInTheDocument();
    expect(screen.getByTestId("builtin-always-on-availability-read_more")).toHaveTextContent(
      "Always on — offered automatically when a tool result was cut"
    );
    expect(within(row).getByText("Read more of a tool result that was cut.")).toBeInTheDocument();
    // Its only control is the read-only Input schema disclosure.
    expect(
      within(row)
        .getAllByRole("button")
        .map((b) => b.textContent)
    ).toEqual(["Input schema"]);
    expect(within(row).queryByRole("spinbutton")).not.toBeInTheDocument();
    expect(screen.queryByTestId("builtin-tool-persona-count-read_more")).not.toBeInTheDocument();
    // The attachable tool still has its own Save; the always-on row has none.
    expect(screen.getAllByRole("button", { name: "Save" })).toHaveLength(1);
  });

  it("shows no always-on section when the server lists none", async () => {
    routeFetch(undefined, () => jsonResponse(listing({ always_on_tools: [] })));
    renderPage();
    await screen.findByText("download_file");
    expect(screen.queryByRole("region", { name: "read_more" })).not.toBeInTheDocument();
  });

  it("validates the size limit inline and holds Save back", async () => {
    routeFetch();
    renderPage();
    const input = await screen.findByLabelText("Maximum file size (MB)");
    const save = screen.getByRole("button", { name: "Save" });
    expect(save).toBeDisabled(); // nothing changed

    for (const bad of ["0", "65", "2.5"]) {
      await userEvent.clear(input);
      await userEvent.type(input, bad);
      expect(await screen.findByText("Enter a whole number from 1 to 64.")).toBeInTheDocument();
      expect(save).toBeDisabled();
    }
    await userEvent.clear(input);
    expect(save).toBeDisabled(); // empty

    await userEvent.type(input, "40");
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(save).toBeEnabled();
  });

  it("saves the whole settings object and shows the stored value", async () => {
    routeFetch(undefined, (url, init) =>
      url.endsWith("/settings") && init?.method === "PUT"
        ? jsonResponse(listing({}, 40))
        : jsonResponse(listing())
    );
    renderPage();
    const input = await screen.findByLabelText("Maximum file size (MB)");
    await userEvent.clear(input);
    await userEvent.type(input, "40");
    await userEvent.click(screen.getByRole("button", { name: "Save" }));

    await waitFor(() =>
      expect(calls("PUT", "/api/admin/tools/built-in/download_file/settings")).toHaveLength(1)
    );
    const [, init] = calls("PUT", "/settings")[0];
    expect(JSON.parse((init as RequestInit).body as string)).toEqual({
      settings: { max_file_mb: 40 },
    });
    await waitFor(() => expect(screen.getByLabelText("Maximum file size (MB)")).toHaveValue(40));
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
  });

  it("shows a refusal from the server and keeps the typed value", async () => {
    routeFetch(undefined, (url, init) =>
      url.endsWith("/settings") && init?.method === "PUT"
        ? jsonResponse({ detail: "max_file_mb: refused by the server" }, 422)
        : jsonResponse(listing())
    );
    renderPage();
    const input = await screen.findByLabelText("Maximum file size (MB)");
    await userEvent.clear(input);
    await userEvent.type(input, "40");
    await userEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("refused by the server");
    expect(input).toHaveValue(40);
  });

  it("disables and re-enables the server through the generic routes", async () => {
    let enabled = true;
    routeFetch(undefined, (url, init) => {
      if (url.endsWith("/disable")) enabled = false;
      if (url.endsWith("/enable")) enabled = true;
      return jsonResponse(init?.method === "POST" ? {} : listing({ enabled }));
    });
    renderPage();
    await userEvent.click(await screen.findByRole("button", { name: "Disable" }));
    await waitFor(() =>
      expect(calls("POST", "/api/admin/tools/mcp-servers/srv-1/disable")).toHaveLength(1)
    );
    expect(await screen.findByText("Disabled")).toBeInTheDocument();
    expect(screen.getByText(/no persona is offered them/)).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Enable" }));
    await waitFor(() =>
      expect(calls("POST", "/api/admin/tools/mcp-servers/srv-1/enable")).toHaveLength(1)
    );
    expect(await screen.findByText("Enabled")).toBeInTheDocument();
  });

  it("each tool has an Input schema disclosure: collapsed by default, keyboard operable, read-only JSON", async () => {
    const user = userEvent.setup();
    routeFetch();
    renderPage();
    const card = await screen.findByRole("region", { name: "download_file" });
    const toggle = within(card).getByRole("button", { name: "Input schema" });
    await waitFor(() => expect(calls("GET", "/mcp-servers/srv-1/tools")).toHaveLength(1));
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    expect(within(card).queryByText(/"required"/)).not.toBeInTheDocument();

    toggle.focus();
    await user.keyboard("{Enter}");
    expect(toggle).toHaveAttribute("aria-expanded", "true");
    const region = document.getElementById(toggle.getAttribute("aria-controls") as string);
    expect(region).not.toBeNull();
    expect(region?.querySelector("pre")?.textContent).toBe(
      JSON.stringify(DOWNLOAD_SCHEMA, null, 2)
    );
    expect(region?.querySelector("textarea, input")).toBeNull();

    await user.keyboard(" ");
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    expect(within(card).queryByText(/"required"/)).not.toBeInTheDocument();
  });

  it("each tool has an Ask before running control saved against the built-in server", async () => {
    const user = userEvent.setup();
    routeFetch(
      () =>
        jsonResponse([
          {
            name: "download_file",
            description: "d",
            input_schema: DOWNLOAD_SCHEMA,
            mutating: false,
            used_by: [],
            ask_mode: "default",
            asks: false,
          },
        ]),
      (url, init) =>
        url.endsWith("/tools/download_file/ask") && init?.method === "PUT"
          ? jsonResponse({
              mcp_server_id: "srv-1",
              tool: "download_file",
              previous: "default",
              mode: "ask",
            })
          : jsonResponse(listing())
    );
    renderPage();
    const card = await screen.findByRole("region", { name: "download_file" });
    const select = await within(card).findByLabelText("Ask before running");
    expect(within(card).getByText("Default: doesn't ask")).toBeInTheDocument();
    await user.selectOptions(select, "ask");
    await waitFor(() =>
      expect(
        calls("PUT", "/api/admin/tools/mcp-servers/srv-1/tools/download_file/ask")
      ).toHaveLength(1)
    );
    expect(await within(card).findByText("Always asks")).toBeInTheDocument();
  });

  it("the always-on read_more card shows its own schema, not the manifest's", async () => {
    const user = userEvent.setup();
    routeFetch();
    renderPage();
    const row = await screen.findByRole("region", { name: "read_more" });
    await user.click(within(row).getByRole("button", { name: "Input schema" }));
    expect(row.querySelector("pre")?.textContent).toBe(JSON.stringify(READ_MORE_SCHEMA, null, 2));
  });

  it("an open Input schema survives a successful Save", async () => {
    const user = userEvent.setup();
    routeFetch(undefined, (url, init) =>
      url.endsWith("/settings") && init?.method === "PUT"
        ? jsonResponse(listing({}, 40))
        : jsonResponse(listing())
    );
    renderPage();
    const card = await screen.findByRole("region", { name: "download_file" });
    await user.click(within(card).getByRole("button", { name: "Input schema" }));
    const input = await screen.findByLabelText("Maximum file size (MB)");
    await user.clear(input);
    await user.type(input, "40");
    await user.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(screen.getByLabelText("Maximum file size (MB)")).toHaveValue(40));
    expect(
      within(screen.getByRole("region", { name: "download_file" })).getByRole("button", {
        name: "Input schema",
      })
    ).toHaveAttribute("aria-expanded", "true");
  });

  it("a changed stored limit restarts the draft from it: the input shows it and Save is disabled", async () => {
    const user = userEvent.setup();
    // Saving 30 answers with a stored 40 (the server's value, as after a change elsewhere).
    routeFetch(undefined, (url, init) =>
      url.endsWith("/settings") && init?.method === "PUT"
        ? jsonResponse(listing({}, 40))
        : jsonResponse(listing())
    );
    renderPage();
    const input = await screen.findByLabelText("Maximum file size (MB)");
    await user.clear(input);
    await user.type(input, "30");
    await user.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(screen.getByLabelText("Maximum file size (MB)")).toHaveValue(40));
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
  });

  it("says so when the manifest fails", async () => {
    const user = userEvent.setup();
    routeFetch(() => jsonResponse({ detail: "boom" }, 500));
    renderPage();
    const card = await screen.findByRole("region", { name: "download_file" });
    await waitFor(() => expect(calls("GET", "/mcp-servers/srv-1/tools")).toHaveLength(1));
    await user.click(within(card).getByRole("button", { name: "Input schema" }));
    expect(
      await within(card).findByText("The input schema could not be loaded.")
    ).toBeInTheDocument();
  });

  it("shows a load failure", async () => {
    fetchStub.mockResolvedValue(jsonResponse({ detail: "boom" }, 500));
    renderPage();
    expect(await screen.findByRole("alert")).toHaveTextContent("boom");
  });
});
