/**
 * Sociable tests for `/admin/tools/services/new`.
 *
 * Cluster: ServiceNewPageInner -> ServiceCodeEditor / SegmentedControl /
 * StickySaveBar -> useClient (real) -> fetch (seam). External seams mocked:
 * fetch, next/navigation.
 *
 * Behaviour verified:
 *   1. Pre-filled with the Python starter; the language is fixed once created
 *      (said so); switching language swaps an untouched starter but never
 *      code the admin wrote.
 *   2. A blank name is refused before any request.
 *   3. Create posts name, runtime and code only, then opens the new service.
 *   4. A server refusal lands under the field it names (or the form); a
 *      list-shaped 422 gets one generic line.
 */
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AuthProvider } from "@/lib/auth";
import { STARTER_SOURCE } from "@/lib/services";
import { BASE, calls, jsonResponse, routeFetch, service } from "../testSupport";
import { ServiceNewPageInner } from "./ServiceNewPageInner";

const fetchStub = vi.hoisted(() => {
  const stub = vi.fn();
  vi.stubGlobal("fetch", stub);
  return stub;
});
const routerPush = vi.hoisted(() => vi.fn());
vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: routerPush }),
  usePathname: () => "/admin/tools/services/new",
}));

process.env.NEXT_PUBLIC_API_URL = "http://localhost:8000";

function renderPage() {
  localStorage.setItem("collhive_token", "test-token");
  return render(
    <AuthProvider>
      <ServiceNewPageInner />
    </AuthProvider>
  );
}

beforeEach(() => {
  fetchStub.mockReset();
  routerPush.mockReset();
  localStorage.clear();
});

describe("ServiceNewPageInner", () => {
  it("starts from a working Python example and says the language is fixed", () => {
    renderPage();
    expect(screen.getByLabelText("Code")).toHaveValue(STARTER_SOURCE.python);
    expect(screen.getByRole("radio", { name: "Python" })).toBeChecked();
    expect(screen.getByText("Fixed once the service is created.")).toBeInTheDocument();
    expect(screen.getByText("Nothing is created until you press Create.")).toBeInTheDocument();
  });

  it("swaps an untouched starter for the other language but keeps the admin's code", async () => {
    const user = userEvent.setup();
    renderPage();
    await user.click(screen.getByRole("radio", { name: "Node.js" }));
    expect(screen.getByLabelText("Code")).toHaveValue(STARTER_SOURCE.node);

    const code = screen.getByLabelText("Code");
    await user.clear(code);
    await user.type(code, "mine");
    await user.click(screen.getByRole("radio", { name: "Python" }));
    expect(screen.getByLabelText("Code")).toHaveValue("mine");
  });

  it("refuses a blank name without asking the server", async () => {
    const user = userEvent.setup();
    renderPage();
    await user.click(screen.getByRole("button", { name: "Create service" }));
    expect(await screen.findByText("Give the service a name.")).toBeInTheDocument();
    expect(fetchStub).not.toHaveBeenCalled();
  });

  it("creates with the name, runtime and code only, then opens the service", async () => {
    routeFetch(fetchStub, {
      [`POST ${BASE}`]: () => jsonResponse(service({ id: "new-1" }), 201),
    });
    const user = userEvent.setup();
    renderPage();
    await user.type(screen.getByLabelText("Name"), "  Ticket search ");
    await user.click(screen.getByRole("radio", { name: "Node.js" }));
    await user.click(screen.getByRole("button", { name: "Create service" }));

    await waitFor(() => expect(routerPush).toHaveBeenCalledWith("/admin/tools/services/new-1"));
    const [post] = calls(fetchStub, "POST");
    expect(post.body).toEqual({
      display_name: "Ticket search",
      runtime: "node",
      source: STARTER_SOURCE.node,
    });
  });

  it("shows a refusal under the field it names", async () => {
    routeFetch(fetchStub, {
      [`POST ${BASE}`]: () =>
        jsonResponse(
          {
            detail: {
              code: "source_too_large",
              field: "source",
              message: "The source is at most 262144 bytes.",
            },
          },
          422
        ),
    });
    const user = userEvent.setup();
    renderPage();
    await user.type(screen.getByLabelText("Name"), "A");
    await user.click(screen.getByRole("button", { name: "Create service" }));
    expect(await screen.findByText("The source is at most 262144 bytes.")).toBeInTheDocument();
    expect(screen.getByLabelText("Code")).toHaveAttribute("aria-invalid", "true");
    expect(routerPush).not.toHaveBeenCalled();
  });

  it("shows a refusal that names another field, and a generic line for an unreadable 422", async () => {
    routeFetch(fetchStub, {
      [`POST ${BASE}`]: () =>
        jsonResponse(
          { detail: { code: "display_name_invalid", field: null, message: "Bad characters." } },
          422
        ),
    });
    const user = userEvent.setup();
    renderPage();
    await user.type(screen.getByLabelText("Name"), "A");
    await user.click(screen.getByRole("button", { name: "Create service" }));
    expect(await screen.findByTestId("service-form-error")).toHaveTextContent("Bad characters.");

    routeFetch(fetchStub, {
      [`POST ${BASE}`]: () => jsonResponse({ detail: [{ msg: "nope" }] }, 422),
    });
    await user.click(screen.getByRole("button", { name: "Create service" }));
    await waitFor(() =>
      expect(screen.getByTestId("service-form-error")).toHaveTextContent(/could not accept/)
    );
  });
});
