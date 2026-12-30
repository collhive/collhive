/**
 * Sociable tests for Admin → Models (five tabs and one
 * list per setting): the five roles (Supervisor, Admin
 * Assistant, Conversation title, Guard, Conversation summary) are each one shared `ModelSetting` —
 * ONE ordered list of models and chains, the first entry the first choice —
 * on a tab of their own, the selected tab in the URL (`?tab=`).
 *
 * Cluster: ModelsPage → TabStrip / ModelSetting → ModelListEditor →
 * ModelSelect / ChainSelect → the shared picker store → useClient (real) →
 * fetch (seam).
 *
 * External seams mocked: fetch (URL-routed) and next/navigation (a small
 * stateful stand-in: `router.replace` rewrites the search params that
 * `useSearchParams` reads, the way the App Router does).
 *
 * Behaviour verified:
 *   1. Four tabs (a `tablist`), the first selected; `?tab=guard` selects
 *      Guard; an unknown value is the first tab; choosing a tab writes the URL.
 *   2. Arrow keys / Home / End move between the tabs, selection following focus.
 *   3. A tab shows ONE list editor, the stored list in order (a chain first
 *      included), "First choice" on the first row.
 *   4. Save sends `<setting>_models` — the WHOLE list in order, blank rows left
 *      out — for the settings that changed, from any tab; a tab with unsaved
 *      changes carries a dot.
 *   5. However many pickers the page shows, the model list and the chain list
 *      are each fetched once (the shared store).
 *   6. A 422 model-setting refusal (`{code, setting, message}`) renders under
 *      the setting it names, worded by its code, and switches to that tab;
 *      any other failure renders once for the page.
 *   7. The Admin Assistant's navigate (`/admin/models?tab=…`) reloads the
 *      settings.
 */

import type { SystemConfigResponse } from "@collhive/types";
import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ReactNode } from "react";
import { beforeAll, beforeEach, describe, expect, it, vi } from "vitest";
import { AGENT_NAVIGATE_EVENT } from "@/lib/agentEvents";
import { AuthProvider } from "@/lib/auth";
import { type ModelSettingErrorCode, SETTING_RULE_TEXT } from "@/lib/modelList";
import ModelsPage from "./page";

const fetchStub = vi.hoisted(() => {
  const stub = vi.fn();
  vi.stubGlobal("fetch", stub);
  return stub;
});

// A tiny stand-in for the App Router's URL: the page writes its tab with
// `history.replaceState`, which the App Router integrates — here `replaceState`
// is spied on and rewrites the search params, and `useSearchParams`
// re-renders on the change.
const nav = vi.hoisted(() => {
  let search = new URLSearchParams();
  const listeners = new Set<() => void>();
  const api = {
    get: () => search,
    subscribe: (l: () => void) => {
      listeners.add(l);
      return () => listeners.delete(l);
    },
    set(query: string) {
      search = new URLSearchParams(query);
      for (const l of listeners) l();
    },
    replace: vi.fn(),
  };
  return api;
});

beforeAll(() => {
  vi.spyOn(window.history, "replaceState").mockImplementation((_state, _title, url) => {
    const target = String(url);
    nav.replace(target);
    nav.set(target.split("?")[1] ?? "");
  });
});

vi.mock("next/navigation", async () => {
  const React = await import("react");
  return {
    useRouter: () => ({ push: vi.fn(), replace: vi.fn() }),
    usePathname: () => "/admin/models",
    useSearchParams: () => React.useSyncExternalStore(nav.subscribe, nav.get, nav.get),
  };
});

process.env.NEXT_PUBLIC_API_URL = "http://localhost:8000";

