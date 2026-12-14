/**
 * Sociable tests for the admin-agent "focus_element" round trip.
 *
 * This file originally covered only the frontend half of the bug: no entity
 * row in `apps/admin` ever carried a bare `data-agent-id={entity.id}` — every
 * one that existed was prefixed (`block-row-${id}`, `btn-edit-server-${id}`,
 * …), so `useAgentActions`' `domFocus` (`document.querySelector(selector)`
 * then `el?.focus()`) missed silently. That fix alone
 * was insufficient: the backend never emitted a `FocusElement` in the first
 * place. `_resolve_ui_effect` (`backend/admin_agent/tools/wrapper.py`)
 * checked `on_success_ui.navigate` first and returned on that match; every
 * write tool sets BOTH `navigate` and `focus`, so `navigate` always won and
 * `focus` was dead code for every real tool — fixed on the backend side (see
 * `test_admin_control_tools.py`'s registry-driven regression test). This
 * file's tests below still exercise a real, correctly-shaped `FocusElement`
 * action end to end on the frontend, independent of whether the backend
 * actually produces one.
 *
 * These tests drive the REAL client path: render the real markup/component
 * for a given entity type with a known id, run the REAL `useAgentActions`
 * hook against a `FocusElement` action shaped exactly like the backend's,
 * and assert the row is what actually receives focus. Only `next/navigation`
 * and (where a describe block needs it) `fetch` — the external seams the
 * rendered pages themselves depend on — are mocked; everything else is real.
 *
 * Covers all six write tools' entity types:
 *  - automation blocks (`automation_blocks_write`) and LLM models
 *    (`llm_models_write`) — both moved onto `DataTable`; the
 *    bare `data-agent-id` + `tabIndex={-1}` fix lives on an inner focusable
 *    element within the relevant column (DataTable's own `<tr>` carries no
 *    `tabIndex`), exercised below against markup shaped exactly like each
 *    page's real column render.
 *  - MCP servers (`mcp_servers_write` / `local_mcp_servers_write`) and
 *    personas — `McpServersPageInner` was rewritten onto the shared
 *    `DataTable` too (`McpServerKindSection`, this describe block's old
 *    render target, is now dead code — deleted). `DataTable`'s own generic
 *    `tabIndex` fix is tested directly once
 *    (`renderMinimalDataTable` below, covering every DataTable-based page's
 *    contract at once — Personas/MCP servers/Users/Blocks/Models all render
 *    through it), and the "end to end on the two migrated pages" block
 *    further below additionally drives the real `PersonasPageInner` and
 *    `McpServersPageInner` end to end, so the fix is proven both at the
 *    shared-primitive level and in situ.
 *  - skills (`skills_write`) — the bare `data-agent-id={id}` +
 *    `tabIndex={-1}` fix lives on `SkillListRow.tsx` (the Skills page's
 *    row removed skill groups). Exercised against the real
 *    `SkillListRow` (pure presentational, no seams to mock) — not a
 *    fabricated `<div>` "shaped like the fix". (The roles row went with
 *    the Access page.)
 *
 * Also covers: the backend can emit `focus_element`
 * before the target's list has finished loading (a `navigate_to` to a page
 * that fetches its rows in a `useEffect`). `domFocus` retries via a
 * `MutationObserver` until the element appears or a timeout elapses; see the
 * "target renders after the action" and "target never appears" cases below.
 */

import type {
  AgentAction,
  BackendSchemasSkillsSkillResponse,
  BlockResponse,
  McpServerResponse,
  ModelResponse,
} from "@collhive/types";
import { act, render, renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { AuthProvider } from "@/lib/auth";
import { DataTable } from "../app/admin/_components/DataTable";
import { SkillListRow } from "../app/admin/automations/skills/_components/SkillListRow";
import { PersonasPageInner } from "../app/admin/personas/PersonasPageInner";
import { McpServersPageInner } from "../app/admin/tools/mcp-servers/McpServersPageInner";
import { useAgentActions } from "./useAgentActions";

vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: vi.fn() }),
  useSearchParams: () => ({ get: () => null }),
  usePathname: () => "/admin",
}));

// jsdom doesn't implement scrollIntoView (a real browser API `domFocus` also
// calls) — stub it like any other unimplemented browser API, per the
// sociable-testing convention (mock only true external seams).
Element.prototype.scrollIntoView = vi.fn();

