/**
 * Sociable tests for the "Helper files" card of a workspace and of a service draft.
 *
 * Cluster: HelperFilesCard → useClient (real) → fetch (seam).
 * Behaviour verified:
 *   1. The list shows path, size and the executable flag, with the limits and the folder the
 *      files are placed in.
 *   2. Adding a file PUTs it to the kind's own route; a rename sends `rename_to`; a refused file
 *      shows the server's sentence inline and keeps the editor open.
 *   3. Delete confirms in a modal, then DELETEs; `onChanged` runs after each change.
 */
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AuthProvider } from "@/lib/auth";
import { HelperFilesCard } from "./HelperFilesCard";

const fetchStub = vi.hoisted(() => {
  const stub = vi.fn();
  vi.stubGlobal("fetch", stub);
  return stub;
});

vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: vi.fn() }),
  usePathname: () => "/admin/tools/environments/r1",
}));

process.env.NEXT_PUBLIC_API_URL = "http://localhost:8000";

function jsonResponse(data: unknown, status = 200): Response {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

const LISTING = {
  files: [{ path: "tools/convert.py", size: 1536, sha256: "a".repeat(64), executable: true }],
  total_bytes: 1536,
  max_files: 32,
  max_file_bytes: 262144,
  max_total_bytes: 1048576,
  placed_at: "/opt/collhive/definition",
};

function setup(kind: "workspace" | "service", onChanged = vi.fn()) {
  localStorage.setItem("collhive_token", "test-token");
  render(
    <AuthProvider>
      <HelperFilesCard kind={kind} id="r1" onChanged={onChanged} />
    </AuthProvider>
  );
  return onChanged;
}

function calls() {
  return fetchStub.mock.calls.map(([url, init]) => [
    (init?.method ?? "GET") as string,
    String(url),
    init?.body ? JSON.parse(init.body as string) : undefined,
  ]);
}

beforeEach(() => {
  fetchStub.mockReset();
});

describe("HelperFilesCard", () => {
  it("lists the files with their size and executable flag and the limits", async () => {
    fetchStub.mockResolvedValue(jsonResponse(LISTING));
    setup("workspace");
    expect(await screen.findByText("tools/convert.py")).toBeInTheDocument();
    expect(screen.getByText("1.5 KB")).toBeInTheDocument();
    expect(screen.getByText("yes")).toBeInTheDocument();
    expect(screen.getByText("/opt/collhive/definition")).toBeInTheDocument();
    expect(screen.getByText(/At most 32 files/)).toBeInTheDocument();
    expect(calls()[0][1]).toBe(
      "http://localhost:8000/api/admin/tools/environments/r1/helper-files"
    );
  });

  it("adds a file on a service's own route and tells the page", async () => {
    fetchStub
      .mockResolvedValueOnce(jsonResponse({ ...LISTING, files: [] }))
      .mockResolvedValueOnce(jsonResponse(LISTING));
    const onChanged = setup("service");
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "Add file" }));
    await user.type(screen.getByLabelText("Path"), "tools/convert.py");
    await user.click(screen.getByLabelText("Executable"));
    await user.type(screen.getByLabelText("Content"), "print(1)");
    await user.click(screen.getByRole("button", { name: "Save file" }));
    await waitFor(() => expect(onChanged).toHaveBeenCalled());
    // Adding is a create (POST): it never replaces a file already there.
    expect(calls()[1]).toEqual([
      "POST",
      "http://localhost:8000/api/admin/tools/services/r1/helper-files",
      { content: "print(1)", executable: true, path: "tools/convert.py" },
    ]);
    expect(await screen.findByRole("status")).toHaveTextContent("new unpublished version");
  });

  it("renames through rename_to and shows a refusal inline, keeping the editor open", async () => {
    fetchStub
      .mockResolvedValueOnce(jsonResponse(LISTING))
      .mockResolvedValueOnce(
        jsonResponse({ ...LISTING.files[0], content: "old", path: "tools/convert.py" })
      )
      .mockResolvedValueOnce(
        jsonResponse(
          {
            detail: {
              code: "helper_path_invalid",
              field: "helper_files",
              message: "Helper file '.x': no segment may start with '.'.",
            },
          },
          422
        )
      );
    const onChanged = setup("workspace");
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "Edit" }));
    const path = await screen.findByLabelText("Path");
    await user.clear(path);
    await user.type(path, ".x");
    await user.click(screen.getByRole("button", { name: "Save file" }));
    expect(await screen.findByTestId("helper-files-error")).toHaveTextContent(
      "no segment may start with '.'"
    );
    expect(calls()[2]).toEqual([
      "PUT",
      "http://localhost:8000/api/admin/tools/environments/r1/helper-files/tools/convert.py",
      { content: "old", executable: true, rename_to: ".x" },
    ]);
    expect(screen.getByTestId("helper-file-editor")).toBeInTheDocument();
    expect(onChanged).not.toHaveBeenCalled();
  });

  it("deletes after a confirmation", async () => {
    fetchStub
      .mockResolvedValueOnce(jsonResponse(LISTING))
      .mockResolvedValueOnce(jsonResponse({ ...LISTING, files: [] }));
    const onChanged = setup("workspace");
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "Delete tools/convert.py" }));
    expect(fetchStub).toHaveBeenCalledTimes(1);
    await user.click(await screen.findByRole("button", { name: "Delete" }));
    await waitFor(() => expect(onChanged).toHaveBeenCalled());
    expect(calls()[1][0]).toBe("DELETE");
    expect(await screen.findByText("No helper files.")).toBeInTheDocument();
  });

  it("shows a conflict inline when adding a file whose path is taken, and replaces nothing", async () => {
    fetchStub
      .mockResolvedValueOnce(jsonResponse(LISTING))
      .mockResolvedValueOnce(
        jsonResponse({ detail: "A helper file already exists at 'tools/convert.py'." }, 409)
      );
    const onChanged = setup("workspace");
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "Add file" }));
    await user.type(screen.getByLabelText("Path"), "Tools/Convert.py");
    await user.type(screen.getByLabelText("Content"), "x");
    await user.click(screen.getByRole("button", { name: "Save file" }));
    expect(await screen.findByTestId("helper-files-error")).toHaveTextContent("already exists");
    expect(calls()[1][0]).toBe("POST");
    expect(calls().some(([method]) => method === "PUT")).toBe(false);
    expect(screen.getByTestId("helper-file-editor")).toBeInTheDocument();
    expect(onChanged).not.toHaveBeenCalled();
  });

  it("shows a 404 inline when the file being edited was deleted meanwhile, recreating nothing", async () => {
    fetchStub
      .mockResolvedValueOnce(jsonResponse(LISTING))
      .mockResolvedValueOnce(jsonResponse({ ...LISTING.files[0], content: "old" }))
      .mockResolvedValueOnce(jsonResponse({ detail: "No helper file at that path." }, 404));
    const onChanged = setup("workspace");
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "Edit" }));
    await screen.findByLabelText("Path");
    await user.click(screen.getByRole("button", { name: "Save file" }));
    expect(await screen.findByTestId("helper-files-error")).toHaveTextContent("No helper file");
    expect(calls()[2][0]).toBe("PUT");
    expect(calls().some(([method]) => method === "POST")).toBe(false);
    expect(onChanged).not.toHaveBeenCalled();
  });
});