function jsonResponse(data: unknown, status = 200): Response {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

const SYSTEM_CONFIG: SystemConfigResponse = {
  id: 1,
  platform_version: "1.0",
  update_channel: "stable",
  offline_mode: false,
  supervisor_models: [{ model_id: "m1" }, { model_id: "m2" }, { chain_id: "c1" }],
  admin_agent_models: [{ model_id: "m1" }],
  title_generator_models: [{ model_id: "m2" }],
  guard_models: [],
  summary_models: [],
  prompt_improvement_models: [],
  last_migration: null,
  maintenance_mode: false,
  maintenance_message: null,
  chat_policy_enabled: false,
  chat_policy_whitelist: null,
  chat_policy_blacklist: null,
  chat_policy_refusal_message: null,
  tool_error_policy: "retry_read_only",
  environment_max_sandboxes_total: 20,
  chat_user_running_turns_limit: 5,
  chat_max_personas_per_turn: 3,
  history_max_tokens: 16000,
  summarise_older_messages: true,
  automations_allow_writes: true,
  push_notifications_enabled: true,
  summary_max_tokens: 2000,
  updated_at: "2026-06-29T00:00:00Z",
};

const CHAINS = [
  {
    id: "c1",
    name: "EU only",
    created_at: "2026-10-07T00:00:00Z",
    updated_at: "2026-10-07T00:00:00Z",
    members: [
      {
        model_id: "m2",
        position: 0,
        display_name: "Small",
        provider_id: "p1",
        provider_name: "Mistral",
        usable: true,
        unusable_reason: null,
      },
    ],
  },
];

let patchResponse: () => Response = () => jsonResponse(SYSTEM_CONFIG);

beforeEach(() => {
  fetchStub.mockReset();
  nav.replace.mockReset();
  nav.set("");
  localStorage.clear();
  localStorage.setItem("collhive_token", "test-token");
  patchResponse = () => jsonResponse(SYSTEM_CONFIG);
  fetchStub.mockImplementation(async (url: string, init?: RequestInit) => {
    const path = new URL(url).pathname;
    if (path === "/api/admin/system/config") {
      return init?.method === "PATCH" ? patchResponse() : jsonResponse(SYSTEM_CONFIG);
    }
    if (path === "/api/admin/providers") {
      return jsonResponse([{ id: "p1", name: "Mistral", enabled: true }]);
    }
    if (path === "/api/admin/providers/p1/models") {
      return jsonResponse(
        [
          ["m1", "Large"],
          ["m2", "Small"],
          ["m3", "Medium"],
        ].map(([id, display_name]) => ({ id, display_name, enabled: true }))
      );
    }
    if (path === "/api/admin/model-chains") return jsonResponse(CHAINS);
    return jsonResponse({});
  });
});

function Wrapper({ children }: { children: ReactNode }) {
  return <AuthProvider>{children}</AuthProvider>;
}

/** Renders the page; `query` is the URL's search string (`tab=guard`). */
async function renderPage(query = "") {
  nav.set(query);
  render(
    <Wrapper>
      <ModelsPage />
    </Wrapper>
  );
  await screen.findByRole("tablist", { name: "Model roles" });
  await waitFor(() => expect(screen.queryByText(/Loading (models|chains)/)).toBeNull());
}

const TABS = [
  "Supervisor",
  "Studio Assistant",
  "Conversation title",
  "Guard",
  "Conversation summary",
  "Prompt improvement",
];
const tab = (name: string) => screen.getByRole("tab", { name: new RegExp(`^${name}`) });
const goTo = async (user: ReturnType<typeof userEvent.setup>, name: string) => {
  await user.click(tab(name));
};
const listIn = (label: string) => screen.getByRole("list", { name: `${label} list` });

function patchBody(): Record<string, unknown> {
  const call = fetchStub.mock.calls.find(
    ([url, init]) =>
      String(url).endsWith("/api/admin/system/config") &&
      (init as RequestInit | undefined)?.method === "PATCH"
  );
  expect(call).toBeDefined();
  return JSON.parse((call?.[1] as RequestInit).body as string);
}

const gets = (suffix: string) =>
  fetchStub.mock.calls.filter(
    ([url, init]) =>
      String(url).endsWith(suffix) && ((init as RequestInit | undefined)?.method ?? "GET") === "GET"
  ).length;

describe("Admin → Models — tabs, the selected one in the URL", () => {
  it("shows five tabs and selects the first by default", async () => {
    await renderPage();
    const tabs = within(screen.getByRole("tablist", { name: "Model roles" })).getAllByRole("tab");
    expect(tabs.map((t) => t.textContent)).toEqual(TABS);
    expect(tab("Supervisor")).toHaveAttribute("aria-selected", "true");
    expect(tab("Guard")).toHaveAttribute("aria-selected", "false");
    // Only the selected tab is in the Tab order.
    expect(tab("Supervisor")).toHaveAttribute("tabindex", "0");
    expect(tab("Guard")).toHaveAttribute("tabindex", "-1");
    // The panel is named by its tab and holds that role's setting.
    const panel = screen.getByRole("tabpanel");
    expect(panel).toHaveAttribute("aria-labelledby", tab("Supervisor").id);
    expect(tab("Supervisor")).toHaveAttribute("aria-controls", panel.id);
    expect(within(panel).getByRole("group", { name: "Supervisor Model setting" })).toBeVisible();
    expect(screen.queryByRole("group", { name: "Guard Model (Chat Policy) setting" })).toBeNull();
  });

  it("opens the tab the URL names, and the first one for anything else", async () => {
    await renderPage("tab=guard");
    expect(tab("Guard")).toHaveAttribute("aria-selected", "true");
    expect(
      screen.getByRole("group", { name: "Guard Model (Chat Policy) setting" })
    ).toBeInTheDocument();
  });

  it("treats an unknown ?tab= value as the first tab", async () => {
    await renderPage("tab=nonsense");
    expect(tab("Supervisor")).toHaveAttribute("aria-selected", "true");
  });

  it("choosing a tab writes it to the URL (replaceState, no new history entry)", async () => {
    const user = userEvent.setup();
    await renderPage();
    await goTo(user, "Conversation title");
    expect(nav.replace).toHaveBeenLastCalledWith("/admin/models?tab=title_generator");
    expect(tab("Conversation title")).toHaveAttribute("aria-selected", "true");
    expect(
      screen.getByRole("group", { name: "Conversation Title Model setting" })
    ).toBeInTheDocument();
  });

  it("moves between tabs with the arrow keys, Home and End, selection following focus", async () => {
    const user = userEvent.setup();
    await renderPage();
    tab("Supervisor").focus();
    await user.keyboard("{ArrowRight}");
    expect(tab("Studio Assistant")).toHaveFocus();
    expect(tab("Studio Assistant")).toHaveAttribute("aria-selected", "true");
    expect(nav.replace).toHaveBeenLastCalledWith("/admin/models?tab=admin_agent");
    await user.keyboard("{End}");
    expect(tab("Prompt improvement")).toHaveFocus();
    expect(tab("Prompt improvement")).toHaveAttribute("aria-selected", "true");
    await user.keyboard("{ArrowRight}");
    // Wraps around.
    expect(tab("Supervisor")).toHaveFocus();
    await user.keyboard("{ArrowLeft}");
    expect(tab("Prompt improvement")).toHaveFocus();
    await user.keyboard("{Home}");
    expect(tab("Supervisor")).toHaveFocus();
    expect(tab("Supervisor")).toHaveAttribute("aria-selected", "true");
  });

  it("a reload with the same URL lands on the same tab", async () => {
    const user = userEvent.setup();
    await renderPage();
    await goTo(user, "Guard");
    expect(nav.get().get("tab")).toBe("guard");
    // Same URL, fresh mount.
    render(
      <Wrapper>
        <ModelsPage />
      </Wrapper>
    );
    await waitFor(() =>
      expect(screen.getAllByRole("tab", { name: /^Guard/, selected: true }).length).toBeGreaterThan(
        0
      )
    );
  });
});

describe("Admin → Models — one ModelSetting per role", () => {
  it("shows the Supervisor's one list in stored order, the first row the first choice", async () => {
    await renderPage();
    const supervisor = listIn("Supervisor Model");
    expect(within(supervisor).getByLabelText("Entry 1 model")).toHaveValue("m1");
    expect(within(supervisor).getByLabelText("Entry 2 model")).toHaveValue("m2");
    expect(within(supervisor).getByLabelText("Entry 3 chain")).toHaveValue("c1");
    expect(screen.getByTestId("form-supervisor-model-entry-caption-0")).toHaveTextContent(
      "First choice"
    );
    expect(screen.getByTestId("form-supervisor-model-entry-caption-1")).toHaveTextContent("Then");
    // No separate primary picker any more: the only labelled "Supervisor Model"
    // control is the list.
    expect(screen.queryByLabelText("Supervisor Model")).toBeNull();
  });

  it("each tab holds its own role's list; the guard's is empty and says what that means", async () => {
    const user = userEvent.setup();
    await renderPage();
    await goTo(user, "Studio Assistant");
    expect(within(listIn("Studio Assistant Model")).getByLabelText("Entry 1 model")).toHaveValue(
      "m1"
    );
    await goTo(user, "Conversation title");
    expect(within(listIn("Conversation Title Model")).getByLabelText("Entry 1 model")).toHaveValue(
      "m2"
    );
    await goTo(user, "Guard");
    expect(
      screen.getByText("No guard model — the turn's persona model is used.")
    ).toBeInTheDocument();
  });

  it("saves the WHOLE list in order, chains included, blank rows left out — from any tab", async () => {
    const user = userEvent.setup();
    await renderPage();

    // Supervisor: make the chain the FIRST choice (the whole list must be
    // sent, not just its first entry).
    await user.click(screen.getByRole("button", { name: "Move EU only up" }));
    await user.click(screen.getByRole("button", { name: "Move EU only up" }));

    // Admin Assistant: add a chain.
    await goTo(user, "Studio Assistant");
    await user.click(screen.getByRole("button", { name: "Add model or chain" }));
    const added = within(listIn("Studio Assistant Model")).getAllByRole("listitem")[1];
    await user.click(within(added).getByRole("radio", { name: "Chain" }));
    await user.selectOptions(screen.getByLabelText("Entry 2 chain"), "c1");

    // Title generator: add a model, plus a blank row (not sent).
    await goTo(user, "Conversation title");
    await user.click(screen.getByRole("button", { name: "Add model or chain" }));
    await user.selectOptions(screen.getByLabelText("Entry 2 model"), "m3");
    await user.click(screen.getByRole("button", { name: "Add model or chain" }));

    // Guard: set a first choice and one more.
    await goTo(user, "Guard");
    await user.click(screen.getByRole("button", { name: "Add model or chain" }));
    await user.selectOptions(screen.getByLabelText("Entry 1 model"), "m1");
    await user.click(screen.getByRole("button", { name: "Add model or chain" }));
    await user.selectOptions(screen.getByLabelText("Entry 2 model"), "m2");

    await user.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => patchBody());
    expect(patchBody()).toEqual({
      supervisor_models: [{ chain_id: "c1" }, { model_id: "m1" }, { model_id: "m2" }],
      admin_agent_models: [{ model_id: "m1" }, { chain_id: "c1" }],
      title_generator_models: [{ model_id: "m2" }, { model_id: "m3" }],
      guard_models: [{ model_id: "m1" }, { model_id: "m2" }],
    });
  });

  it("sends only the settings that changed, and marks the tab that has unsaved changes", async () => {
    const user = userEvent.setup();
    await renderPage();
    await goTo(user, "Guard");
    await user.click(screen.getByRole("button", { name: "Add model or chain" }));
    await user.selectOptions(screen.getByLabelText("Entry 1 model"), "m3");
    expect(tab("Guard")).toHaveAccessibleName("Guard, unsaved changes");
    expect(tab("Supervisor")).toHaveAccessibleName("Supervisor");
    await user.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => patchBody());
    expect(patchBody()).toEqual({ guard_models: [{ model_id: "m3" }] });
  });

  it("many pickers on a tab, one model fetch and one chain fetch", async () => {
    const user = userEvent.setup();
    await renderPage("tab=guard");
    await new Promise((r) => setTimeout(r, 50));
    const before = [
      gets("/api/admin/providers"),
      gets("/api/admin/providers/p1/models"),
      gets("/api/admin/model-chains"),
    ];
    expect(before).toEqual([1, 1, 1]);
    for (let i = 0; i < 3; i++) {
      await user.click(screen.getByRole("button", { name: "Add model or chain" }));
    }
    expect(screen.getAllByRole("combobox").length).toBe(3);
    // Adding pickers to the tab adds no fetch.
    expect([
      gets("/api/admin/providers"),
      gets("/api/admin/providers/p1/models"),
      gets("/api/admin/model-chains"),
    ]).toEqual(before);
  });

  it("keeps a tab's unsaved edits when you switch away and back", async () => {
    const user = userEvent.setup();
    await renderPage();
    await user.click(screen.getByRole("button", { name: "Remove EU only" }));
    await goTo(user, "Guard");
    await goTo(user, "Supervisor");
    expect(within(listIn("Supervisor Model")).queryByLabelText("Entry 3 chain")).toBeNull();
    expect(tab("Supervisor")).toHaveAccessibleName("Supervisor, unsaved changes");
  });

  // A refusal is mapped by its `code` and shown
  // under the setting its `setting` names — never matched by text, never
  // guessed from what changed. The save below changes only the guard, and
  // the refusal names a different setting every time but the last (the page
  // switches to that tab to show it).
  const REFUSALS: [string, string, string, string][] = [
    ["duplicate_model", "title_generator", "form-title-generator-model", "Conversation title"],
    ["duplicate_chain", "supervisor", "form-supervisor-model", "Supervisor"],
    ["unknown_model", "admin_agent", "form-admin-agent-model", "Studio Assistant"],
    ["unknown_chain", "guard", "form-guard-model", "Guard"],
    ["empty_list", "guard", "form-guard-model", "Guard"],
  ];
  for (const [code, setting, id, tabName] of REFUSALS) {
    it(`shows a ${code} refusal for ${setting}_models under that setting, worded by its code`, async () => {
      const user = userEvent.setup();
      patchResponse = () =>
        jsonResponse(
          { detail: { code, setting: `${setting}_models`, message: "server wording" } },
          422
        );
      await renderPage("tab=guard");
      await user.click(screen.getByRole("button", { name: "Add model or chain" }));
      await user.selectOptions(screen.getByLabelText("Entry 1 model"), "m3");
      await user.click(screen.getByRole("button", { name: "Save" }));
      const problem = await screen.findByTestId(`${id}-problem`);
      expect(problem).toHaveTextContent(SETTING_RULE_TEXT[code as ModelSettingErrorCode]);
      expect(problem).toHaveAttribute("role", "alert");
      expect(screen.getAllByRole("alert")).toHaveLength(1);
      expect(tab(tabName)).toHaveAttribute("aria-selected", "true");
    });
  }

  it("shows a refusal naming no setting of this page once, under the card", async () => {
    const user = userEvent.setup();
    patchResponse = () =>
      jsonResponse(
        { detail: { code: "unknown_model", setting: null, message: "server wording" } },
        422
      );
    await renderPage("tab=guard");
    await user.click(screen.getByRole("button", { name: "Add model or chain" }));
    await user.selectOptions(screen.getByLabelText("Entry 1 model"), "m3");
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(await screen.findByText(SETTING_RULE_TEXT.unknown_model)).toHaveAttribute(
      "role",
      "alert"
    );
    expect(screen.queryByTestId("form-guard-model-problem")).toBeNull();
  });

  it("shows any other save failure once for the page", async () => {
    const user = userEvent.setup();
    patchResponse = () => jsonResponse({ detail: "Database unavailable" }, 500);
    await renderPage("tab=guard");
    await user.click(screen.getByRole("button", { name: "Add model or chain" }));
    await user.selectOptions(screen.getByLabelText("Entry 1 model"), "m3");
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(await screen.findByText("Database unavailable")).toHaveAttribute("role", "alert");
    expect(screen.queryByTestId("form-guard-model-problem")).toBeNull();
  });
});