/** Runs the exact FocusElement shape `wrapper.py`'s `_resolve_ui_effect` emits. */
function runFocus(id: string) {
  const { result } = renderHook(() => useAgentActions());
  act(() => {
    result.current.executeAll([
      { action_type: "focus_element", selector: `[data-agent-id="${id}"]` } as AgentAction,
    ]);
  });
}

function AuthWrapper({ children }: { children: ReactNode }) {
  return <AuthProvider>{children}</AuthProvider>;
}

function makeBlock(overrides: Partial<BlockResponse> = {}): BlockResponse {
  return {
    id: "block-1",
    kind: "action",
    subtype: "ai_step",
    display_name: "My AI Step",
    description: "Does AI things",
    config: {},
    parameter_schema: {},
    max_autonomy: null,
    caps: {},
    enabled: true,
    created_at: "2026-07-01T00:00:00Z",
    updated_at: "2026-07-01T00:00:00Z",
    ...overrides,
  } as BlockResponse;
}

function makeModel(overrides: Partial<ModelResponse> = {}): ModelResponse {
  return {
    id: "model-1",
    provider_id: "prov-1",
    model_identifier: "gpt-x",
    display_name: "GPT X",
    context_window: 128000,
    cost_per_1k_input_tokens: null,
    cost_per_1k_output_tokens: null,
    thinking_level: null,
    modalities: [],
    enabled: true,
    max_retries: 3,
    honor_retry_after: true,
    retry_after_max_seconds: 120,
    retry_wait_strategy: "exponential_jitter",
    retry_fixed_wait_seconds: 5,
    output_retries: 2,
    created_at: "2026-07-01T00:00:00Z",
    ...overrides,
  };
}

function makeServer(overrides: Partial<McpServerResponse> = {}): McpServerResponse {
  return {
    id: "srv-1",
    name: "my-server",
    display_name: "My Server",
    kind: "native_mcp",
    base_url: "https://api.example.com",
    auth_type: null,
    auth_config: null,
    enabled: true,
    manifest_refreshed_at: null,
    created_at: "2026-01-01T00:00:00Z",
    ...overrides,
  } as McpServerResponse;
}

describe("focus_element — automation block row (automation_blocks_write)", () => {
  it("resolves the backend's bare-uuid selector to the block's focus target and focuses it", () => {
    // Mirrors AutomationsPageInner.tsx's DataTable "Block" column exactly
    //the bare `data-agent-id` + `tabIndex={-1}` live on
    // this inner button, NOT on DataTable's own row (which carries no
    // tabIndex and so is not a valid `.focus()` target).
    const block = makeBlock({ id: "abc-123" });
    render(
      <button type="button" data-agent-id={block.id} tabIndex={-1}>
        {block.display_name}
      </button>
    );

    const row = document.querySelector('[data-agent-id="abc-123"]');
    expect(row).not.toBeNull();

    runFocus("abc-123");

    expect(document.activeElement).toBe(row);
  });
});

describe("focus_element — LLM model row (llm_models_write)", () => {
  it("resolves the backend's bare-uuid selector to the model's focus target and focuses it", () => {
    // Mirrors providers/page.tsx's Models DataTable "Identifier" column
    // exactly: the bare `data-agent-id` + `tabIndex={-1}`
    // live on this inner span, NOT on DataTable's own row.
    const model = makeModel({ id: "model-xyz" });
    render(
      <span data-agent-id={model.id} tabIndex={-1}>
        {model.model_identifier}
      </span>
    );

    const row = document.querySelector('[data-agent-id="model-xyz"]');
    expect(row).not.toBeNull();

    runFocus("model-xyz");

    expect(document.activeElement).toBe(row);
  });
});

function renderMinimalDataTable(rows: { id: string; name: string }[]) {
  return render(
    <DataTable
      aria-label="Test rows"
      columns={[{ key: "name", header: "Name", render: (r: { name: string }) => r.name }]}
      rows={rows}
      getRowId={(r) => r.id}
      rowMenu={() => [{ label: "Edit", onSelect: vi.fn() }]}
      page={1}
      pageSize={10}
      totalCount={rows.length}
      onPageChange={vi.fn()}
    />
  );
}

