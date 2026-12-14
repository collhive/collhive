/**
 * Sociable tests for Try it with files: a tool parameter marked as
 * an attachment gets a file input; the file is sent for that run only (as the
 * request's `files`, keyed by an `<attachment:N>` token the argument holds); the
 * files the call sent come back in the response and are offered as downloads.
 *
 * Cluster: ServiceEditPageInner -> ServiceTryTab / TryFileInputs / TryResult /
 * TryFilesSent -> useClient (real) -> fetch (seam). Mocked: fetch, next/navigation.
 */
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterAll, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";
import { AuthProvider } from "@/lib/auth";
import {
  BASE,
  calls,
  installReplaceState,
  loadedPageBudget,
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

const UPLOAD = tool({
  name: "upload",
  description: "Upload a file.",
  read_only: true,
  input_schema: {
    type: "object",
    properties: {
      file: {
        type: "string",
        description: "The file to upload.",
        "x-collhive-attachment": true,
      },
      folder: { type: "string", description: "Where to put it.", default: "/inbox" },
      extra: { type: "string", "x-collhive-attachment": true },
    },
    required: ["file"],
  },
});

function tryResponse(over: Record<string, unknown> = {}) {
  return {
    outcome: "ok",
    ok: true,
    result: { stored: true },
    error: null,
    logs: [],
    logs_dropped: 0,
    crash: null,
    stderr_tail: null,
    files: [],
    duration_ms: 12,
    revision_id: "rev-2",
    revision_number: 2,
    source_hash: "h",
    needs_credential: null,
    needs_oauth: false,
    ...over,
  };
}

function serve(over: Record<string, unknown> = {}) {
  routeFetch(fetchStub, {
    [`GET ${SVC}`]: () => service({ tools: [UPLOAD] }),
    [`GET ${SVC}/revisions`]: () => [revision({ id: "rev-2", number: 2 })],
    [`POST ${SVC}/try`]: () => tryResponse(over),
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

let restoreAsyncBudget = () => {};
beforeAll(() => {
  installReplaceState();
  restoreAsyncBudget = loadedPageBudget();
});
afterAll(() => restoreAsyncBudget());
beforeEach(() => {
  fetchStub.mockReset();
  localStorage.clear();
});

describe("Try it: a file parameter", () => {
  it("gets a file input with the parameter's description and the not-stored note, and stays out of the JSON", async () => {
    serve();
    renderPage();
    const input = await screen.findByLabelText("File for file");
    expect(input).toHaveAttribute("type", "file");
    const section = screen.getByTestId("try-files-file");
    expect(section).toHaveTextContent("file");
    expect(section).toHaveTextContent("required");
    expect(section).toHaveTextContent("The file to upload.");
    expect(section).toHaveTextContent(
      "Sent to the tool for this run only. CollHive does not store it."
    );
    // The optional file parameter is offered too, as optional.
    expect(screen.getByTestId("try-files-extra")).toHaveTextContent("optional");
    // The arguments start without the file parameters: the file input sets them.
    expect(
      JSON.parse((screen.getByLabelText("Arguments (JSON)") as HTMLTextAreaElement).value)
    ).toEqual({ folder: "/inbox" });
  });

  it("does not run without the required file, and says which", async () => {
    serve();
    const user = userEvent.setup();
    renderPage();
    await user.click(await screen.findByRole("button", { name: "Run" }));
    expect(await screen.findByText('Choose a file for "file".')).toBeInTheDocument();
    expect(tries()).toEqual([]);
  });

  it("sends the chosen file with the run: the argument holds a token, the request carries the file", async () => {
    serve();
    const user = userEvent.setup();
    renderPage();
    const file = new File(["id,total\n1,41\n"], "totals.csv", { type: "text/csv" });
    await user.upload(await screen.findByLabelText("File for file"), file);
    expect(await screen.findByText("totals.csv")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Run" }));
    await waitFor(() => expect(tries()).toHaveLength(1));
    expect(tries()[0].body).toEqual({
      tool: "upload",
      arguments: { folder: "/inbox", file: "<attachment:0>" },
      files: [
        {
          token: "<attachment:0>",
          name: "totals.csv",
          content_type: "text/csv",
          data_base64: btoa("id,total\n1,41\n"),
        },
      ],
    });
    // The Input block shows the token and the file that stood behind it - never the bytes.
    const input = await screen.findByTestId("try-input");
    expect(input).toHaveTextContent('"file": "<attachment:0>"');
    expect(input).toHaveTextContent("<attachment:0> - totals.csv (14 B)");
    expect(input).not.toHaveTextContent(btoa("id,total\n1,41\n"));
  });

  it("can remove a chosen file, and an optional one is simply left out", async () => {
    serve();
    const user = userEvent.setup();
    renderPage();
    await user.upload(await screen.findByLabelText("File for file"), new File(["a"], "a.txt"));
    await user.click(await screen.findByRole("button", { name: "Remove a.txt" }));
    expect(screen.queryByText("a.txt")).not.toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Run" }));
    expect(await screen.findByText('Choose a file for "file".')).toBeInTheDocument();
    await user.upload(screen.getByLabelText("File for file"), new File(["a"], "a.txt"));
    await user.click(screen.getByRole("button", { name: "Run" }));
    await waitFor(() => expect(tries()).toHaveLength(1));
    expect(tries()[0].body.files).toHaveLength(1);
    expect(tries()[0].body.arguments).not.toHaveProperty("extra");
  });

  it("numbers several files by token", async () => {
    serve();
    const user = userEvent.setup();
    renderPage();
    await user.upload(await screen.findByLabelText("File for file"), new File(["a"], "a.txt"));
    await user.upload(screen.getByLabelText("File for extra"), new File(["bb"], "b.txt"));
    await user.click(screen.getByRole("button", { name: "Run" }));
    await waitFor(() => expect(tries()).toHaveLength(1));
    const body = tries()[0].body;
    expect(body.arguments).toMatchObject({ file: "<attachment:0>", extra: "<attachment:1>" });
    expect(body.files.map((f: { token: string; name: string }) => [f.token, f.name])).toEqual([
      ["<attachment:0>", "a.txt"],
      ["<attachment:1>", "b.txt"],
    ]);
  });

  it("refuses a file over what a service tool can read, before sending anything", async () => {
    serve();
    const user = userEvent.setup();
    renderPage();
    const big = new File(["x"], "huge.bin");
    Object.defineProperty(big, "size", { value: 16 * 1024 * 1024 + 1 });
    fireEvent.change(await screen.findByLabelText("File for file"), { target: { files: [big] } });
    expect(
      await screen.findByText(
        "That file is larger than 16 MB, the most a service tool can read in one call."
      )
    ).toBeInTheDocument();
    expect(screen.queryByText("huge.bin")).not.toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Run" }));
    expect(tries()).toEqual([]);
  });
});

describe("Try it: the files a tool sent", () => {
  const SENT = [
    {
      name: "receipt.txt",
      size: 15,
      content_type: "text/plain",
      data_base64: btoa("stored 14 bytes"),
    },
  ];

  async function runWithFile() {
    const user = userEvent.setup();
    renderPage();
    await user.upload(await screen.findByLabelText("File for file"), new File(["a"], "a.txt"));
    await user.click(screen.getByRole("button", { name: "Run" }));
    return user;
  }

  it("lists them by name and size, says they are not stored, and downloads from the response", async () => {
    serve({ files: SENT });
    const created: Blob[] = [];
    const createObjectURL = vi.fn((blob: Blob) => {
      created.push(blob);
      return "blob:receipt";
    });
    const revokeObjectURL = vi.fn();
    vi.stubGlobal("URL", Object.assign(URL, { createObjectURL, revokeObjectURL }));
    const click = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
    const user = await runWithFile();

    const block = await screen.findByTestId("try-files-sent");
    expect(block).toHaveTextContent("receipt.txt");
    expect(block).toHaveTextContent("15 B");
    expect(block).toHaveTextContent(
      "Not stored: these files exist only on this screen. Download what you need."
    );
    await user.click(within(block).getByRole("button", { name: "Download receipt.txt" }));
    expect(created).toHaveLength(1);
    expect(created[0].type).toBe("text/plain");
    expect(await created[0].text()).toBe("stored 14 bytes");
    expect(click).toHaveBeenCalledTimes(1);
    // Revoked after a short delay, so the browser has started the download.
    expect(revokeObjectURL).not.toHaveBeenCalled();
    await waitFor(() => expect(revokeObjectURL).toHaveBeenCalledWith("blob:receipt"), {
      timeout: 3000,
    });
    click.mockRestore();
  });

  it("shows no files block when the call sent none", async () => {
    serve();
    await runWithFile();
    await screen.findByTestId("try-output");
    expect(screen.queryByTestId("try-files-sent")).not.toBeInTheDocument();
  });

  it("explains a refusal of the files in plain words", async () => {
    serve({
      outcome: "files_refused",
      ok: false,
      result: null,
      error: "The «Files» service's tool ran, but a file it sent was not delivered.",
    });
    await runWithFile();
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "The tool ran, but a file it sent broke a limit and was not returned."
    );
  });
});
