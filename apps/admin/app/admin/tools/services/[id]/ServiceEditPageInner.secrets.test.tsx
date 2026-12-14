/**
 * Sociable tests for the Secrets tab of `/admin/tools/services/[id]`.
 *
 * Cluster: ServiceEditPageInner -> ServiceSecretsTab / ServiceSecretValueForm
 * / AddServiceSecret / ClearServiceSecretModal (ConfirmModal) -> DataTable ->
 * useClient (real) -> fetch (seam). External seams mocked: fetch,
 * next/navigation.
 *
 * Behaviour verified:
 *   1. Rows for every name that is set or that the code reads: "Set" with
 *      when, or a "Missing" pill; the explanation says values are write-only.
 *   2. Set / Replace value is an inline password field (no dialog); the value
 *      goes to the server once and is in no text, attribute or field after
 *      saving - a failed save empties it too.
 *   3. Clear is a plain yes/no confirm.
 *   4. Add a secret validates the name and sends name and value.
 *   5. A change re-reads the service (its missing-secrets list).
 */
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterAll, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";
import { AuthProvider } from "@/lib/auth";
import {
  BASE,
  calls,
  installReplaceState,
  jsonResponse,
  loadedPageBudget,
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
vi.mock("next/navigation", async () => {
  const support = await import("../testSupport");
  return support.navigationMock("/admin/tools/services/svc-1");
});

process.env.NEXT_PUBLIC_API_URL = "http://localhost:8000";

const SVC = `${BASE}/svc-1`;
const NOW = new Date().toISOString();

interface World {
  set: Record<string, string>;
  referenced: string[];
}

/** A tiny stateful server: names that are set, names the code reads. Values are never returned. */
function serve(world: World, extra: Record<string, () => unknown> = {}) {
  routeFetch(fetchStub, {
    [`GET ${SVC}`]: () =>
      service({ missing_secrets: world.referenced.filter((n) => !(n in world.set)) }),
    [`GET ${SVC}/secrets`]: () => ({
      secrets: Object.keys(world.set).map((name) => ({ name, is_set: true, updated_at: NOW })),
      referenced: world.referenced,
      missing: world.referenced.filter((n) => !(n in world.set)),
    }),
    ...Object.fromEntries(
      ["REGION", "API_KEY", "MY_KEY"].flatMap((name) => [
        [
          `PUT ${SVC}/secrets/${name}`,
          ({ body }: { body: { value: string } }) => {
            world.set[name] = body.value;
            return { name, is_set: true, updated_at: NOW };
          },
        ],
        [
          `DELETE ${SVC}/secrets/${name}`,
          () => {
            delete world.set[name];
            return jsonResponse(null, 204);
          },
        ],
      ])
    ),
    ...extra,
  });
}

function renderPage() {
  localStorage.setItem("collhive_token", "test-token");
  nav.set("tab=secrets");
  return render(
    <AuthProvider>
      <ServiceEditPageInner serviceId="svc-1" />
    </AuthProvider>
  );
}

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

describe("Secrets tab", () => {
  it("lists set and missing secrets and explains that values are write-only", async () => {
    serve({ set: { API_KEY: "old-value" }, referenced: ["API_KEY", "REGION"] });
    renderPage();
    const table = await screen.findByRole("table", { name: "Secrets" });
    await waitFor(() => expect(within(table).getAllByRole("row")).toHaveLength(3));
    const rows = within(table).getAllByRole("row").slice(1);
    expect(rows[0]).toHaveTextContent("API_KEY");
    expect(rows[0]).toHaveTextContent("Set");
    expect(rows[0]).toHaveTextContent("just now");
    expect(rows[1]).toHaveTextContent("REGION");
    expect(rows[1]).toHaveTextContent("Missing");
    expect(
      screen.getByText(/Values are encrypted and shown only as "Set" - nobody can read them back/)
    ).toHaveTextContent(
      'Your code reads them as context.secrets["NAME"]. A change applies from the next call and creates no new version.'
    );
    expect(screen.getByTestId("service-secrets-missing")).toHaveTextContent("REGION");
    // Honest about the scrub's floor: a short value is not hidden from an output.
    expect(screen.getByTestId("service-secrets-short-note")).toHaveTextContent(
      "Values shorter than 4 characters are not scrubbed from a service's output or logs"
    );
    // No value anywhere.
    expect(document.body.innerHTML).not.toContain("old-value");
  });

  it("sets a missing value inline; the value is in nothing on the page afterwards", async () => {
    const world: World = { set: {}, referenced: ["REGION"] };
    serve(world);
    const user = userEvent.setup();
    renderPage();
    await user.click(await screen.findByRole("button", { name: "Set value for REGION" }));
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    const field = screen.getByLabelText("New value for REGION");
    expect(field).toHaveAttribute("type", "password");
    expect(field).toHaveAttribute("autocomplete", "new-password");
    await user.type(field, "eu-west-secret");
    await user.click(screen.getByRole("button", { name: "Save value" }));

    await waitFor(() => expect(world.set.REGION).toBe("eu-west-secret"));
    expect(calls(fetchStub, "PUT")[0]).toMatchObject({
      path: `${SVC}/secrets/REGION`,
      body: { value: "eu-west-secret" },
    });
    // The form closed; the row is "Set"; the value is nowhere.
    await waitFor(() =>
      expect(screen.queryByLabelText("New value for REGION")).not.toBeInTheDocument()
    );
    expect(
      await screen.findByRole("button", { name: "Replace value for REGION" })
    ).toBeInTheDocument();
    expect(screen.queryByDisplayValue("eu-west-secret")).not.toBeInTheDocument();
    expect(document.body.innerHTML).not.toContain("eu-west-secret");
    // The page re-read the service for its missing-secrets list.
    expect(calls(fetchStub, "GET", SVC).filter((c) => c.path === SVC).length).toBeGreaterThan(1);
  });

  it("empties the field when saving fails, and says why", async () => {
    serve(
      { set: {}, referenced: ["REGION"] },
      {
        [`PUT ${SVC}/secrets/REGION`]: () =>
          jsonResponse(
            {
              detail: {
                code: "secret_value_too_large",
                field: "value",
                message: "A secret is at most 8192 bytes.",
              },
            },
            422
          ),
      }
    );
    const user = userEvent.setup();
    renderPage();
    await user.click(await screen.findByRole("button", { name: "Set value for REGION" }));
    await user.type(screen.getByLabelText("New value for REGION"), "abc");
    await user.click(screen.getByRole("button", { name: "Save value" }));
    expect(await screen.findByText("A secret is at most 8192 bytes.")).toBeInTheDocument();
    expect(screen.getByLabelText("New value for REGION")).toHaveValue("");
  });

  it("refuses an empty value without a request", async () => {
    serve({ set: {}, referenced: ["REGION"] });
    const user = userEvent.setup();
    renderPage();
    await user.click(await screen.findByRole("button", { name: "Set value for REGION" }));
    await user.click(screen.getByRole("button", { name: "Save value" }));
    expect(await screen.findByText("Enter a value.")).toBeInTheDocument();
    expect(calls(fetchStub, "PUT")).toEqual([]);
  });

  it("replaces a set value", async () => {
    const world: World = { set: { API_KEY: "one" }, referenced: ["API_KEY"] };
    serve(world);
    const user = userEvent.setup();
    renderPage();
    await user.click(await screen.findByRole("button", { name: "Replace value for API_KEY" }));
    await user.type(screen.getByLabelText("New value for API_KEY"), "two");
    await user.click(screen.getByRole("button", { name: "Save value" }));
    await waitFor(() => expect(world.set.API_KEY).toBe("two"));
  });

  it("clears through a plain confirm", async () => {
    const world: World = { set: { API_KEY: "one" }, referenced: ["API_KEY"] };
    serve(world);
    const user = userEvent.setup();
    renderPage();
    await user.click(await screen.findByRole("button", { name: "Clear API_KEY" }));
    const dialog = await screen.findByRole("dialog");
    expect(dialog).toHaveTextContent(
      "Clear API_KEY? Calls that read it will fail until you set it again."
    );
    expect(within(dialog).queryByRole("textbox")).not.toBeInTheDocument();
    await user.click(within(dialog).getByRole("button", { name: "Cancel" }));
    expect(calls(fetchStub, "DELETE")).toEqual([]);

    await user.click(screen.getByRole("button", { name: "Clear API_KEY" }));
    await user.click(
      within(await screen.findByRole("dialog")).getByRole("button", { name: "Clear" })
    );
    await waitFor(() => expect(world.set).toEqual({}));
    expect(await screen.findByText("Missing")).toBeInTheDocument();
  });

  it("adds a secret: the name is upper-cased and checked, the value is sent once", async () => {
    const world: World = { set: {}, referenced: [] };
    serve(world);
    const user = userEvent.setup();
    renderPage();
    const name = await screen.findByLabelText("Secret name");
    await user.type(name, "my_key");
    expect(name).toHaveValue("MY_KEY");
    await user.click(screen.getByRole("button", { name: "Add secret" }));
    expect(await screen.findByText("Enter a value.")).toBeInTheDocument();

    await user.type(screen.getByLabelText("Secret value"), "hush");
    await user.click(screen.getByRole("button", { name: "Add secret" }));
    // Wait on the UI (the form emptying after the response), not on the stub.
    await waitFor(() => expect(screen.getByLabelText("Secret name")).toHaveValue(""));
    await waitFor(() => expect(screen.getByLabelText("Secret value")).toHaveValue(""));
    expect(world.set.MY_KEY).toBe("hush");
    expect(document.body.innerHTML).not.toContain("hush");
    expect(
      await screen.findByRole("button", { name: "Replace value for MY_KEY" })
    ).toBeInTheDocument();
  });

  it("refuses a bad name and a name that already exists", async () => {
    serve({ set: { API_KEY: "x" }, referenced: ["API_KEY"] });
    const user = userEvent.setup();
    renderPage();
    // The list of existing names loads after the form; wait for it, or an
    // existing name is not yet known to be taken.
    await screen.findByRole("button", { name: "Replace value for API_KEY" });
    const name = await screen.findByLabelText("Secret name");
    await user.type(name, "1BAD");
    await user.type(screen.getByLabelText("Secret value"), "v");
    await user.click(screen.getByRole("button", { name: "Add secret" }));
    expect(
      await screen.findByText(/Use capital letters, digits and underscores/)
    ).toBeInTheDocument();

    await user.clear(name);
    await user.type(name, "api_key");
    await user.click(screen.getByRole("button", { name: "Add secret" }));
    expect(
      await screen.findByText("API_KEY already exists. Use Replace value.")
    ).toBeInTheDocument();
    expect(calls(fetchStub, "PUT")).toEqual([]);
  });
});
