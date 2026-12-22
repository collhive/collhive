/**
 * Enable / Disable in the Services list's row menu: the label follows the
 * state, Enable calls the Settings tab's save (PATCH {enabled}) at once, a
 * refusal shows on its row with the tab that fixes it, and Disable asks first.
 * Seams: fetch, next/navigation.
 */
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AuthProvider } from "@/lib/auth";
import { ServicesPageInner } from "./ServicesPageInner";
import { BASE, calls, jsonResponse, routeFetch, service } from "./testSupport";

const fetchStub = vi.hoisted(() => {
  const stub = vi.fn();
  vi.stubGlobal("fetch", stub);
  return stub;
});
vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: vi.fn() }),
  useSearchParams: () => new URLSearchParams(),
  usePathname: () => "/admin/tools/services",
}));
process.env.NEXT_PUBLIC_API_URL = "http://localhost:8000";

function renderPage() {
  localStorage.setItem("collhive_token", "test-token");
  return render(
    <AuthProvider>
      <ServicesPageInner />
    </AuthProvider>
  );
}

let rows: ReturnType<typeof service>[];

function route(patch?: (body: { enabled: boolean }) => Response | unknown) {
  routeFetch(fetchStub, {
    [`GET ${BASE}`]: () => rows,
    [`PATCH ${BASE}/svc-1`]: ({ body }) => {
      const out = patch ? patch(body as { enabled: boolean }) : undefined;
      if (out instanceof Response) return out;
      rows = rows.map((r) =>
        r.id === "svc-1" ? { ...r, enabled: (body as { enabled: boolean }).enabled } : r
      );
      return rows[0];
    },
  });
}

async function openMenu(name = "Customer lookup") {
  const user = userEvent.setup();
  await screen.findByRole("link", { name });
  await user.click(screen.getByRole("button", { name: `Actions for ${name}` }));
  return user;
}

beforeEach(() => {
  fetchStub.mockReset();
  localStorage.clear();
  rows = [service({ id: "svc-1", display_name: "Customer lookup", enabled: true })];
});

describe("Services row menu: Enable / Disable", () => {
  it("offers Disable on an enabled row and Enable on a disabled one, above Delete", async () => {
    route();
    renderPage();
    await openMenu();
    const items = screen.getAllByRole("menuitem").map((i) => i.textContent);
    expect(items).toEqual(["Edit", "View tools", "Disable", "Delete"]);
    expect(screen.getByRole("menuitem", { name: "Disable" })).toHaveAttribute(
      "data-agent-id",
      "btn-disable-service-svc-1"
    );
  });

  it("Enable saves {enabled: true} at once and the status pill updates in place", async () => {
    rows = [service({ id: "svc-1", display_name: "Customer lookup", enabled: false })];
    route();
    renderPage();
    const user = await openMenu();
    const item = screen.getByRole("menuitem", { name: "Enable" });
    expect(item).toHaveAttribute("data-agent-id", "btn-enable-service-svc-1");
    await user.click(item);
    expect(await screen.findByText("Enabled")).toBeInTheDocument();
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(calls(fetchStub, "PATCH", `${BASE}/svc-1`)[0].body).toEqual({ enabled: true });
  });

  it("a refused Enable shows on the row with a link to the Auth tab", async () => {
    rows = [service({ id: "svc-1", display_name: "Customer lookup", enabled: false })];
    const message =
      "This service has no OAuth client yet: enter the client id and secret on the Auth tab first.";
    route(() =>
      jsonResponse({ detail: { code: "oauth_client_id_required", field: "enabled", message } }, 422)
    );
    renderPage();
    const user = await openMenu();
    await user.click(screen.getByRole("menuitem", { name: "Enable" }));
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent(message);
    expect(within(alert).getByRole("link", { name: "Open the Auth tab" })).toHaveAttribute(
      "href",
      "/admin/tools/services/svc-1?tab=auth"
    );
    expect(screen.getByText("Disabled")).toBeInTheDocument();
  });

  it("an unknown refusal shows its message without a link", async () => {
    rows = [service({ id: "svc-1", display_name: "Customer lookup", enabled: false })];
    route(() => jsonResponse({ detail: "The runner is gone" }, 409));
    renderPage();
    const user = await openMenu();
    await user.click(screen.getByRole("menuitem", { name: "Enable" }));
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("The runner is gone");
    expect(within(alert).queryByRole("link")).not.toBeInTheDocument();
  });

  it("Disable asks first; Cancel does nothing", async () => {
    route();
    renderPage();
    const user = await openMenu();
    await user.click(screen.getByRole("menuitem", { name: "Disable" }));
    const dialog = await screen.findByRole("dialog");
    expect(dialog).toHaveTextContent(
      "Disable «Customer lookup»? Employees lose its tools right away."
    );
    await user.click(within(dialog).getByRole("button", { name: "Cancel" }));
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(calls(fetchStub, "PATCH")).toHaveLength(0);
    expect(screen.getByText("Enabled")).toBeInTheDocument();
  });

  it("confirming Disable saves {enabled: false} and the pill updates", async () => {
    route();
    renderPage();
    const user = await openMenu();
    await user.click(screen.getByRole("menuitem", { name: "Disable" }));
    const dialog = await screen.findByRole("dialog");
    await user.click(within(dialog).getByRole("button", { name: "Disable" }));
    expect(await screen.findByText("Disabled")).toBeInTheDocument();
    expect(calls(fetchStub, "PATCH", `${BASE}/svc-1`)[0].body).toEqual({ enabled: false });
  });
});
