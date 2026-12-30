/**
 * Sociable tests for PersonaNewPageInner — the full-page create form.
 *
 * Cluster: PersonaNewPageInner → useClient (real) → fetch (seam).
 * External seams mocked: fetch, next/navigation.
 */

import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ReactNode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AuthProvider } from "@/lib/auth";
import { PersonaNewPageInner } from "./PersonaNewPageInner";

const fetchStub = vi.hoisted(() => {
  const stub = vi.fn();
  vi.stubGlobal("fetch", stub);
  return stub;
});

const routerPush = vi.hoisted(() => vi.fn());

vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: routerPush, replace: vi.fn() }),
}));

process.env.NEXT_PUBLIC_API_URL = "http://localhost:8000";

function jsonResponse(data: unknown, status = 200): Response {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

const PROVIDER = { id: "provider-1", name: "OpenAI", enabled: true };
const MODEL = { id: "model-1", display_name: "gpt-5", enabled: true };
const MODEL_2 = { id: "model-2", display_name: "gpt-5-mini", enabled: true };
const CHAIN = {
  id: "chain-1",
  name: "EU only",
  created_at: "2026-10-07T00:00:00Z",
  updated_at: "2026-10-07T00:00:00Z",
  members: [],
};

function routeFetch(opts: { onPost?: () => Response } = {}) {
  fetchStub.mockImplementation((url: string, init?: RequestInit) => {
    const method = (init?.method ?? "GET").toUpperCase();
    if (typeof url === "string" && url.includes("/api/admin/providers") && method === "GET") {
      if (url.match(/\/providers\/[^/]+\/models/) || url.includes("/models")) {
        return Promise.resolve(jsonResponse([MODEL, MODEL_2]));
      }
      return Promise.resolve(jsonResponse([PROVIDER]));
    }
    if (typeof url === "string" && url.endsWith("/api/admin/model-chains")) {
      return Promise.resolve(jsonResponse([CHAIN]));
    }
    if (typeof url === "string" && url.includes("/api/admin/personas") && method === "POST") {
      return Promise.resolve(
        opts.onPost
          ? opts.onPost()
          : jsonResponse(
              {
                id: "new-persona",
                name: "Marketing",
                description: null,
                icon_url: null,
                models: [{ model_id: "model-1" }],
                created_at: "2026-08-31T00:00:00Z",
                updated_at: "2026-08-31T00:00:00Z",
                skills: [],
                automations: [],
              },
              201
            )
      );
    }
    return Promise.resolve(jsonResponse({}));
  });
}

function Wrapper({ children }: { children: ReactNode }) {
  return <AuthProvider>{children}</AuthProvider>;
}

function renderPage() {
  localStorage.setItem("collhive_token", "test-token");
  return render(
    <Wrapper>
      <PersonaNewPageInner />
    </Wrapper>
  );
}

beforeEach(() => {
  fetchStub.mockReset();
  routerPush.mockReset();
  localStorage.clear();
});

describe("PersonaNewPageInner", () => {
  // AdminShell.test.tsx's
  // own "shows a second level for /admin/personas/new" case renders a
  // synthetic `<PageHeader title="New persona">` stand-in, not this real
  // component — it pins the breadcrumb MECHANISM for this route's exact
  // activePrefix, not that THIS page actually renders that title. This
  // is the test that closes that gap.
  it("publishes 'New persona' as its PageHeader title", async () => {
    routeFetch();
    renderPage();
    expect(await screen.findByRole("heading", { name: "New persona" })).toBeInTheDocument();
  });

  it("shows a validation error when submitting with no name/model", async () => {
    routeFetch();
    renderPage();
    fireEvent.click(await screen.findByText(/create persona/i));
    expect(await screen.findByText(/name and a model are required/i)).toBeInTheDocument();
  });

  it("shows the 409 inline when the name collides — no dialog, no navigation", async () => {
    routeFetch({
      onPost: () => jsonResponse({ detail: "A persona named 'Finance' already exists." }, 409),
    });
    renderPage();

    const nameInput = await screen.findByLabelText(/^name$/i);
    fireEvent.change(nameInput, { target: { value: "Finance" } });

    await waitFor(() => expect(screen.getByLabelText("Entry 1 model")).toHaveValue("model-1"));

    fireEvent.click(screen.getByText(/create persona/i));

    // Asserts the EXACT rendered string, not a
    // loose /already exists/i match — that loose match is what let the
    // pre-fix "API error 409: A persona named 'Finance' already exists."
    // (the ApiError.message wrapper) pass unnoticed; this fails the moment
    // the 409 arm regresses back to reading .message.
    const alert = await screen.findByText("A persona named 'Finance' already exists.");
    expect(alert).toBeInTheDocument();
    // Role="alert" (screen-reader announcement)
    // and focus actually lands there, not stranded on <body>.
    expect(alert).toHaveAttribute("role", "alert");
    // Focus moves to the alert after it renders (an effect) — wait for it.
    await waitFor(() => expect(alert).toHaveFocus());
    expect(routerPush).not.toHaveBeenCalled();
    // Still on the create form — the Name field is still there, no dialog.
    expect(screen.getByLabelText(/^name$/i)).toBeInTheDocument();
  });

  it("submits the form and navigates to the created persona", async () => {
    routeFetch();
    renderPage();

    const nameInput = await screen.findByLabelText(/^name$/i);
    fireEvent.change(nameInput, { target: { value: "Marketing" } });

    // The first model loaded fills the first choice.
    await waitFor(() => expect(screen.getByLabelText("Entry 1 model")).toHaveValue("model-1"));

    fireEvent.click(screen.getByText(/create persona/i));

    await waitFor(() =>
      expect(routerPush).toHaveBeenCalledWith("/admin/personas?persona=new-persona")
    );
  });

  it("sends the Prompt field in the create body", async () => {
    routeFetch();
    renderPage();

    fireEvent.change(await screen.findByLabelText(/^name$/i), { target: { value: "Marketing" } });
    const promptField = screen.getByLabelText("Prompt");
    expect(
      screen.getByText(
        "Tone, how this persona introduces itself, and house rules. Task instructions belong to skills."
      )
    ).toBeInTheDocument();
    fireEvent.change(promptField, { target: { value: "You are Mia. Be upbeat." } });

    await waitFor(() => expect(screen.getByLabelText("Entry 1 model")).toHaveValue("model-1"));
    fireEvent.click(screen.getByText(/create persona/i));

    await waitFor(() => expect(routerPush).toHaveBeenCalled());
    const post = fetchStub.mock.calls.find(
      ([url, init]) =>
        typeof url === "string" &&
        url.includes("/api/admin/personas") &&
        (init as RequestInit | undefined)?.method === "POST"
    );
    expect(post).toBeDefined();
    const body = JSON.parse((post?.[1] as RequestInit).body as string);
    expect(body.prompt).toBe("You are Mia. Be upbeat.");
    // The one list: just the prefilled first choice — none of the
    // retired fields.
    expect(body.models).toEqual([{ model_id: "model-1" }]);
    for (const retired of ["model_id", "backups", "backup_model_id"]) {
      expect(retired in body).toBe(false);
    }
  });

  it("sends the whole models list — a model and a chain, in order, the chain first", async () => {
    const user = userEvent.setup();
    routeFetch();
    renderPage();
    fireEvent.change(await screen.findByLabelText(/^name$/i), { target: { value: "Marketing" } });
    await waitFor(() => expect(screen.queryByText(/Loading (models|chains)/)).toBeNull());
    // The first choice starts as the first model loaded; make it model-1 on purpose.
    await user.selectOptions(screen.getByLabelText("Entry 1 model"), "model-1");

    const models = within(screen.getByRole("group", { name: "Models setting" }));
    await user.click(models.getByRole("button", { name: "Add model or chain" }));
    await user.selectOptions(screen.getByLabelText("Entry 2 model"), "model-2");
    await user.click(models.getByRole("button", { name: "Add model or chain" }));
    const rows = within(screen.getByRole("list", { name: "Models list" })).getAllByRole("listitem");
    await user.click(within(rows[2]).getByRole("radio", { name: "Chain" }));
    await user.selectOptions(screen.getByLabelText("Entry 3 chain"), "chain-1");
    // Then make the chain the FIRST choice.
    await user.click(screen.getByRole("button", { name: "Move EU only up" }));
    await user.click(screen.getByRole("button", { name: "Move EU only up" }));

    await user.click(screen.getByText(/create persona/i));
    await waitFor(() => expect(routerPush).toHaveBeenCalled());
    const post = fetchStub.mock.calls.find(
      ([url, init]) =>
        typeof url === "string" &&
        url.includes("/api/admin/personas") &&
        (init as RequestInit | undefined)?.method === "POST"
    );
    const body = JSON.parse((post?.[1] as RequestInit).body as string);
    expect(body.models).toEqual([
      { chain_id: "chain-1" },
      { model_id: "model-1" },
      { model_id: "model-2" },
    ]);
  });

  it("will not create a persona without a model, and says so", async () => {
    const user = userEvent.setup();
    routeFetch();
    renderPage();
    fireEvent.change(await screen.findByLabelText(/^name$/i), { target: { value: "Marketing" } });
    await waitFor(() => expect(screen.getByLabelText("Entry 1 model")).toHaveValue("model-1"));
    await user.click(screen.getByRole("button", { name: /^Remove / }));
    expect(screen.getByTestId("form-persona-new-model-hint")).toHaveTextContent(
      "This setting needs at least one model."
    );
    await user.click(screen.getByText(/create persona/i));
    expect(await screen.findByText("Name and a model are required.")).toBeInTheDocument();
    expect(routerPush).not.toHaveBeenCalled();
  });

  it("sends an empty Answer check list by default and the chosen one when set", async () => {
    const user = userEvent.setup();
    routeFetch();
    renderPage();
    fireEvent.change(await screen.findByLabelText(/^name$/i), { target: { value: "Marketing" } });
    await waitFor(() => expect(screen.getByLabelText("Entry 1 model")).toHaveValue("model-1"));
    const check = within(screen.getByRole("group", { name: "Answer check setting" }));
    expect(check.getByText(/no answer check/i)).toBeInTheDocument();
    await user.click(check.getByRole("button", { name: "Add model or chain" }));
    await user.selectOptions(check.getByLabelText("Entry 1 model"), "model-2");
    await user.click(screen.getByText(/create persona/i));
    await waitFor(() => expect(routerPush).toHaveBeenCalled());
    const post = fetchStub.mock.calls.find(
      ([url, init]) =>
        typeof url === "string" &&
        url.includes("/api/admin/personas") &&
        (init as RequestInit | undefined)?.method === "POST"
    );
    const body = JSON.parse((post?.[1] as RequestInit).body as string);
    expect(body.models).toEqual([{ model_id: "model-1" }]);
    expect(body.check_models).toEqual([{ model_id: "model-2" }]);
  });

  it("shows a refusal of the Answer check list at that setting, not at the models", async () => {
    const user = userEvent.setup();
    routeFetch({
      onPost: () =>
        jsonResponse(
          { detail: { code: "unknown_model", setting: "check_models", message: "server wording" } },
          422
        ),
    });
    renderPage();
    fireEvent.change(await screen.findByLabelText(/^name$/i), { target: { value: "Marketing" } });
    await waitFor(() => expect(screen.queryByText(/Loading models/)).toBeNull());
    await user.click(screen.getByText(/create persona/i));
    const check = screen.getByRole("group", { name: "Answer check setting" });
    expect(await within(check).findByRole("alert")).toHaveTextContent(/no longer exists/);
    expect(
      within(screen.getByRole("group", { name: "Models setting" })).queryByRole("alert")
    ).toBeNull();
  });

  it("shows a 422 model-setting refusal inline at the model setting", async () => {
    const user = userEvent.setup();
    routeFetch({
      onPost: () =>
        jsonResponse(
          { detail: { code: "duplicate_chain", setting: "models", message: "server wording" } },
          422
        ),
    });
    renderPage();
    fireEvent.change(await screen.findByLabelText(/^name$/i), { target: { value: "Marketing" } });
    await waitFor(() => expect(screen.queryByText(/Loading models/)).toBeNull());
    await user.click(screen.getByText(/create persona/i));
    const setting = screen.getByRole("group", { name: "Models setting" });
    expect(await within(setting).findByRole("alert")).toHaveTextContent(
      "A chain may appear only once in a list."
    );
    expect(routerPush).not.toHaveBeenCalled();
  });

  // The hand-rolled
  // "Personas › New persona" mini-breadcrumb this page used to render was
  // deleted in favour of AdminShell's own
  // top-bar breadcrumb — but that breadcrumb is plain text sitewide,
  // never a link, so deleting the old one also deleted its real
  // `<Link href="/admin/personas">`, the only way back to Personas other
  // than scrolling to the bottom Cancel button. This pins the real link,
  // not just its label text.
  it("renders a working back-link to /admin/personas", async () => {
    routeFetch();
    renderPage();

    const backLink = (await screen.findByRole("link", {
      name: /back to personas/i,
    })) as HTMLAnchorElement;
    expect(backLink.getAttribute("href")).toBe("/admin/personas");
  });
});