describe("focus_element — DataTable row (shared by mcp_servers_write / local_mcp_servers_write / every DataTable-based page)", () => {
  it("resolves a native_mcp server's row id and focuses it", () => {
    renderMinimalDataTable([{ id: "native-42", name: "Native Server" }]);

    const row = document.querySelector('[data-agent-id="native-42"]');
    expect(row).not.toBeNull();
    expect(row?.tagName).toBe("TR");
    // The fix: tabIndex={-1} is what makes an otherwise-inert <tr>
    // programmatically focusable (never Tab-reachable, since -1 is
    // excluded from the normal sequence — see DataTable.tsx's own
    // comment on this).
    expect(row).toHaveAttribute("tabindex", "-1");

    runFocus("native-42");

    expect(document.activeElement).toBe(row);
  });

  it("resolves a local server's row id (local_mcp_servers_write) via the SAME DataTable", () => {
    renderMinimalDataTable([{ id: "local-7", name: "Local Server" }]);

    const row = document.querySelector('[data-agent-id="local-7"]');
    expect(row).not.toBeNull();

    runFocus("local-7");

    expect(document.activeElement).toBe(row);
  });

  it("does not clash with the row's own prefixed kebab-trigger data-agent-id", () => {
    // Regression guard for the fix's own reasoning: RowMenu's trigger
    // keeps its prefixed id (rowMenuTriggerId) — assert both attributes
    // coexist on two different elements rather than one clobbering the
    // other.
    renderMinimalDataTable([{ id: "coexist-1", name: "Coexist Server" }]);

    expect(document.querySelector('[data-agent-id="coexist-1"]')).not.toBeNull();
    expect(document.getElementById("rowmenu-trigger-coexist-1")).not.toBeNull();
  });
});

function makeSkillFixture(
  id: string,
  overrides: Partial<BackendSchemasSkillsSkillResponse> = {}
): BackendSchemasSkillsSkillResponse {
  return {
    id,
    name: id,
    display_name: "My Skill",
    description: null,
    expects: null,
    instructions: "",
    tools: [{ id: `${id}-tool-1`, mcp_server_id: "mcp-server-1", mcp_tool: id, mutating: null }],
    models: [],
    subagent_model_updated_at: null,
    created_at: "2026-01-01T00:00:00Z",
    ...overrides,
  };
}

describe("focus_element — skill row (skills_write), against the real SkillListRow", () => {
  // SkillListRow IS the real, shipped
  // row component (used by SkillsPageInner) — render it
  // directly instead of a fabricated `<div>` shaped like the fix.
  it("resolves the real skill row rendered by SkillListRow and focuses it", () => {
    const skill = makeSkillFixture("skill-99");
    render(<SkillListRow skill={skill} selected={false} onSelect={vi.fn()} />);

    const row = document.querySelector('[data-agent-id="skill-99"]');
    expect(row).not.toBeNull();

    runFocus("skill-99");

    expect(document.activeElement).toBe(row);
  });
});

describe("focus_element — end to end on the two migrated pages", () => {
  // Both pages fetch their own list via `fetch` on mount — stub it minimally
  // so each page renders one real row, then run the SAME FocusElement shape
  // the backend actually emits (`create_persona`/`create_mcp_server`'s
  // `focus=Ref("result.id")`) against it. `vi.unstubAllGlobals()` in
  // `afterEach` reverts this block's own `fetch` stub back to the real
  // global.
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  function stubFetchOnce(list: unknown[]) {
    vi.stubGlobal(
      "fetch",
      vi.fn(() =>
        Promise.resolve(
          new Response(JSON.stringify(list), { headers: { "Content-Type": "application/json" } })
        )
      )
    );
  }

  it("focuses a persona's row on /admin/personas", async () => {
    process.env.NEXT_PUBLIC_API_URL = "http://localhost:8000";
    localStorage.setItem("collhive_token", "test-token");
    stubFetchOnce([
      {
        id: "persona-31",
        name: "Focus Persona",
        description: null,
        icon_url: null,
        models: [],
        enabled: true,
        skill_count: 0,
        automation_count: 0,
        created_at: "2026-08-31T00:00:00Z",
      },
    ]);
    render(
      <AuthWrapper>
        <PersonasPageInner />
      </AuthWrapper>
    );
    const row = await waitFor(() => {
      const el = document.querySelector('[data-agent-id="persona-31"]');
      expect(el).not.toBeNull();
      return el;
    });

    runFocus("persona-31");

    expect(document.activeElement).toBe(row);
  });

  it("focuses an MCP server's row on /admin/tools/mcp-servers", async () => {
    process.env.NEXT_PUBLIC_API_URL = "http://localhost:8000";
    localStorage.setItem("collhive_token", "test-token");
    stubFetchOnce([makeServer({ id: "mcp-31" })]);
    render(
      <AuthWrapper>
        <McpServersPageInner />
      </AuthWrapper>
    );
    const row = await waitFor(() => {
      const el = document.querySelector('[data-agent-id="mcp-31"]');
      expect(el).not.toBeNull();
      return el;
    });

    runFocus("mcp-31");

    expect(document.activeElement).toBe(row);
  });
});