describe("Admin → Models — agent navigation refresh", () => {
  it("follows the tab the assistant's route names, even when router.push is ignored", async () => {
    await renderPage();
    expect(tab("Supervisor")).toHaveAttribute("aria-selected", "true");
    act(() => {
      window.dispatchEvent(
        new CustomEvent(AGENT_NAVIGATE_EVENT, { detail: { route: "/admin/models?tab=guard" } })
      );
    });
    await waitFor(() => expect(tab("Guard")).toHaveAttribute("aria-selected", "true"));
    expect(nav.replace).toHaveBeenLastCalledWith("/admin/models?tab=guard");
    // A route naming no known tab, or another page, changes nothing.
    act(() => {
      window.dispatchEvent(
        new CustomEvent(AGENT_NAVIGATE_EVENT, { detail: { route: "/admin/models?tab=nope" } })
      );
      window.dispatchEvent(
        new CustomEvent(AGENT_NAVIGATE_EVENT, {
          detail: { route: "/admin/system?tab=admin_agent" },
        })
      );
    });
    expect(tab("Guard")).toHaveAttribute("aria-selected", "true");
  });

  function serveAfterAssistantWrite() {
    const base = fetchStub.getMockImplementation();
    fetchStub.mockImplementation(async (url: string, init?: RequestInit) => {
      const path = new URL(url).pathname;
      if (path === "/api/admin/system/config" && init?.method !== "PATCH") {
        return jsonResponse({ ...SYSTEM_CONFIG, guard_models: [{ model_id: "m3" }] });
      }
      return base?.(url, init);
    });
  }

  it("reloads the settings and the shared picker lists when the assistant navigates to a tab here", async () => {
    await renderPage("tab=guard");
    expect(
      screen.getByText("No guard model — the turn's persona model is used.")
    ).toBeInTheDocument();
    // Let the shared lists' own mount revalidation settle first.
    await new Promise((r) => setTimeout(r, 50));
    const modelLoads = gets("/api/admin/providers/p1/models");
    const chainLoads = gets("/api/admin/model-chains");

    serveAfterAssistantWrite();
    act(() => {
      window.dispatchEvent(
        new CustomEvent(AGENT_NAVIGATE_EVENT, { detail: { route: "/admin/models?tab=guard" } })
      );
    });

    await waitFor(() =>
      expect(
        within(listIn("Guard Model (Chat Policy)")).getByLabelText("Entry 1 model")
      ).toHaveValue("m3")
    );
    await waitFor(() => {
      expect(gets("/api/admin/providers/p1/models")).toBeGreaterThan(modelLoads);
      expect(gets("/api/admin/model-chains")).toBeGreaterThan(chainLoads);
    });
  });

  it("ignores a navigation to a different route", async () => {
    await renderPage("tab=guard");
    const configLoads = gets("/api/admin/system/config");
    serveAfterAssistantWrite();
    act(() => {
      window.dispatchEvent(
        new CustomEvent(AGENT_NAVIGATE_EVENT, { detail: { route: "/admin/system" } })
      );
    });
    await new Promise((r) => setTimeout(r, 20));
    expect(gets("/api/admin/system/config")).toBe(configLoads);
    expect(
      screen.getByText("No guard model — the turn's persona model is used.")
    ).toBeInTheDocument();
  });
});

