/**
 * Sociable tests for Export definition.
 *
 * Cluster: ExportDefinitionPanel -> InlinePanel / Input / Select / Btn -> lib/definitions
 * -> useClient (real) -> the api-client's export calls -> fetch (seam). External seams
 * mocked: fetch, and the browser's blob download (`URL.createObjectURL`, the anchor click).
 *
 * Behaviour verified:
 *   1. The id is suggested from the display name and the version from the import (else
 *      1.0.0); a download sends both and saves the zip under the server's file name.
 *   2. A service also offers the code to export (published by default, or any version).
 *   3. The server's refusal of the id or the version shows under that field.
 */
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AuthProvider } from "@/lib/auth";
import { ExportDefinitionPanel } from "./ExportDefinitionPanel";

const fetchStub = vi.hoisted(() => {
  const stub = vi.fn();
  vi.stubGlobal("fetch", stub);
  return stub;
});
vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: vi.fn() }),
  usePathname: () => "/admin/tools/services/svc-1",
}));

process.env.NEXT_PUBLIC_API_URL = "http://localhost:8000";

const API = "http://localhost:8000";

function revision(number: number, status = "succeeded") {
  return {
    id: `rev-${number}`,
    service_id: "svc-1",
    number,
    source_hash: "a".repeat(64),
    image_hash: "b".repeat(64),
    runtime: "python",
    status,
    created_at: "2026-10-30T10:00:00Z",
  };
}

function zip(name: string): Response {
  return new Response("PK", {
    status: 200,
    headers: {
      "Content-Type": "application/zip",
      "Content-Disposition": `attachment; filename="${name}"`,
    },
  });
}

function refusal(field: string, message: string): Response {
  return new Response(JSON.stringify({ detail: { code: "x", field, message } }), {
    status: 422,
    headers: { "Content-Type": "application/json" },
  });
}

let saved: { name: string; blob: Blob }[] = [];

function serve(exportResponse: () => Response) {
  fetchStub.mockImplementation((url: string) => {
    const path = url.replace(API, "");
    if (path.includes("/revisions")) {
      return Promise.resolve(
        new Response(JSON.stringify([revision(1), revision(3, "failed"), revision(2)]), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        })
      );
    }
    return Promise.resolve(exportResponse());
  });
}

function exportUrls(): string[] {
  return fetchStub.mock.calls.map(([url]) => String(url)).filter((u) => u.includes("/export"));
}

beforeEach(() => {
  fetchStub.mockReset();
  saved = [];
  let current: Blob | null = null;
  URL.createObjectURL = vi.fn((blob: Blob) => {
    current = blob;
    return "blob:test";
  });
  URL.revokeObjectURL = vi.fn();
  vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(function (
    this: HTMLAnchorElement
  ) {
    saved.push({ name: this.download, blob: current as unknown as Blob });
  });
});

function renderPanel(props: Partial<React.ComponentProps<typeof ExportDefinitionPanel>> = {}) {
  localStorage.setItem("collhive_token", "test-token");
  return render(
    <AuthProvider>
      <ExportDefinitionPanel
        kind="workspace"
        recordId="env-1"
        displayName="Text Tools (EU)"
        onClose={() => {}}
        {...props}
      />
    </AuthProvider>
  );
}

describe("Export definition", () => {
  it("suggests the id and version and downloads the zip under the server's name", async () => {
    serve(() => zip("text-tools-eu-1.0.0.zip"));
    renderPanel();
    expect((screen.getByLabelText("Definition id") as HTMLInputElement).value).toBe(
      "text-tools-eu"
    );
    expect((screen.getByLabelText("Version") as HTMLInputElement).value).toBe("1.0.0");
    expect(screen.queryByLabelText("Code to export")).toBeNull();

    await userEvent.click(screen.getByRole("button", { name: "Download" }));
    await waitFor(() => expect(saved).toHaveLength(1));
    expect(saved[0].name).toBe("text-tools-eu-1.0.0.zip");
    expect(exportUrls()).toEqual([
      `${API}/api/admin/tools/environments/env-1/export?definition_id=text-tools-eu&version=1.0.0`,
    ]);
  });

  it("starts from the imported version, and sends an edited id and version", async () => {
    serve(() => zip("mine-2.0.0.zip"));
    renderPanel({ importedVersion: "1.4.2" });
    const user = userEvent.setup();
    const version = screen.getByLabelText("Version") as HTMLInputElement;
    expect(version.value).toBe("1.4.2");
    await user.clear(version);
    await user.type(version, "2.0.0");
    const id = screen.getByLabelText("Definition id");
    await user.clear(id);
    await user.type(id, "mine");
    await user.click(screen.getByRole("button", { name: "Download" }));
    await waitFor(() => expect(saved).toHaveLength(1));
    expect(exportUrls()[0]).toContain("definition_id=mine&version=2.0.0");
  });

  it("lets a service pick the code: the published version by default, or another", async () => {
    serve(() => zip("smb-1.0.0.zip"));
    renderPanel({
      kind: "service",
      recordId: "svc-1",
      displayName: "SMB",
      publishedRevisionId: "rev-2",
    });
    const picker = (await screen.findByLabelText("Code to export")) as HTMLSelectElement;
    await waitFor(() => expect(picker.options.length).toBe(4));
    expect(Array.from(picker.options).map((o) => o.text)).toEqual([
      "Published version",
      "v3 (failed)",
      "v2 (published)",
      "v1",
    ]);
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: "Download" }));
    await waitFor(() => expect(saved).toHaveLength(1));
    expect(exportUrls()[0]).toBe(
      `${API}/api/admin/tools/services/svc-1/export?definition_id=smb&version=1.0.0`
    );

    await user.selectOptions(picker, "rev-1");
    await user.click(screen.getByRole("button", { name: "Download" }));
    await waitFor(() => expect(saved).toHaveLength(2));
    expect(exportUrls()[1]).toContain("revision_id=rev-1");
  });

  it("says the draft is exported when nothing is published", async () => {
    serve(() => zip("x.zip"));
    renderPanel({ kind: "service", recordId: "svc-1", displayName: "SMB" });
    const picker = (await screen.findByLabelText("Code to export")) as HTMLSelectElement;
    expect(picker.options[0].text).toBe("Current draft (nothing is published)");
  });

  it("shows the server's refusal under the field it names", async () => {
    let field = "definition_id";
    serve(() => refusal(field, `Bad ${field}.`));
    renderPanel();
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: "Download" }));
    expect(await screen.findByText("Bad definition_id.")).toBeTruthy();
    expect(screen.getByLabelText("Definition id").getAttribute("aria-invalid")).toBe("true");

    field = "version";
    await user.click(screen.getByRole("button", { name: "Download" }));
    expect(await screen.findByText("Bad version.")).toBeTruthy();
    expect(screen.queryByText("Bad definition_id.")).toBeNull();
    expect(saved).toHaveLength(0);
  });
});