describe("focus_element: retries until the target renders", () => {
  it("focuses the row once it renders after the action was already dispatched", async () => {
    // Mirrors the real bug: navigate_to's destination page mounts and fetches
    // its list in a useEffect, so the focus_element action for a
    // just-created row can arrive before that row exists in the DOM.
    const { rerender } = render(<ul />);

    runFocus("deferred-1");
    expect(document.querySelector('[data-agent-id="deferred-1"]')).toBeNull();

    act(() => {
      rerender(
        <ul>
          <li data-agent-id="deferred-1" tabIndex={-1} />
        </ul>
      );
    });

    await waitFor(() => {
      expect(document.activeElement).toBe(document.querySelector('[data-agent-id="deferred-1"]'));
    });
  });

  it("gives up after the watch timeout without throwing, and tears down its MutationObserver", () => {
    vi.useFakeTimers();
    const disconnectSpy = vi.spyOn(MutationObserver.prototype, "disconnect");
    try {
      const before = document.activeElement;

      expect(() => runFocus("never-appears")).not.toThrow();
      act(() => {
        vi.advanceTimersByTime(6000);
      });

      expect(document.activeElement).toBe(before);
      expect(disconnectSpy).toHaveBeenCalled();
    } finally {
      disconnectSpy.mockRestore();
      vi.useRealTimers();
    }
  });
});

describe("focus_element — miss stays silent (no matching selector)", () => {
  it("does not throw and does not move focus when nothing matches", () => {
    // Fake timers from the start so this test's watcher (started missing,
    // never resolving) doesn't leak a real 5s pending timeout into later
    // tests in this file — drained below instead.
    vi.useFakeTimers();
    try {
      const block = makeBlock({ id: "present-1" });
      render(
        <button type="button" data-agent-id={block.id} tabIndex={-1}>
          {block.display_name}
        </button>
      );

      const before = document.activeElement;
      expect(() => runFocus("does-not-exist")).not.toThrow();
      expect(document.activeElement).toBe(before);

      act(() => {
        vi.advanceTimersByTime(6000);
      });
      expect(document.activeElement).toBe(before);
    } finally {
      vi.useRealTimers();
    }
  });
});

describe("focus_element — a deferred match must not steal the caret", () => {
  it("leaves an actively-typed-into input alone, but still scrolls the late row into view", async () => {
    const scrollSpy = Element.prototype.scrollIntoView as ReturnType<typeof vi.fn>;
    scrollSpy.mockClear();

    const { rerender } = render(
      <div>
        <input data-testid="search" />
        <ul />
      </div>
    );

    // Dispatch the action while the row doesn't exist yet — domFocus falls
    // into its deferred MutationObserver path.
    runFocus("deferred-caret");

    const input = document.querySelector<HTMLInputElement>('[data-testid="search"]');
    expect(input).not.toBeNull();

    // The user starts typing somewhere else AFTER the action was dispatched
    // but BEFORE the target row shows up.
    act(() => {
      input?.focus();
    });
    expect(document.activeElement).toBe(input);

    // Now the row renders — the deferred match fires.
    act(() => {
      rerender(
        <div>
          <input data-testid="search" />
          <ul>
            <li data-agent-id="deferred-caret" tabIndex={-1} />
          </ul>
        </div>
      );
    });

    await waitFor(() => {
      expect(scrollSpy).toHaveBeenCalled();
    });

    // Caret stays put — the deferred focus() call must have been skipped.
    expect(document.activeElement).toBe(document.querySelector('[data-testid="search"]'));
    // But the row was still scrolled into view.
    expect(scrollSpy.mock.instances).toContain(
      document.querySelector('[data-agent-id="deferred-caret"]')
    );
  });
});
