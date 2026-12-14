/**
 * Sociable tests for the Versions tab of `/admin/tools/services/[id]`.
 *
 * Cluster: ServiceEditPageInner -> ServiceVersionsTab / ServiceVersionDetails
 * / ServiceVersionDiff / PublishRevisionModal (ConfirmModal) / ServiceCodeTab
 * / ServiceTryTab -> DataTable -> useClient (real) -> fetch (seam). External
 * seams mocked: fetch, next/navigation.
 *
 * Behaviour verified:
 *   1. Newest first, with status, a "Published" pill on the published one,
 *      the created time and the first 12 characters of the code hash; a failed
 *      version shows its error under its row.
 *   2. Publish only on a succeeded version newer than the published one,
 *      Roll back only on an older one, nothing on the published one; both open
 *      the same plain confirm with its own wording and POST the publish.
 *   3. View changes renders the unified diff with added / removed lines
 *      marked, the empty case and a truncation note.
 *   4. Load into editor puts that version's code, unsaved, on the Code tab;
 *      Try opens Try it with that version selected.
 */
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeAll, beforeEach, describe, expect, it, vi } from "vitest";
import { AuthProvider } from "@/lib/auth";
import {
  BASE,
  calls,
  installReplaceState,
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

const V1 = revision({ id: "rev-1", number: 1, source_hash: "1111111111112222222222" });
const V2 = revision({ id: "rev-2", number: 2, source_hash: "2222222222223333333333" });
const V3 = revision({ id: "rev-3", number: 3, source_hash: "3333333333334444444444" });
const V4 = revision({
  id: "rev-4",
  number: 4,
  status: "failed",
  error: "SyntaxError (line 3): invalid syntax",
  source_hash: "4444444444445555555555",
});

function full(rev: ReturnType<typeof revision>, over: Record<string, unknown> = {}) {
  return {
    ...rev,
    source: `source of v${rev.number}`,
    tools: [tool()],
    previous_number: null,
    diff_from_previous: null,
    diff_truncated: false,
    published: false,
    ...over,
  };
}

function serve(extra: Record<string, () => unknown> = {}) {
  routeFetch(fetchStub, {
    [`GET ${SVC}`]: () =>
      service({ published_revision: V2, draft_revision: V3, latest_revision: V4 }),
    [`GET ${SVC}/revisions`]: () => [V1, V3, V2, V4],
    [`GET ${SVC}/revisions/rev-1`]: () => full(V1),
    [`GET ${SVC}/revisions/rev-2`]: () => full(V2, { published: true }),
    [`GET ${SVC}/revisions/rev-3`]: () => full(V3),
    ...extra,
  });
}

function renderPage(tab = "versions") {
  localStorage.setItem("collhive_token", "test-token");
  nav.set(`tab=${tab}`);
  return render(
    <AuthProvider>
      <ServiceEditPageInner serviceId="svc-1" />
    </AuthProvider>
  );
}

/** The version rows (not the header, not the extra rows under a failed or expanded one). */
function versionRows(table: HTMLElement) {
  return within(table)
    .queryAllByRole("row")
    .filter((r) => /^v\d+$/.test(within(r).queryAllByRole("cell")[0]?.textContent ?? ""));
}

async function rows() {
  const table = await screen.findByRole("table", { name: "Versions" });
  await waitFor(() => expect(versionRows(table)).toHaveLength(4));
  return versionRows(table);
}

beforeAll(() => installReplaceState());
beforeEach(() => {
  fetchStub.mockReset();
  localStorage.clear();
});

describe("Versions tab - who published", () => {
  it("says who published each version and that CollHive did it by itself", async () => {
    const byAdmin = {
      ...V2,
      published_at: "2026-10-30T11:00:00Z",
      published_by: "u-1",
      published_by_name: "Ada Admin",
      published_automatically: false,
    };
    const byCollHive = {
      ...V3,
      published_at: "2026-10-31T09:00:00Z",
      published_by: null,
      published_by_name: null,
      published_automatically: true,
    };
    serve({ [`GET ${SVC}/revisions`]: () => [V1, byCollHive, byAdmin, V4] });
    renderPage();
    const list = await rows();
    expect(list[2]).toHaveTextContent("Published by Ada Admin");
    expect(list[1]).toHaveTextContent("Published by CollHive (automatic image update)");
    expect(list[3]).not.toHaveTextContent("Published by");
  });

  it("does not mark a failed version's error as an alert (it is static text)", async () => {
    serve();
    renderPage();
    await rows();
    const error = await screen.findByTestId("version-error-4");
    expect(error).not.toHaveAttribute("role", "alert");
    expect(error).toHaveTextContent("SyntaxError (line 3)");
  });
});

describe("Versions tab", () => {
  it("lists the versions newest first with status, published pill, time and code hash", async () => {
    serve();
    renderPage();
    const list = await rows();
    expect(list.map((r) => within(r).getAllByRole("cell")[0].textContent)).toEqual([
      "v4",
      "v3",
      "v2",
      "v1",
    ]);
    expect(list[0]).toHaveTextContent("Failed");
    expect(list[1]).toHaveTextContent("Succeeded");
    expect(list[1]).not.toHaveTextContent("Published");
    expect(list[2]).toHaveTextContent("Published");
    expect(list[3]).toHaveTextContent("111111111111");
    expect(list[2]).toHaveTextContent("222222222222");
    expect(list[2]).not.toHaveTextContent("2222222222223");
    expect(within(list[1]).getByText(/ago|just now/)).toHaveAttribute("title");
  });

  it("shows a failed version's error under its row", async () => {
    serve();
    renderPage();
    await rows();
    expect(screen.getByTestId("version-error-4")).toHaveTextContent(
      "SyntaxError (line 3): invalid syntax"
    );
  });

  it("offers Publish on a newer version, Roll back on an older one, nothing on the published one", async () => {
    serve();
    renderPage();
    const [v4, v3, v2, v1] = await rows();
    expect(within(v3).getByRole("button", { name: "Publish version 3" })).toHaveTextContent(
      "Publish"
    );
    expect(within(v1).getByRole("button", { name: "Roll back to version 1" })).toHaveTextContent(
      "Roll back to this version"
    );
    expect(within(v2).queryByRole("button", { name: /Publish|Roll back/ })).not.toBeInTheDocument();
    // A failed version cannot be published or tried, but can be loaded.
    expect(
      within(v4).queryByRole("button", { name: /Publish|Roll back|Try/ })
    ).not.toBeInTheDocument();
    expect(
      within(v4).getByRole("button", { name: "Load version 4 into the editor" })
    ).toBeInTheDocument();
  });

  it("offers Publish on every succeeded version when nothing is published", async () => {
    serve({
      [`GET ${SVC}`]: () =>
        service({
          published_revision: null,
          published_at: null,
          draft_revision: V3,
          latest_revision: V4,
        }),
    });
    renderPage();
    const [, v3, v2, v1] = await rows();
    for (const r of [v3, v2, v1]) {
      expect(within(r).getByRole("button", { name: /^Publish version \d$/ })).toBeInTheDocument();
    }
    expect(screen.queryByRole("button", { name: /Roll back/ })).not.toBeInTheDocument();
  });

  it("publishes a newer version through the same plain confirm", async () => {
    serve({
      [`POST ${SVC}/revisions/rev-3/publish`]: () =>
        service({
          published_revision: V3,
          draft_revision: V3,
          latest_revision: V4,
          has_unpublished_changes: false,
        }),
    });
    const user = userEvent.setup();
    renderPage();
    const [, v3] = await rows();
    await user.click(within(v3).getByRole("button", { name: "Publish version 3" }));
    const dialog = await screen.findByRole("dialog");
    expect(dialog).toHaveTextContent(
      "Publish version 3? Every new call from employees moves to it. A call already running finishes on the version it started with. You can roll back by publishing an older version."
    );
    expect(within(dialog).queryByRole("textbox")).not.toBeInTheDocument();
    await user.click(within(dialog).getByRole("button", { name: "Publish" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    expect(calls(fetchStub, "POST").map((c) => c.path)).toEqual([`${SVC}/revisions/rev-3/publish`]);
    expect(screen.getByTestId("service-publish-state")).toHaveTextContent("Published: v3");
    const [, nowV3, nowV2] = await rows();
    expect(within(nowV3).getByText("Published")).toBeInTheDocument();
    // v2 is now older than the published version: a rollback target.
    expect(
      within(nowV2).getByRole("button", { name: "Roll back to version 2" })
    ).toBeInTheDocument();
  });

  it("rolls back with its own wording", async () => {
    serve({
      [`POST ${SVC}/revisions/rev-1/publish`]: () =>
        service({ published_revision: V1, draft_revision: V3, latest_revision: V4 }),
    });
    const user = userEvent.setup();
    renderPage();
    const [, , , v1] = await rows();
    await user.click(within(v1).getByRole("button", { name: "Roll back to version 1" }));
    const dialog = await screen.findByRole("dialog");
    expect(dialog).toHaveTextContent(
      "Roll back to version 1? Every new call from employees moves back to it. A call already running finishes on the version it started with. You can publish a newer version again at any time."
    );
    await user.click(within(dialog).getByRole("button", { name: "Roll back" }));
    await waitFor(() => expect(calls(fetchStub, "POST")).toHaveLength(1));
    expect(calls(fetchStub, "POST")[0].path).toBe(`${SVC}/revisions/rev-1/publish`);
    await waitFor(() =>
      expect(screen.getByTestId("service-publish-state")).toHaveTextContent("Published: v1")
    );
  });

  describe("View changes", () => {
    it("draws the unified diff with added and removed lines marked", async () => {
      serve({
        [`GET ${SVC}/revisions/rev-3`]: () =>
          full(V3, {
            previous_number: 2,
            diff_from_previous: "--- v2\n+++ v3\n@@ -1,2 +1,2 @@\n keep\n-old line\n+new line\n",
          }),
      });
      const user = userEvent.setup();
      renderPage();
      const [, v3] = await rows();
      await user.click(within(v3).getByRole("button", { name: "View changes in version 3" }));
      const diff = await screen.findByTestId("service-diff");
      const kinds = Array.from(diff.children).map((l) => [
        l.getAttribute("data-kind"),
        l.textContent,
      ]);
      expect(kinds).toEqual([
        ["meta", "--- v2"],
        ["meta", "+++ v3"],
        ["hunk", "@@ -1,2 +1,2 @@"],
        ["context", " keep"],
        ["del", "-old line"],
        ["add", "+new line"],
      ]);
      expect(screen.getByText("Changes in version 3 since version 2.")).toBeInTheDocument();
      // Again closes it.
      await user.click(
        within((await rows())[1]).getByRole("button", { name: "View changes in version 3" })
      );
      expect(screen.queryByTestId("service-diff")).not.toBeInTheDocument();
    });

    it("says when there is no earlier version with different code, and when a diff was cut", async () => {
      serve({
        [`GET ${SVC}/revisions/rev-1`]: () => full(V1),
        [`GET ${SVC}/revisions/rev-3`]: () =>
          full(V3, { previous_number: 2, diff_from_previous: "+x\n", diff_truncated: true }),
      });
      const user = userEvent.setup();
      renderPage();
      const [, v3, , v1] = await rows();
      await user.click(within(v1).getByRole("button", { name: "View changes in version 1" }));
      expect(
        await screen.findByText("No earlier version with different code.")
      ).toBeInTheDocument();
      await user.click(within(v3).getByRole("button", { name: "View changes in version 3" }));
      expect(await screen.findByText(/The diff is cut short/)).toBeInTheDocument();
    });
  });

  it("loads a version's code into the editor, unsaved, on the Code tab", async () => {
    serve();
    const user = userEvent.setup();
    renderPage();
    const [, , , v1] = await rows();
    await user.click(within(v1).getByRole("button", { name: "Load version 1 into the editor" }));
    await waitFor(() => expect(nav.get().get("tab")).toBe("code"));
    expect(screen.getByRole("textbox", { name: /^Code/ })).toHaveValue("source of v1");
    expect(screen.getByTestId("service-loaded-note")).toHaveTextContent(
      "Loaded the code of version 1 into the editor. It is not saved"
    );
    expect(screen.getByRole("tab", { name: /Code/ })).toHaveTextContent("unsaved changes");
    expect(calls(fetchStub, "PATCH")).toEqual([]);
  });

  it("opens Try it with that version selected", async () => {
    serve();
    const user = userEvent.setup();
    renderPage();
    const [, , v2] = await rows();
    await user.click(within(v2).getByRole("button", { name: "Try version 2" }));
    await waitFor(() => expect(nav.get().get("tab")).toBe("try"));
    const select = await screen.findByLabelText("Version");
    expect(select).toHaveValue("rev-2");
    expect(
      within(select).getByRole("option", { name: "Version 2 (published)" })
    ).toBeInTheDocument();
  });
});

describe("Versions tab - where the service came from", () => {
  const ORIGIN = {
    id: "imp-1",
    kind: "service",
    definition_id: "smb-share",
    definition_version: "1.2.0",
    source: null,
    files: [
      { path: "definition.yaml", sha256: "a".repeat(64), size: 600 },
      { path: "service.py", sha256: "b".repeat(64), size: 2048 },
    ],
    service_revision_id: "rev-1",
    imported_by: "u-1",
    imported_by_name: "Ada Admin",
    imported_at: "2026-10-30T09:00:00Z",
  };

  it("notes the import on the version it created and on no other", async () => {
    serve({
      [`GET ${SVC}`]: () =>
        service({
          published_revision: V2,
          draft_revision: V3,
          latest_revision: V4,
          imported_from: ORIGIN,
        }),
    });
    renderPage();
    const list = await rows();
    // Newest first: v4, v3, v2, v1.
    expect(list[3]).toHaveTextContent("Imported from a file: smb-share 1.2.0 by Ada Admin");
    expect(list[3].querySelector("[data-testid=definition-origin]")).toHaveAttribute(
      "title",
      expect.stringContaining(`service.py sha256 ${"b".repeat(64)}`)
    );
    for (const row of [list[0], list[1], list[2]]) {
      expect(row).not.toHaveTextContent("Imported from");
    }
  });

  it("shows nothing for a service made by hand", async () => {
    serve();
    renderPage();
    const list = await rows();
    for (const row of list) expect(row).not.toHaveTextContent("Imported from");
  });
});