describe("Admin → Models — the Conversation summary tab", () => {
  it("is its own tab, named in the URL, with the fallback explained when empty", async () => {
    const user = userEvent.setup();
    await renderPage();
    await goTo(user, "Conversation summary");
    expect(nav.replace).toHaveBeenLastCalledWith("/admin/models?tab=summary");
    expect(
      screen.getByRole("group", { name: "Conversation Summary Model setting" })
    ).toBeInTheDocument();
    expect(
      screen.getByText("No summary model — the answering persona's own models write it.")
    ).toBeInTheDocument();
  });

  it("opens from ?tab=summary and saves summary_models alone", async () => {
    const user = userEvent.setup();
    await renderPage("tab=summary");
    expect(tab("Conversation summary")).toHaveAttribute("aria-selected", "true");
    await user.click(screen.getByRole("button", { name: "Add model or chain" }));
    await user.selectOptions(screen.getByLabelText("Entry 1 model"), "m3");
    expect(tab("Conversation summary")).toHaveAccessibleName(
      "Conversation summary, unsaved changes"
    );
    await user.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(patchBody()).toEqual({ summary_models: [{ model_id: "m3" }] }));
  });
});

describe("Admin → Models — the Prompt improvement tab", () => {
  it("is its own tab, named in the URL, and says an empty list switches the button off", async () => {
    const user = userEvent.setup();
    await renderPage();
    await goTo(user, "Prompt improvement");
    expect(nav.replace).toHaveBeenLastCalledWith("/admin/models?tab=prompt_improvement");
    expect(
      screen.getByRole("group", { name: "Prompt Improvement Model setting" })
    ).toBeInTheDocument();
    expect(
      screen.getByText("No model — Improve my prompt is off for everyone.")
    ).toBeInTheDocument();
  });

  it("opens from ?tab=prompt_improvement and saves prompt_improvement_models alone", async () => {
    const user = userEvent.setup();
    await renderPage("tab=prompt_improvement");
    expect(tab("Prompt improvement")).toHaveAttribute("aria-selected", "true");
    await user.click(screen.getByRole("button", { name: "Add model or chain" }));
    await user.selectOptions(screen.getByLabelText("Entry 1 model"), "m3");
    await user.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() =>
      expect(patchBody()).toEqual({ prompt_improvement_models: [{ model_id: "m3" }] })
    );
  });
});
