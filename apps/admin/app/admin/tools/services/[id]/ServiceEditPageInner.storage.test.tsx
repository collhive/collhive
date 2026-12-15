/**
 * Sociable tests for the Storage card of the Settings tab of `/admin/tools/services/[id]`.
 *
 * Cluster: ServiceEditPageInner -> ServiceSettingsTab -> ServiceStorageCard /
 * DeleteServiceStorageModal -> useClient (real) -> fetch (seam).
 * External seams mocked: fetch, next/navigation.
 *
 * Behaviour verified:
 *   1. The switch and the size are saved with the settings, and only what changed is sent; the
 *      size is range-checked before a request.
 *   2. The usage bar reads "X of Y MB used · measured N min ago"; an unmeasured folder says so.
 *   3. A full folder shows the warning (read data, not write).
 *   4. A service with storage on whose published version has no `forget_user` hook warns that a
 *      deleted employee's data stays; with the hook it does not; failing removals show their
 *      count and the last error.
 *   5. "Delete stored data" names the stored size, deletes on its own route, and shows the
 *      refreshed usage; a refusal of the runner stays inline in the open modal.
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
  routeFetch,
  service,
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
const MB = 1024 * 1024;

function renderPage() {
  localStorage.setItem("collhive_token", "test-token");
  nav.set("tab=settings");
  return render(
    <AuthProvider>
      <ServiceEditPageInner serviceId="svc-1" />
    </AuthProvider>
  );
}

function minutesAgo(n: number): string {
  return new Date(Date.now() - n * 60_000).toISOString();
}

beforeAll(() => installReplaceState());
beforeEach(() => {
  fetchStub.mockReset();
  routerPush.mockReset();
  localStorage.clear();
});

describe("Storage card", () => {
  it("saves the switch and the size with the settings, sending only what changed", async () => {
    routeFetch(fetchStub, {
      [`GET ${SVC}`]: () => service(),
      [`PATCH ${SVC}`]: ({ body }) =>
        service({ storage_enabled: body.storage_enabled, storage_size_mb: body.storage_size_mb }),
    });
    const user = userEvent.setup();
    renderPage();
    await user.click(await screen.findByRole("switch", { name: "Persistent data folder" }));
    const size = screen.getByLabelText("Size (MB)");
    await user.clear(size);
    await user.type(size, "1024");
    await user.click(screen.getByRole("button", { name: "Save settings" }));
    expect(await screen.findByTestId("service-tab-note")).toHaveTextContent("Saved.");
    expect(calls(fetchStub, "PATCH")[0].body).toEqual({
      storage_enabled: true,
      storage_size_mb: 1024,
    });
  });

  it("checks the size's range before asking the server", async () => {
    routeFetch(fetchStub, { [`GET ${SVC}`]: () => service() });
    const user = userEvent.setup();
    renderPage();
    const size = await screen.findByLabelText("Size (MB)");
    await user.clear(size);
    await user.type(size, "5");
    await user.click(screen.getByRole("button", { name: "Save settings" }));
    expect(
      await screen.findByText("The size (MB) must be a whole number from 16 to 10240.")
    ).toBeInTheDocument();
    expect(calls(fetchStub, "PATCH")).toEqual([]);
  });

  it("shows the usage with its age", async () => {
    routeFetch(fetchStub, {
      [`GET ${SVC}`]: () =>
        service({
          storage_enabled: true,
          storage_used_bytes: 12 * MB,
          storage_measured_at: minutesAgo(3),
        }),
    });
    renderPage();
    expect(await screen.findByTestId("service-storage-usage-text")).toHaveTextContent(
      "12.0 MB of 512 MB used · measured 3 min ago"
    );
    expect(screen.getByRole("meter", { name: "Storage used" })).toHaveAttribute("value", "2");
    expect(screen.queryByTestId("service-storage-full")).not.toBeInTheDocument();
  });

  it("says so when nothing has been measured yet", async () => {
    routeFetch(fetchStub, { [`GET ${SVC}`]: () => service({ storage_enabled: true }) });
    renderPage();
    expect(await screen.findByTestId("service-storage-usage-text")).toHaveTextContent(
      "Not measured yet. Limit 512 MB."
    );
  });

  it("says parked deletions cannot run when the published version lost the hook", async () => {
    routeFetch(fetchStub, {
      [`GET ${SVC}`]: () =>
        service({
          storage_enabled: true,
          forget_user_hook: false,
          forget_jobs_without_hook: 2,
        }),
    });
    renderPage();
    expect(await screen.findByTestId("service-storage-forget-parked")).toHaveTextContent(
      "The published version has no forget_user hook: 2 deletions of removed employees' data cannot run. Publish a version with the hook, or delete the stored data."
    );
    expect(screen.queryByTestId("service-storage-no-forget-hook")).not.toBeInTheDocument();
  });

  it("warns that a deleted employee's data stays when the service has no forget_user hook", async () => {
    routeFetch(fetchStub, {
      [`GET ${SVC}`]: () => service({ storage_enabled: true, forget_user_hook: false }),
    });
    renderPage();
    expect(await screen.findByTestId("service-storage-no-forget-hook")).toHaveTextContent(
      "This service does not delete a removed employee's data. Data of deleted employees stays in its storage until you delete it."
    );
  });

  it("does not warn when the service has the hook, or when storage is off", async () => {
    routeFetch(fetchStub, {
      [`GET ${SVC}`]: () => service({ storage_enabled: true, forget_user_hook: true }),
    });
    const { unmount } = renderPage();
    await screen.findByTestId("service-storage");
    expect(screen.queryByTestId("service-storage-no-forget-hook")).not.toBeInTheDocument();
    expect(screen.queryByTestId("service-storage-forget-pending")).not.toBeInTheDocument();
    unmount();
    fetchStub.mockReset();
    routeFetch(fetchStub, {
      [`GET ${SVC}`]: () => service({ storage_enabled: false, forget_user_hook: false }),
    });
    renderPage();
    await screen.findByTestId("service-storage");
    expect(screen.queryByTestId("service-storage-no-forget-hook")).not.toBeInTheDocument();
  });

  it("shows how many deletions of removed employees' data are failing, and why", async () => {
    routeFetch(fetchStub, {
      [`GET ${SVC}`]: () =>
        service({
          storage_enabled: true,
          forget_user_hook: true,
          pending_forget_jobs: 3,
          forget_user_last_error: "The service's tool reported an error: disk not ready",
        }),
    });
    renderPage();
    expect(await screen.findByTestId("service-storage-forget-pending")).toHaveTextContent(
      "3 deletions of removed employees' data are pending (last error: The service's tool reported an error: disk not ready)."
    );
  });

  it("warns that a full folder can be read but not written", async () => {
    routeFetch(fetchStub, {
      [`GET ${SVC}`]: () =>
        service({
          storage_enabled: true,
          storage_used_bytes: 600 * MB,
          storage_locked: true,
          storage_measured_at: minutesAgo(1),
        }),
    });
    renderPage();
    expect(await screen.findByTestId("service-storage-full")).toHaveTextContent(
      "Storage is full: the service can read its data but not write. Raise the size or delete stored data."
    );
    expect(screen.getByRole("meter", { name: "Storage used" })).toHaveAttribute("value", "100");
  });

  it("deletes the stored data after a confirm that names the size, then shows the new usage", async () => {
    let deleted = false;
    routeFetch(fetchStub, {
      [`GET ${SVC}`]: () =>
        deleted
          ? service({
              storage_enabled: true,
              storage_used_bytes: null,
              storage_measured_at: minutesAgo(0),
            })
          : service({
              storage_enabled: true,
              storage_used_bytes: 12 * MB,
              storage_measured_at: minutesAgo(2),
            }),
      [`POST ${SVC}/storage/delete`]: () => {
        deleted = true;
        return { service_id: "svc-1", deleted: true, deleted_bytes: 12 * MB };
      },
    });
    const user = userEvent.setup();
    renderPage();
    await user.click(await screen.findByRole("button", { name: "Delete stored data" }));
    const dialog = await screen.findByRole("dialog");
    expect(dialog).toHaveTextContent("12.0 MB of 512 MB");
    await user.click(within(dialog).getByRole("button", { name: "Delete stored data" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    expect(calls(fetchStub, "POST", `${SVC}/storage/delete`)).toHaveLength(1);
    expect(await screen.findByTestId("service-storage-usage-text")).toHaveTextContent(
      "Not measured yet."
    );
  });

  it("keeps the modal open and shows the runner's refusal", async () => {
    routeFetch(fetchStub, {
      [`GET ${SVC}`]: () =>
        service({
          storage_enabled: true,
          storage_used_bytes: 12 * MB,
          storage_measured_at: minutesAgo(2),
        }),
      [`POST ${SVC}/storage/delete`]: () =>
        jsonResponse(
          {
            detail: "The data folder is still in use by a running sandbox; try again in a moment.",
          },
          409
        ),
    });
    const user = userEvent.setup();
    renderPage();
    await user.click(await screen.findByRole("button", { name: "Delete stored data" }));
    const dialog = await screen.findByRole("dialog");
    await user.click(within(dialog).getByRole("button", { name: "Delete stored data" }));
    expect(await screen.findByTestId("delete-service-storage-error")).toHaveTextContent(
      "still in use by a running sandbox"
    );
    expect(screen.getByRole("dialog")).toBeInTheDocument();
  });
});
