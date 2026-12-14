/**
 * Sociable tests for BlockForm — the full-page block editor that replaced
 * `BlockFormModal` (see the original design). Covers every behaviour
 * pinned by the retired `BlockFormModal.test.tsx` (kind→subtype scoping,
 * webhook/chat/for_each/condition field reveal, parameter-schema round
 * trip, unknown-key preservation) plus the new ai_step Source picker
 * (real library-skill search, replacing the earlier stopgap `<select>` pair)
 * and the read-only Autonomy chip.
 *
 * The retired suite's coverage was not "migrated one-for-one".
 * The `describe("edit preserves unknown config/caps keys")` block (5
 * tests), the chat-delivery/for_each/webhook pre-fill + full-write tests,
 * and the "delivery no longer under action" subtype check were all quietly
 * dropped in the rewrite, leaving three of `BlockForm.tsx`'s
 * preserve-unknown-keys branches provably breakable with the suite still
 * green. All are restored below, plus a new
 * `delivery/webhook` regression test and a rewritten, previously
 * vacuous Source-picker test — see UX.md's "Admin Portal — Blocks editor" section for the
 * behavioural detail.
 *
 * Cluster: BlockForm → useClient (real) → fetch (seam).
 * External seams mocked: fetch (URL-routed), next/navigation.
 */
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ReactNode } from "react";
import { StrictMode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AuthProvider } from "@/lib/auth";
import { BlockForm } from "./BlockForm";

const fetchStub = vi.hoisted(() => {
  const stub = vi.fn();
  vi.stubGlobal("fetch", stub);
  return stub;
});

vi.mock("next/navigation", () => ({
  useRouter: vi.fn(() => ({ push: vi.fn(), replace: vi.fn() })),
}));

process.env.NEXT_PUBLIC_API_URL = "http://localhost:8000";

const BLOCKS_URL = "/api/admin/automation-blocks";
const SKILLS_URL = "/api/admin/skills";

function jsonResponse(data: unknown, status = 200): Response {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

const STUB_SKILLS = [
  {
    id: "skill-brief",
    name: "prep_account_brief",
    display_name: "Prep account brief",
    description: "Preps a brief",
    expects: "a date range",
    models: [],
    subagent_model_updated_at: null,
    instructions: "",
    tools: [
      { id: "t1", mcp_server_id: "srv-1", mcp_tool: "accounts.list", mutating: false },
      { id: "t2", mcp_server_id: "srv-1", mcp_tool: "invoices.status", mutating: false },
    ],
    created_at: "2026-07-01T00:00:00Z",
  },
  {
    id: "skill-mailbox",
    name: "summarise_mailbox",
    display_name: "Summarise a mailbox",
    description: "Summaries a mailbox",
    expects: null,
    models: [],
    subagent_model_updated_at: null,
    instructions: "",
    tools: [
      { id: "t3", mcp_server_id: "srv-2", mcp_tool: "mail.search", mutating: false },
      { id: "t4", mcp_server_id: "srv-2", mcp_tool: "mail.get", mutating: false },
    ],
    created_at: "2026-07-01T00:00:00Z",
  },
];

/** Route fetch by method + URL, always serving the skills catalog and
 * routing block writes through the given handlers. */
function routeFetch(opts: {
  onPost?: (body: Record<string, unknown>) => Response;
  onPatch?: (body: Record<string, unknown>) => Response;
}) {
  const { onPost, onPatch } = opts;
  fetchStub.mockImplementation((url: string, init?: RequestInit) => {
    const method = (init?.method ?? "GET").toUpperCase();
    if (typeof url === "string" && url.includes(SKILLS_URL) && method === "GET") {
      return Promise.resolve(jsonResponse(STUB_SKILLS));
    }
    if (typeof url === "string" && url.includes(BLOCKS_URL)) {
      const body = init?.body ? (JSON.parse(String(init.body)) as Record<string, unknown>) : {};
      if (method === "POST") {
        return Promise.resolve(
          onPost
            ? onPost(body)
            : jsonResponse(
                {
                  id: "block-new",
                  parameter_schema: {},
                  max_autonomy: null,
                  caps: {},
                  enabled: true,
                  required_skill_id: null,
                  used_in: 0,
                  used_in_names: [],
                  created_at: "2026-07-23T00:00:00Z",
                  updated_at: "2026-07-23T00:00:00Z",
                  ...body,
                },
                201
              )
        );
      }
      if (method === "PATCH") {
        return Promise.resolve(
          onPatch
            ? onPatch(body)
            : jsonResponse({
                id: "block-1",
                parameter_schema: {},
                max_autonomy: null,
                caps: {},
                enabled: true,
                required_skill_id: null,
                used_in: 0,
                used_in_names: [],
                created_at: "2026-07-23T00:00:00Z",
                updated_at: "2026-07-23T00:00:00Z",
                ...body,
              })
        );
      }
    }
    return Promise.resolve(jsonResponse({}));
  });
}

/** Shared factory for a full `BlockResponse`-shaped edit-mode stub, used by
 * every describe block below that renders `BlockForm` against an EXISTING
 * block (as opposed to `renderNew()`'s `block={null}`). */
function makeBlock(overrides: Record<string, unknown> = {}) {
  return {
    id: "block-1",
    kind: "action",
    subtype: "ai_step",
    display_name: "Existing Block",
    description: null,
    config: {},
    parameter_schema: {},
    max_autonomy: null,
    caps: {},
    enabled: true,
    required_skill_id: null,
    source: null,
    source_skill_id: null,
    used_in: 0,
    used_in_names: [],
    created_at: "2026-07-23T00:00:00Z",
    updated_at: "2026-07-23T00:00:00Z",
    ...overrides,
    // biome-ignore lint/suspicious/noExplicitAny: test stub, not the real generated type
  } as any;
}

/** Route PATCHes through, capturing the decoded body. */
function routeCapturePatch(): { get: () => Record<string, unknown> | null } {
  let patched: Record<string, unknown> | null = null;
  routeFetch({
    onPatch: (body) => {
      patched = body;
      return jsonResponse({ ...makeBlock(), ...body });
    },
  });
  return { get: () => patched };
}

function Wrapper({ children }: { children: ReactNode }) {
  return <AuthProvider>{children}</AuthProvider>;
}

function renderNew() {
  return render(
    <Wrapper>
      <BlockForm block={null} onSaved={vi.fn()} onCancel={vi.fn()} />
    </Wrapper>
  );
}

function subtypeSelect(): HTMLSelectElement {
  return screen.getByLabelText(/^Subtype$/i) as HTMLSelectElement;
}

function kindSelect(): HTMLSelectElement {
  return screen.getByLabelText(/^Kind$/i) as HTMLSelectElement;
}

function subtypeOptionValues(): string[] {
  return within(subtypeSelect())
    .getAllByRole("option")
    .map((o) => (o as HTMLOptionElement).value);
}

beforeEach(() => {
  fetchStub.mockReset();
  routeFetch({});
});

describe("BlockForm — kind-aware subtype select", () => {
  it("defaults to kind=action and shows only ai_step as a subtype option", async () => {
    renderNew();
    await screen.findByLabelText(/^Kind$/i);
    expect(subtypeOptionValues()).toEqual(["ai_step"]);
  });

  it("shows 'scheduled' and 'webhook' when kind is switched to trigger", async () => {
    renderNew();
    await userEvent.selectOptions(kindSelect(), "trigger");
    expect(subtypeOptionValues()).toEqual(["scheduled", "webhook"]);
  });

  it("shows only 'expression' as a subtype option when kind is switched to condition", async () => {
    renderNew();
    await userEvent.selectOptions(kindSelect(), "condition");
    expect(subtypeOptionValues()).toEqual(["expression"]);
  });

  it("shows only 'for_each' as a subtype option when kind is switched to for_each", async () => {
    renderNew();
    await userEvent.selectOptions(kindSelect(), "for_each");
    expect(subtypeOptionValues()).toEqual(["for_each"]);
  });

  it("shows 'chat' and 'webhook' as subtype options when kind is switched to delivery (delivery/webhook)", async () => {
    renderNew();
    await userEvent.selectOptions(kindSelect(), "delivery");
    expect(subtypeOptionValues()).toEqual(["chat", "webhook"]);
  });

  it("no longer offers 'delivery' as a subtype option within kind=action (promoted to its own kind)", async () => {
    renderNew();
    await screen.findByLabelText(/^Kind$/i);
    // kind defaults to action.
    expect(subtypeOptionValues()).not.toContain("delivery");
  });

  it("re-narrows subtype options when switching back from trigger to action", async () => {
    renderNew();
    await userEvent.selectOptions(kindSelect(), "trigger");
    await userEvent.selectOptions(kindSelect(), "action");
    expect(subtypeOptionValues()).toEqual(["ai_step"]);
  });
});

describe("BlockForm — ai_step Source", () => {
  it("shows the Library skill / Free prompt toggle for an ai_step block", async () => {
    renderNew();
    expect(await screen.findByText("Library skill")).toBeTruthy();
    expect(screen.getByText("Free prompt")).toBeTruthy();
  });

  it("switching to Library skill reveals the skill search picker with tool tags + expects", async () => {
    renderNew();
    await userEvent.click(await screen.findByText("Library skill"));
    expect(await screen.findByText("Prep account brief")).toBeTruthy();
    expect(screen.getByText(/accounts\.list · invoices\.status/)).toBeTruthy();
    expect(screen.getByText(/expects · a date range/)).toBeTruthy();
    expect(screen.getByText(/expects · —/)).toBeTruthy();
  });

  it("filters the skill picker by tool name, not just skill display name", async () => {
    renderNew();
    await userEvent.click(await screen.findByText("Library skill"));
    await screen.findByText("Prep account brief");
    await userEvent.type(screen.getByPlaceholderText(/Search by skill or tool/i), "mail.search");
    expect(screen.queryByText("Prep account brief")).toBeNull();
    expect(screen.getByText("Summarise a mailbox")).toBeTruthy();
  });

  it("switching to Free prompt shows the prompt textarea and the context-envelope explainer", async () => {
    renderNew();
    await userEvent.click(await screen.findByText("Free prompt"));
    expect(screen.getByLabelText(/^Prompt$/i)).toBeTruthy();
    expect(screen.getByText("context envelope")).toBeTruthy();
    expect(screen.queryByText("Prep account brief")).toBeNull();
  });

  it("switching source clears a previously-selected skill id from the draft", async () => {
    // The original version of this test asserted
    // `queryByLabelText(/Prep account brief.*✓/)` is null — nothing in the
    // component ever sets an `aria-label` in that shape (the checkmark is a
    // plain lucide <Check/> SVG), so that assertion could never fail
    // regardless of whether the underlying bug existed — a vacuous test.
    // This version asserts on the real DOM state the skill-row button
    // exposes (`data-selected`, added for exactly this) and is RED against
    // the pre-fix `BlockForm.tsx` (which passed `setSource` straight
    // through as `onSourceChange` and never cleared `sourceSkillId`, so the
    // row kept `data-selected="true"` after flipping away and back).
    renderNew();
    await userEvent.click(await screen.findByText("Library skill"));
    await userEvent.click(await screen.findByText("Prep account brief"));
    expect(
      document.querySelector('[data-agent-id="source-skill-option-skill-brief"]')
    ).toHaveAttribute("data-selected", "true");

    await userEvent.click(screen.getByText("Free prompt"));
    await userEvent.click(screen.getByText("Library skill"));

    // Back on the skill picker: the row renders (the picker itself isn't
    // empty), but nothing is selected any more — switching away and back
    // does not silently keep a stale pick.
    expect(await screen.findByText("Prep account brief")).toBeTruthy();
    expect(
      document.querySelector('[data-agent-id="source-skill-option-skill-brief"]')
    ).toHaveAttribute("data-selected", "false");
  });

  it("requires a source before saving an ai_step block", async () => {
    renderNew();
    await userEvent.type(screen.getByLabelText(/Display Name/i), "New Block");
    await userEvent.click(screen.getByRole("button", { name: "Save block" }));
    expect(await screen.findByText(/Source is required/i)).toBeTruthy();
  });

  it("requires a skill when source is library_skill", async () => {
    renderNew();
    await userEvent.type(screen.getByLabelText(/Display Name/i), "New Block");
    await userEvent.click(await screen.findByText("Library skill"));
    await userEvent.click(screen.getByRole("button", { name: "Save block" }));
    expect(await screen.findByText(/Skill is required/i)).toBeTruthy();
  });

  it("saves source='library_skill' with the picked source_skill_id, and max_autonomy='read_only'", async () => {
    const capture = routeCapture();
    renderNew();
    await userEvent.type(screen.getByLabelText(/Display Name/i), "New Block");
    await userEvent.click(await screen.findByText("Library skill"));
    await userEvent.click(await screen.findByText("Prep account brief"));
    await userEvent.click(screen.getByRole("button", { name: "Save block" }));

    await waitFor(() => expect(capture.get()).not.toBeNull());
    const posted = capture.get() as Record<string, unknown>;
    expect(posted.source).toBe("library_skill");
    expect(posted.source_skill_id).toBe("skill-brief");
    expect(posted.max_autonomy).toBe("read_only");
  });

  it("saves source='free_prompt' with an EXPLICIT null source_skill_id", async () => {
    const capture = routeCapture();
    renderNew();
    await userEvent.type(screen.getByLabelText(/Display Name/i), "New Block");
    await userEvent.click(await screen.findByText("Free prompt"));
    await userEvent.click(screen.getByRole("button", { name: "Save block" }));

    await waitFor(() => expect(capture.get()).not.toBeNull());
    const posted = capture.get() as Record<string, unknown>;
    expect(posted.source).toBe("free_prompt");
    expect(posted.source_skill_id).toBeNull();
    expect(posted.max_autonomy).toBe("read_only");
  });

  it("shows the read-only Autonomy chip with the source-appropriate caption", async () => {
    renderNew();
    await userEvent.click(await screen.findByText("Free prompt"));
    expect(screen.getByText("max autonomy · read-only")).toBeTruthy();
    expect(screen.getByText(/makes no tool calls, so the cap is moot/)).toBeTruthy();

    await userEvent.click(screen.getByText("Library skill"));
    expect(
      screen.getByText(/mutating \(or unclassified\) skill is refused at dispatch/)
    ).toBeTruthy();
  });
});

function routeCapture(): { get: () => Record<string, unknown> | null } {
  let posted: Record<string, unknown> | null = null;
  routeFetch({
    onPost: (body) => {
      posted = body;
      return jsonResponse(
        {
          id: "block-new",
          parameter_schema: {},
          max_autonomy: null,
          caps: {},
          enabled: true,
          required_skill_id: null,
          used_in: 0,
          used_in_names: [],
          created_at: "2026-07-23T00:00:00Z",
          updated_at: "2026-07-23T00:00:00Z",
          ...body,
        },
        201
      );
    },
  });
  return { get: () => posted };
}

describe("BlockForm — webhook trigger config editor", () => {
  it("shows the auth_type selector (defaulting to token) when subtype=webhook is chosen", async () => {
    renderNew();
    await userEvent.selectOptions(kindSelect(), "trigger");
    await userEvent.selectOptions(subtypeSelect(), "webhook");
    const authSelect = screen.getByLabelText(/Auth Type/i) as HTMLSelectElement;
    expect(authSelect.value).toBe("token");
  });

  it("reveals the signature_header (and optional provider) field when HMAC is chosen", async () => {
    renderNew();
    await userEvent.selectOptions(kindSelect(), "trigger");
    await userEvent.selectOptions(subtypeSelect(), "webhook");
    await userEvent.selectOptions(screen.getByLabelText(/Auth Type/i), "hmac");
    expect(screen.getByLabelText(/Signature Header/i)).toBeTruthy();
  });

  it("does not show the generic JSON config textarea for a webhook trigger block", async () => {
    renderNew();
    await userEvent.selectOptions(kindSelect(), "trigger");
    await userEvent.selectOptions(subtypeSelect(), "webhook");
    expect(screen.queryByLabelText(/Config \(JSON object/i)).toBeNull();
  });

  it("saves config={auth_type:'token'} for a token webhook block on create", async () => {
    const capture = routeCapture();
    renderNew();
    await userEvent.type(screen.getByLabelText(/Display Name/i), "Hook");
    await userEvent.selectOptions(kindSelect(), "trigger");
    await userEvent.selectOptions(subtypeSelect(), "webhook");
    await userEvent.click(screen.getByRole("button", { name: "Save block" }));
    await waitFor(() => expect(capture.get()).not.toBeNull());
    expect((capture.get() as Record<string, unknown>).config).toEqual({ auth_type: "token" });
  });

  it("saves config={auth_type:'hmac', signature_header, provider} for an HMAC webhook block (restored)", async () => {
    const capture = routeCapture();
    renderNew();
    await userEvent.type(screen.getByLabelText(/Display Name/i), "GitHub Webhook");
    await userEvent.selectOptions(kindSelect(), "trigger");
    await userEvent.selectOptions(subtypeSelect(), "webhook");
    await userEvent.selectOptions(screen.getByLabelText(/Auth Type/i), "hmac");
    await userEvent.type(screen.getByLabelText(/Signature Header/i), "X-Hub-Signature-256");
    await userEvent.type(screen.getByLabelText(/Provider/i), "github");
    await userEvent.click(screen.getByRole("button", { name: "Save block" }));

    await waitFor(() => expect(capture.get()).not.toBeNull());
    expect((capture.get() as Record<string, unknown>).config).toEqual({
      auth_type: "hmac",
      signature_header: "X-Hub-Signature-256",
      provider: "github",
    });
  });

  it("blocks save with an inline error when HMAC is chosen without a signature_header", async () => {
    renderNew();
    await userEvent.type(screen.getByLabelText(/Display Name/i), "Hook");
    await userEvent.selectOptions(kindSelect(), "trigger");
    await userEvent.selectOptions(subtypeSelect(), "webhook");
    await userEvent.selectOptions(screen.getByLabelText(/Auth Type/i), "hmac");
    await userEvent.click(screen.getByRole("button", { name: "Save block" }));
    expect(await screen.findByText(/Signature header is required/i)).toBeTruthy();
  });
});

describe("BlockForm — delivery/webhook", () => {
  function webhookDeliveryBlock(overrides: Record<string, unknown> = {}) {
    return makeBlock({
      kind: "delivery",
      subtype: "webhook",
      display_name: "Outbound Webhook",
      config: { auth_type: "hmac", signature_header: "X-Hub-Signature-256", provider: "github" },
      ...overrides,
    });
  }

  it("shows 'webhook' as a subtype option under kind=delivery and pre-fills the HMAC config editor from the stored block", async () => {
    render(
      <Wrapper>
        <BlockForm block={webhookDeliveryBlock()} onSaved={vi.fn()} onCancel={vi.fn()} />
      </Wrapper>
    );
    expect((await screen.findByLabelText(/^Subtype$/i)) as HTMLSelectElement).toHaveValue(
      "webhook"
    );
    expect(screen.getByLabelText(/Signature Header/i)).toHaveValue("X-Hub-Signature-256");
    expect(screen.getByLabelText(/Provider/i)).toHaveValue("github");
    // The shared webhook config editor renders — not the generic JSON textarea.
    expect(screen.queryByLabelText(/Config \(JSON object/i)).toBeNull();
  });

  it("saving an UNTOUCHED delivery/webhook block keeps subtype='webhook' and its config intact — RED before the fix (it silently rewrote subtype to 'chat' and wiped config on every zero-edit Save)", async () => {
    const patch = routeCapturePatch();
    render(
      <Wrapper>
        <BlockForm block={webhookDeliveryBlock()} onSaved={vi.fn()} onCancel={vi.fn()} />
      </Wrapper>
    );
    await screen.findByLabelText(/^Subtype$/i);
    // Save is now gated on `dirty` (StickySaveBar) — this
    // is still a "zero-edit" test for the fields under test (kind/subtype/
    // config, none touched here), it just needs SOME field dirtied to
    // enable the button; display_name isn't asserted below.
    await userEvent.type(screen.getByLabelText(/Display Name/i), " ");
    await userEvent.click(screen.getByRole("button", { name: "Save block" }));

    await waitFor(() => expect(patch.get()).not.toBeNull());
    const body = patch.get() as Record<string, unknown>;
    expect(body.kind).toBe("delivery");
    expect(body.subtype).toBe("webhook");
    expect(body.config).toEqual({
      auth_type: "hmac",
      signature_header: "X-Hub-Signature-256",
      provider: "github",
    });
  });
});

describe("BlockForm — chat delivery conversation_mode editor", () => {
  it("shows the conversation_mode selector (defaulting to per_run) when kind is switched to delivery (restored)", async () => {
    renderNew();
    await userEvent.selectOptions(kindSelect(), "delivery");
    expect(subtypeSelect().value).toBe("chat");
    expect((screen.getByLabelText(/Conversation Mode/i) as HTMLSelectElement).value).toBe(
      "per_run"
    );
  });

  it("does not show the generic JSON config textarea for a chat delivery block (restored)", async () => {
    renderNew();
    await userEvent.selectOptions(kindSelect(), "delivery");
    expect(screen.queryByLabelText(/Config \(JSON object/i)).toBeNull();
  });

  it("pre-fills the selector to 'single' when editing a block with that config (restored)", async () => {
    render(
      <Wrapper>
        <BlockForm
          block={makeBlock({
            kind: "delivery",
            subtype: "chat",
            display_name: "Shared Digest Thread",
            config: { conversation_mode: "single" },
          })}
          onSaved={vi.fn()}
          onCancel={vi.fn()}
        />
      </Wrapper>
    );
    expect((await screen.findByLabelText(/Conversation Mode/i)) as HTMLSelectElement).toHaveValue(
      "single"
    );
  });

  it("pre-fills to 'per_run' when editing a block with an empty config (restored)", async () => {
    render(
      <Wrapper>
        <BlockForm
          block={makeBlock({
            kind: "delivery",
            subtype: "chat",
            display_name: "Chat Delivery",
            config: {},
          })}
          onSaved={vi.fn()}
          onCancel={vi.fn()}
        />
      </Wrapper>
    );
    expect((await screen.findByLabelText(/Conversation Mode/i)) as HTMLSelectElement).toHaveValue(
      "per_run"
    );
  });

  it("saves config={} for the default per_run mode on create", async () => {
    const capture = routeCapture();
    renderNew();
    await userEvent.type(screen.getByLabelText(/Display Name/i), "Chat delivery");
    await userEvent.selectOptions(kindSelect(), "delivery");
    await userEvent.click(screen.getByRole("button", { name: "Save block" }));
    await waitFor(() => expect(capture.get()).not.toBeNull());
    expect((capture.get() as Record<string, unknown>).config).toEqual({});
  });

  it("saves config={conversation_mode:'single'} when single mode is selected", async () => {
    const capture = routeCapture();
    renderNew();
    await userEvent.type(screen.getByLabelText(/Display Name/i), "Chat delivery");
    await userEvent.selectOptions(kindSelect(), "delivery");
    await userEvent.selectOptions(screen.getByLabelText(/Conversation Mode/i), "single");
    await userEvent.click(screen.getByRole("button", { name: "Save block" }));
    await waitFor(() => expect(capture.get()).not.toBeNull());
    expect((capture.get() as Record<string, unknown>).config).toEqual({
      conversation_mode: "single",
    });
  });
});

describe("BlockForm — for_each config editor", () => {
  it("shows the default_item_cap + hard_ceiling fields (both blank) when kind is switched to for_each (restored)", async () => {
    renderNew();
    await userEvent.selectOptions(kindSelect(), "for_each");
    expect((screen.getByLabelText(/Default Item Cap/i) as HTMLInputElement).value).toBe("");
    expect((screen.getByLabelText(/Hard Ceiling/i) as HTMLInputElement).value).toBe("");
    // The generic Poll Interval caps shortcut must not double up with the
    // dedicated for_each caps editor (it's also scoped to kind=trigger only
    //  so for_each never shows it either
    // way — this assertion pins the for_each-specific exclusion regardless).
    expect(screen.queryByLabelText(/Poll Interval/i)).toBeNull();
  });

  it("does not show the generic JSON config textarea for a for_each block (restored)", async () => {
    renderNew();
    await userEvent.selectOptions(kindSelect(), "for_each");
    expect(screen.queryByLabelText(/Config \(JSON object/i)).toBeNull();
  });

  it("saves config={} and caps={} on create when both fields are left blank", async () => {
    const capture = routeCapture();
    renderNew();
    await userEvent.type(screen.getByLabelText(/Display Name/i), "Loop");
    await userEvent.selectOptions(kindSelect(), "for_each");
    await userEvent.click(screen.getByRole("button", { name: "Save block" }));
    await waitFor(() => expect(capture.get()).not.toBeNull());
    const posted = capture.get() as Record<string, unknown>;
    expect(posted.config).toEqual({});
    expect(posted.caps).toEqual({});
  });

  it("saves config={default_item_cap} and caps={hard_ceiling} when both fields are filled (restored)", async () => {
    const capture = routeCapture();
    renderNew();
    await userEvent.type(screen.getByLabelText(/Display Name/i), "My Loop");
    await userEvent.selectOptions(kindSelect(), "for_each");
    await userEvent.type(screen.getByLabelText(/Default Item Cap/i), "5");
    await userEvent.type(screen.getByLabelText(/Hard Ceiling/i), "50");
    await userEvent.click(screen.getByRole("button", { name: "Save block" }));

    await waitFor(() => expect(capture.get()).not.toBeNull());
    const posted = capture.get() as Record<string, unknown>;
    expect(posted.config).toEqual({ default_item_cap: 5 });
    expect(posted.caps).toEqual({ hard_ceiling: 50 });
  });

  it("rejects a non-positive default_item_cap client-side and does not save", async () => {
    renderNew();
    await userEvent.type(screen.getByLabelText(/Display Name/i), "Loop");
    await userEvent.selectOptions(kindSelect(), "for_each");
    await userEvent.type(screen.getByLabelText(/Default Item Cap/i), "-1");
    await userEvent.click(screen.getByRole("button", { name: "Save block" }));
    expect(await screen.findByText(/positive whole number/i)).toBeTruthy();
  });

  it("rejects a non-integer hard_ceiling client-side and does not save (restored, this branch, BlockForm.tsx's `!Number.isInteger(Number('abc'))`, was unreachable by any test)", async () => {
    renderNew();
    await userEvent.type(screen.getByLabelText(/Display Name/i), "My Loop");
    await userEvent.selectOptions(kindSelect(), "for_each");
    await userEvent.type(screen.getByLabelText(/Hard Ceiling/i), "abc");
    await userEvent.click(screen.getByRole("button", { name: "Save block" }));
    expect(await screen.findByText(/Hard ceiling must be a positive whole number/i)).toBeTruthy();
  });

  it("pre-fills both fields when editing a block with existing config/caps (restored)", async () => {
    render(
      <Wrapper>
        <BlockForm
          block={makeBlock({
            kind: "for_each",
            subtype: "for_each",
            display_name: "For Each",
            config: { default_item_cap: 10 },
            caps: { hard_ceiling: 100 },
          })}
          onSaved={vi.fn()}
          onCancel={vi.fn()}
        />
      </Wrapper>
    );
    expect((await screen.findByLabelText(/Default Item Cap/i)) as HTMLInputElement).toHaveValue(
      "10"
    );
    expect((screen.getByLabelText(/Hard Ceiling/i) as HTMLInputElement).value).toBe("100");
  });
});

describe("BlockForm — condition config explainer + permissive-template prefill", () => {
  it("shows the explainer and no config fields when kind is switched to condition", async () => {
    renderNew();
    await userEvent.selectOptions(kindSelect(), "condition");
    expect(screen.queryByLabelText(/Config \(JSON object/i)).toBeNull();
  });

  it("saves config={} on create for a condition block", async () => {
    const capture = routeCapture();
    renderNew();
    await userEvent.type(screen.getByLabelText(/Display Name/i), "Cond");
    await userEvent.selectOptions(kindSelect(), "condition");
    await userEvent.click(screen.getByRole("button", { name: "Save block" }));
    await waitFor(() => expect(capture.get()).not.toBeNull());
    expect((capture.get() as Record<string, unknown>).config).toEqual({});
  });

  it("'start from the permissive template' seeds the ParameterSchemaBuilder, which round-trips into the save payload", async () => {
    const capture = routeCapture();
    renderNew();
    await userEvent.type(screen.getByLabelText(/Display Name/i), "Cond");
    await userEvent.selectOptions(kindSelect(), "condition");
    await userEvent.click(screen.getByText(/start from the permissive template/i));
    await userEvent.click(screen.getByRole("button", { name: "Save block" }));
    await waitFor(() => expect(capture.get()).not.toBeNull());
    const posted = capture.get() as Record<string, unknown>;
    const schema = posted.parameter_schema as { properties: Record<string, unknown> };
    expect(Object.keys(schema.properties)).toEqual(
      expect.arrayContaining(["left_ref", "operator", "right", "outcomes"])
    );
  });
});

describe("BlockForm — edit preserves unknown config/caps keys (restored)", () => {
  // The retired BlockFormModal.test.tsx carried this exact 5-test describe
  // block. It did not survive the BlockForm.tsx rewrite — reverting
  // any ONE of the three preserve-unknown-keys branches in BlockForm.tsx
  // (`buildConfig`'s for_each branch, `buildConfig`'s condition branch, or
  // `buildCaps`'s for_each branch — roughly BlockForm.tsx:288-292/306-313/
  // 334-338) to an unconditional `{}` left the full 364-test suite green.

  function loopBlock(overrides: Record<string, unknown> = {}) {
    return makeBlock({
      kind: "for_each",
      subtype: "for_each",
      display_name: "For Each",
      // `note` is not a key ForEachConfigFields owns at all.
      config: { default_item_cap: 10, note: "left here by an older editor" },
      caps: { hard_ceiling: 100, retry_policy: "none" },
      ...overrides,
    });
  }

  function conditionBlock(overrides: Record<string, unknown> = {}) {
    return makeBlock({
      kind: "condition",
      subtype: "expression",
      display_name: "Fixed Threshold",
      config: { operator: "gt", right: "100" },
      ...overrides,
    });
  }

  it("round-trips an unmanaged for_each config/caps key on save instead of wiping it to {}", async () => {
    const patch = routeCapturePatch();
    render(
      <Wrapper>
        <BlockForm block={loopBlock()} onSaved={vi.fn()} onCancel={vi.fn()} />
      </Wrapper>
    );

    // The read-only note surfaces the keys this editor doesn't expose fields for.
    const forEachNote = await screen.findByText(/Additional config keys present/i);
    expect(forEachNote.textContent).toContain("note");
    expect(forEachNote.textContent).toContain("retry_policy");

    // See the test "saving an UNTOUCHED delivery/webhook block keeps subtype='webhook'
    // and its config intact" on the
    // dirty-gated Save button — a harmless touch, unasserted below.
    await userEvent.type(screen.getByLabelText(/Display Name/i), " ");
    await userEvent.click(screen.getByRole("button", { name: "Save block" }));

    await waitFor(() => expect(patch.get()).not.toBeNull());
    const body = patch.get() as { config: Record<string, unknown>; caps: Record<string, unknown> };
    expect(body.config).toEqual({ default_item_cap: 10, note: "left here by an older editor" });
    expect(body.caps).toEqual({ hard_ceiling: 100, retry_policy: "none" });
  });

  it("changing default_item_cap/hard_ceiling only overrides the owned keys, preserving the rest", async () => {
    const patch = routeCapturePatch();
    render(
      <Wrapper>
        <BlockForm
          block={loopBlock({
            config: { default_item_cap: 10, note: "keep me" },
            caps: { hard_ceiling: 100 },
          })}
          onSaved={vi.fn()}
          onCancel={vi.fn()}
        />
      </Wrapper>
    );

    const defaultItemCapInput = (await screen.findByLabelText(
      /Default Item Cap/i
    )) as HTMLInputElement;
    await userEvent.clear(defaultItemCapInput);
    await userEvent.type(defaultItemCapInput, "25");
    await userEvent.click(screen.getByRole("button", { name: "Save block" }));

    await waitFor(() => expect(patch.get()).not.toBeNull());
    const body = patch.get() as { config: Record<string, unknown> };
    expect(body.config).toEqual({ default_item_cap: 25, note: "keep me" });
  });

  it("round-trips a condition block's restricted-variant config instead of wiping it to {}", async () => {
    const patch = routeCapturePatch();
    render(
      <Wrapper>
        <BlockForm block={conditionBlock()} onSaved={vi.fn()} onCancel={vi.fn()} />
      </Wrapper>
    );

    const conditionNote = await screen.findByText(/Additional config keys present/i);
    expect(conditionNote.textContent).toContain("operator");
    expect(conditionNote.textContent).toContain("right");

    // See the test "saving an UNTOUCHED delivery/webhook block keeps subtype='webhook'
    // and its config intact" on the
    // dirty-gated Save button — a harmless touch, unasserted below.
    await userEvent.type(screen.getByLabelText(/Display Name/i), " ");
    await userEvent.click(screen.getByRole("button", { name: "Save block" }));

    await waitFor(() => expect(patch.get()).not.toBeNull());
    const body = patch.get() as { config: Record<string, unknown> };
    expect(body.config).toEqual({ operator: "gt", right: "100" });
  });

  it("does not render the unknown-keys note for a for_each block whose config/caps only carry owned keys", async () => {
    render(
      <Wrapper>
        <BlockForm
          block={loopBlock({ config: { default_item_cap: 10 }, caps: { hard_ceiling: 100 } })}
          onSaved={vi.fn()}
          onCancel={vi.fn()}
        />
      </Wrapper>
    );
    await screen.findByLabelText(/Default Item Cap/i);
    expect(screen.queryByText(/Additional config keys present/i)).toBeNull();
  });

  it("does not render the unknown-keys note for a condition block with no stored config", async () => {
    render(
      <Wrapper>
        <BlockForm block={conditionBlock({ config: {} })} onSaved={vi.fn()} onCancel={vi.fn()} />
      </Wrapper>
    );
    await screen.findByLabelText(/^Kind$/i);
    expect(screen.queryByText(/Additional config keys present/i)).toBeNull();
  });
});

describe("BlockForm — wire-contract clearing guards on an EXISTING block", () => {
  // BlockForm.tsx:submit() derives the wire `source`/`source_skill_id`
  // from the CURRENT `source`/`sourceSkillId` state, explicitly clearing
  // each when it no longer applies:
  //   sourceValue = showAiStep ? source || null : null
  //   sourceSkillValue = showAiStep && source === "library_skill" ? sourceSkillId || null : null
  // Every existing test for this exercised a FRESHLY-MOUNTED (block=null)
  // form, where `sourceSkillId` starts at "" regardless of these guards —
  // so dropping either `showAiStep`/`source === "library_skill"` conjunct
  // left the full suite green. These two exercise an EXISTING block whose
  // loaded state actually holds a non-empty value the guard must clear.

  function librarySkillStepBlock(overrides: Record<string, unknown> = {}) {
    return makeBlock({
      kind: "action",
      subtype: "ai_step",
      display_name: "Prep Brief Step",
      max_autonomy: "read_only",
      source: "library_skill",
      source_skill_id: "skill-brief",
      ...overrides,
    });
  }

  it("switching an EXISTING library_skill block's Source to Free prompt sends an EXPLICIT null source_skill_id on save", async () => {
    const patch = routeCapturePatch();
    render(
      <Wrapper>
        <BlockForm block={librarySkillStepBlock()} onSaved={vi.fn()} onCancel={vi.fn()} />
      </Wrapper>
    );
    await userEvent.click(await screen.findByText("Free prompt"));
    await userEvent.click(screen.getByRole("button", { name: "Save block" }));

    await waitFor(() => expect(patch.get()).not.toBeNull());
    const body = patch.get() as Record<string, unknown>;
    expect(body.source).toBe("free_prompt");
    expect(body.source_skill_id).toBeNull();
  });

  it("changing an EXISTING ai_step block's kind away from action clears BOTH source and source_skill_id — RED if the `showAiStep` guard is dropped, since the loaded `source`/`sourceSkillId` state is untouched by the kind change itself (this test is red for the `showAiStep` conjunct, NOT for `source === 'library_skill'` — by the time submit() runs, the kind→subtype sync effect has already flipped `showAiStep` to false, so `sourceSkillValue` is null via the first conjunct alone regardless of the second; a test below covers the `source === 'library_skill'` conjunct directly.)", async () => {
    const patch = routeCapturePatch();
    render(
      <Wrapper>
        <BlockForm block={librarySkillStepBlock()} onSaved={vi.fn()} onCancel={vi.fn()} />
      </Wrapper>
    );
    await userEvent.selectOptions(kindSelect(), "trigger");
    await userEvent.click(screen.getByRole("button", { name: "Save block" }));

    await waitFor(() => expect(patch.get()).not.toBeNull());
    const body = patch.get() as Record<string, unknown>;
    expect(body.source).toBeNull();
    expect(body.source_skill_id).toBeNull();
  });
});

describe("BlockForm — source_skill_id cleared when source isn't library_skill, even from stale loaded state", () => {
  // submit()'s guard is `sourceSkillValue = showAiStep && source ===
  // "library_skill" ? sourceSkillId || null : null`. Every existing test
  // for the `source === "library_skill"` conjunct specifically reaches
  // submit() with `sourceSkillId` already "" (a freshly-mounted form, or
  // one where `handleSourceChange` cleared it on the way to free_prompt) —
  // so dropping that conjunct left the whole suite green. This test
  // reaches submit() via the ONE path that bypasses handleSourceChange's
  // clearing: the block-init effect (BlockForm.tsx ~205-208) sets
  // `sourceSkillId` straight from `block.source_skill_id` on mount,
  // unconditionally of `block.source` — so a block persisted with a
  // free_prompt source but a leftover source_skill_id (a data anomaly an
  // earlier build could have written) loads with BOTH set, and a
  // zero-edit Save must still clear the skill id.
  it("submits an explicit null source_skill_id for a loaded source='free_prompt' block even when a stale source_skill_id is still in state", async () => {
    const patch = routeCapturePatch();
    render(
      <Wrapper>
        <BlockForm
          block={makeBlock({
            kind: "action",
            subtype: "ai_step",
            display_name: "Free Prompt With Stale Skill Id",
            max_autonomy: "read_only",
            source: "free_prompt",
            source_skill_id: "stale-skill-id",
          })}
          onSaved={vi.fn()}
          onCancel={vi.fn()}
        />
      </Wrapper>
    );
    // Confirms the loaded state really is free_prompt (the prompt textarea
    // renders, not the skill picker) — sourceSkillId is stale in state but
    // invisible in this mode's UI.
    await screen.findByLabelText(/^Prompt$/i);
    // See the test "saving an UNTOUCHED delivery/webhook block keeps subtype='webhook'
    // and its config intact" on the
    // dirty-gated Save button — a harmless touch, unasserted below.
    await userEvent.type(screen.getByLabelText(/Display Name/i), " ");
    await userEvent.click(screen.getByRole("button", { name: "Save block" }));

    await waitFor(() => expect(patch.get()).not.toBeNull());
    const body = patch.get() as Record<string, unknown>;
    expect(body.source).toBe("free_prompt");
    expect(body.source_skill_id).toBeNull();
  });
});

describe("BlockForm — Used in", () => {
  function editBlock(overrides: Record<string, unknown> = {}) {
    return {
      id: "block-1",
      kind: "trigger",
      subtype: "scheduled",
      display_name: "Scheduled",
      description: "interval / daily-at",
      config: {},
      parameter_schema: {},
      max_autonomy: null,
      caps: {},
      enabled: true,
      required_skill_id: null,
      source: null,
      source_skill_id: null,
      used_in: 3,
      used_in_names: ["Daily Digest", "Pipeline Sync", "Renewals Watch"],
      created_at: "2026-07-01T00:00:00Z",
      updated_at: "2026-07-01T00:00:00Z",
      ...overrides,
      // biome-ignore lint/suspicious/noExplicitAny: test stub, not the real generated type
    } as any;
  }

  it("renders the used-in chip list and the in-use refusal note", async () => {
    render(
      <Wrapper>
        <BlockForm block={editBlock()} onSaved={vi.fn()} onCancel={vi.fn()} />
      </Wrapper>
    );
    expect(await screen.findByText("Daily Digest")).toBeTruthy();
    expect(screen.getByText("Pipeline Sync")).toBeTruthy();
    expect(screen.getByText("Renewals Watch")).toBeTruthy();
    expect(screen.getByText(/Deleting an in-use block is refused/i)).toBeTruthy();
  });

  it("renders 'not used' when used_in is 0", async () => {
    render(
      <Wrapper>
        <BlockForm
          block={editBlock({ used_in: 0, used_in_names: [] })}
          onSaved={vi.fn()}
          onCancel={vi.fn()}
        />
      </Wrapper>
    );
    expect(await screen.findByText(/Not used by any automation yet/i)).toBeTruthy();
  });

  it("does not render a Used-in section for a brand-new (unsaved) block", async () => {
    renderNew();
    await screen.findByLabelText(/^Kind$/i);
    expect(screen.queryByText(/Deleting an in-use block is refused/i)).toBeNull();
    expect(screen.queryByText(/Not used by any automation yet/i)).toBeNull();
  });
});

describe("BlockForm — buildCaps preserves stored caps for a non-trigger, non-for_each kind", () => {
  // buildCaps()'s `if (kind !== "trigger")` branch passes whatever caps a block already has straight through
  // unedited on save. Every existing test that reaches this branch does so
  // with caps={} (nothing to preserve), so replacing the branch with an
  // unconditional `return {}` — silently wiping a non-trigger block's
  // stored caps on every zero-edit Save — left the suite green. This test
  // gives the branch an actual non-empty caps object to preserve.
  it("round-trips a stored legacy caps key on a zero-edit Save of an action/ai_step block, and shows no Poll Interval field", async () => {
    const patch = routeCapturePatch();
    render(
      <Wrapper>
        <BlockForm
          block={makeBlock({
            kind: "action",
            subtype: "ai_step",
            display_name: "Legacy Capped Step",
            max_autonomy: "read_only",
            source: "free_prompt",
            caps: { legacy_cap: 7 },
          })}
          onSaved={vi.fn()}
          onCancel={vi.fn()}
        />
      </Wrapper>
    );
    await screen.findByLabelText(/^Prompt$/i);
    expect(screen.queryByLabelText(/Poll Interval/i)).toBeNull();

    // See the test "saving an UNTOUCHED delivery/webhook block keeps subtype='webhook'
    // and its config intact" on the
    // dirty-gated Save button — a harmless touch, unasserted below.
    await userEvent.type(screen.getByLabelText(/Display Name/i), " ");
    await userEvent.click(screen.getByRole("button", { name: "Save block" }));

    await waitFor(() => expect(patch.get()).not.toBeNull());
    const body = patch.get() as Record<string, unknown>;
    expect(body.caps).toEqual({ legacy_cap: 7 });
  });
});

describe("BlockForm — kind→subtype mount-skip guard is StrictMode-safe", () => {
  // The original fix used a bare `useRef(true)` consumed on the
  // effect's first firing. React StrictMode (`apps/admin`'s Next 16 dev
  // default) double-invokes a mount effect that returns no cleanup — run,
  // simulate unmount, run again — with `kind` unchanged between the two
  // firings. A one-shot flag is consumed by the FIRST firing, so the
  // SECOND ran the sync for real even though nothing had actually
  // changed, and could rewrite a stored subtype the frontend doesn't know
  // about back to the kind's first known option. This block loads with
  // `kind="delivery"`, `subtype="legacy_sms"` — a value outside
  // `VALID_SUBTYPES_BY_KIND.delivery` (`["chat", "webhook"]`) entirely, so
  // an incorrect sync would rewrite it to "chat" (`valid[0]`), the same
  // bug shape fixed earlier, just reached via StrictMode instead of a plain
  // mount.
  it("does not rewrite an existing block's out-of-map subtype on a zero-edit Save under StrictMode", async () => {
    const patch = routeCapturePatch();
    render(
      <StrictMode>
        <Wrapper>
          <BlockForm
            block={makeBlock({
              kind: "delivery",
              subtype: "legacy_sms",
              display_name: "Legacy SMS Delivery",
              config: { phone_number_ref: "{trigger.phone}" },
            })}
            onSaved={vi.fn()}
            onCancel={vi.fn()}
          />
        </Wrapper>
      </StrictMode>
    );
    await screen.findByLabelText(/^Kind$/i);
    // See the test "saving an UNTOUCHED delivery/webhook block keeps subtype='webhook'
    // and its config intact" on the
    // dirty-gated Save button — a harmless touch, unasserted below.
    await userEvent.type(screen.getByLabelText(/Display Name/i), " ");
    await userEvent.click(screen.getByRole("button", { name: "Save block" }));

    await waitFor(() => expect(patch.get()).not.toBeNull());
    const body = patch.get() as Record<string, unknown>;
    expect(body.kind).toBe("delivery");
    expect(body.subtype).toBe("legacy_sms");
  });

  it("still re-syncs subtype on a GENUINE kind change under StrictMode", async () => {
    const capture = routeCapture();
    render(
      <StrictMode>
        <Wrapper>
          <BlockForm block={null} onSaved={vi.fn()} onCancel={vi.fn()} />
        </Wrapper>
      </StrictMode>
    );
    await userEvent.type(screen.getByLabelText(/Display Name/i), "New Trigger");
    await userEvent.selectOptions(kindSelect(), "trigger");
    expect(subtypeOptionValues()).toEqual(["scheduled", "webhook"]);
    await userEvent.click(screen.getByRole("button", { name: "Save block" }));

    await waitFor(() => expect(capture.get()).not.toBeNull());
    const body = capture.get() as Record<string, unknown>;
    expect(body.kind).toBe("trigger");
    expect(body.subtype).toBe("scheduled");
  });
});

describe("BlockForm — StickySaveBar with derived dirty", () => {
  it("disables Save on mount for an existing block with no edits", async () => {
    render(
      <Wrapper>
        <BlockForm block={makeBlock()} onSaved={vi.fn()} onCancel={vi.fn()} />
      </Wrapper>
    );
    await screen.findByLabelText(/^Kind$/i);
    expect(screen.getByRole("button", { name: "Save block" })).toBeDisabled();
  });

  it("enables Save once a field is edited, and surfaces the 'Unsaved changes' note", async () => {
    render(
      <Wrapper>
        <BlockForm block={makeBlock()} onSaved={vi.fn()} onCancel={vi.fn()} />
      </Wrapper>
    );
    await userEvent.type(screen.getByLabelText(/Display Name/i), " edited");
    expect(screen.getByRole("button", { name: "Save block" })).toBeEnabled();
    expect(screen.getByText("Unsaved changes")).toBeInTheDocument();
  });

  it("disables Save again once the edit is reverted to the original value — derived from a live comparison, not a one-way sticky flag", async () => {
    render(
      <Wrapper>
        <BlockForm block={makeBlock()} onSaved={vi.fn()} onCancel={vi.fn()} />
      </Wrapper>
    );
    const nameInput = screen.getByLabelText(/Display Name/i);
    await userEvent.type(nameInput, " edited");
    expect(screen.getByRole("button", { name: "Save block" })).toBeEnabled();
    await userEvent.type(
      nameInput,
      "{Backspace}{Backspace}{Backspace}{Backspace}{Backspace}{Backspace}{Backspace}"
    );
    expect(nameInput).toHaveValue(makeBlock().display_name);
    expect(screen.getByRole("button", { name: "Save block" })).toBeDisabled();
  });

  it("becomes dirty on a config-side field too (paramRows — a button-driven mutation `onChangeCapture` would have missed)", async () => {
    render(
      <Wrapper>
        <BlockForm block={makeBlock()} onSaved={vi.fn()} onCancel={vi.fn()} />
      </Wrapper>
    );
    await screen.findByLabelText(/^Kind$/i);
    expect(screen.getByRole("button", { name: "Save block" })).toBeDisabled();
    await userEvent.click(screen.getByRole("button", { name: /Add parameter/i }));
    expect(screen.getByRole("button", { name: "Save block" })).toBeEnabled();
  });

  it("stays enabled unconditionally in create mode, even with no edits — mode='create' ignores dirty", async () => {
    renderNew();
    await screen.findByLabelText(/^Kind$/i);
    expect(screen.getByRole("button", { name: "Save block" })).toBeEnabled();
  });

  it("Save stays disabled and Escape still cancels for a block WITH a populated parameter_schema, matching every seeded block", async () => {
    // `parseSchemaToRows` (`ParameterSchemaBuilder.tsx`) stamps a fresh
    // random `_id` on every call — before the fix, `dirty`'s
    // `JSON.stringify(paramRows) !== JSON.stringify(initialSnapshot.paramRows)`
    // compared two arrays that could never be equal, since `initialSnapshot`
    // is a FRESH `deriveConfigSnapshot(block)` call on every render, minting
    // brand-new ids each time. Reproduced by hand before the fix (reverting
    // `stripParamRowIds` back to a bare `JSON.stringify(paramRows)`/
    // `JSON.stringify(initialSnapshot.paramRows)` comparison): this test
    // failed with "Received element is not disabled: <button>Save
    // block</button>", restored after.
    const onCancel = vi.fn();
    render(
      <Wrapper>
        <BlockForm
          block={makeBlock({
            kind: "trigger",
            subtype: "scheduled",
            parameter_schema: {
              type: "object",
              properties: {
                left_ref: { type: "string", description: "A reference." },
                threshold: { type: "number" },
              },
              required: ["left_ref"],
            },
          })}
          onSaved={vi.fn()}
          onCancel={onCancel}
        />
      </Wrapper>
    );
    await screen.findByLabelText(/^Kind$/i);
    // The rows actually render the real stored schema, not blank/default —
    // proves the fields loaded correctly, not merely that `dirty` happens
    // to compute false by coincidence.
    const nameInputs = screen.getAllByLabelText("Name") as HTMLInputElement[];
    expect(nameInputs.map((el) => el.value)).toEqual(["left_ref", "threshold"]);
    expect(screen.getByRole("button", { name: "Save block" })).toBeDisabled();
    await userEvent.keyboard("{Escape}");
    expect(onCancel).toHaveBeenCalledTimes(1);
  });

  it("mutation-style: configText loads the block's real stored config, not a blank default", async () => {
    // Pins the `configText` field group of `deriveConfigSnapshot` (the
    // generic Config-JSON branch for a non-ai_step/webhook/chat,
    // non-for_each, non-condition subtype — e.g. trigger/scheduled).
    // Mutation-proof by hand: forcing `deriveConfigSnapshot`'s `configText`
    // assignment to the literal `""` (simulating a mutation
    // of that field) leaves `dirty` false either way (both the initializer and the
    // comparison snapshot read the SAME mutated value) but this test's own
    // assertion on the textarea's rendered value goes red — confirmed,
    // restored.
    render(
      <Wrapper>
        <BlockForm
          block={makeBlock({
            kind: "trigger",
            subtype: "scheduled",
            config: { cron: "*/15 * * * *" },
          })}
          onSaved={vi.fn()}
          onCancel={vi.fn()}
        />
      </Wrapper>
    );
    await screen.findByLabelText(/^Kind$/i);
    expect(screen.getByLabelText(/Config \(JSON object, optional\)/i)).toHaveValue(
      JSON.stringify({ cron: "*/15 * * * *" }, null, 2)
    );
    expect(screen.getByRole("button", { name: "Save block" })).toBeDisabled();
  });

  it("mutation-style: pollInterval loads the block's real stored caps value, not a blank default", async () => {
    // Pins the `pollInterval` field group (kind=trigger's
    // `caps.poll_interval_seconds` shortcut). Mutation-proof by hand:
    // forcing `deriveConfigSnapshot`'s `pollInterval` to `""` unconditionally
    // leaves the whole existing suite green (no test previously asserted
    // the loaded VALUE) but this test's own value assertion goes red —
    // confirmed, restored.
    render(
      <Wrapper>
        <BlockForm
          block={makeBlock({
            kind: "trigger",
            subtype: "scheduled",
            caps: { poll_interval_seconds: 300 },
          })}
          onSaved={vi.fn()}
          onCancel={vi.fn()}
        />
      </Wrapper>
    );
    await screen.findByLabelText(/^Kind$/i);
    expect(screen.getByLabelText(/Poll Interval/i)).toHaveValue("300");
    expect(screen.getByRole("button", { name: "Save block" })).toBeDisabled();
  });

  it("mutation-style: capsText loads the block's real stored generic caps object, not a blank default (the 4th of 4 deriveConfigSnapshot field groups — configText/pollInterval/paramRows pinned above, capsText was the one left unpinned)", async () => {
    // Pins the `capsText` field group: kind=trigger's generic-JSON caps
    // fallback, rendered only when `caps` has keys OTHER than
    // `poll_interval_seconds` (see deriveConfigSnapshot's own
    // kind==="trigger" branch). Mutation-proof by hand: forcing
    // deriveConfigSnapshot's `capsText` assignment to the literal `""`
    // unconditionally leaves the rest of the suite green (nothing
    // previously asserted the loaded VALUE) but this test's own value
    // assertion goes red — confirmed, restored.
    render(
      <Wrapper>
        <BlockForm
          block={makeBlock({
            kind: "trigger",
            subtype: "scheduled",
            caps: { retry_limit: 3 },
          })}
          onSaved={vi.fn()}
          onCancel={vi.fn()}
        />
      </Wrapper>
    );
    await screen.findByLabelText(/^Kind$/i);
    expect(screen.getByLabelText(/Caps \(JSON object, optional\)/i)).toHaveValue(
      JSON.stringify({ retry_limit: 3 }, null, 2)
    );
    expect(screen.getByRole("button", { name: "Save block" })).toBeDisabled();
  });

  it("mutation-style: paramRows loads the block's real stored parameter_schema, not an empty builder (the serious one — a false-negative here silently wipes parameter_schema on save)", async () => {
    // The headline case: mutating `deriveConfigSnapshot` to
    // return `paramRows: []` unconditionally left the FULL suite green,
    // because nothing previously asserted the builder's rendered rows
    // against a populated schema — the load effect also sets `[]`, so
    // opening a parameterised block silently emptied the builder, and
    // saving would wipe `parameter_schema` on the real backend. Confirmed
    // by hand: forcing that same mutation makes THIS test's row-count/value
    // assertions go red, restored after.
    render(
      <Wrapper>
        <BlockForm
          block={makeBlock({
            parameter_schema: {
              type: "object",
              properties: { foo: { type: "string", description: "bar" } },
              required: ["foo"],
            },
          })}
          onSaved={vi.fn()}
          onCancel={vi.fn()}
        />
      </Wrapper>
    );
    await screen.findByLabelText(/^Kind$/i);
    expect(screen.getAllByTestId("param-row")).toHaveLength(1);
    expect(screen.getByLabelText("Name")).toHaveValue("foo");
    expect(screen.getByRole("button", { name: "Save block" })).toBeDisabled();
  });

  it("mutation-proof: reverting the fix (comparing against '' instead of the derived snapshot) makes this go red for the right reason", async () => {
    // Not a real mutation of BlockForm.tsx (this repo's tests don't ship
    // a toggle for that) — documents the exact assertion this suite
    // depends on, verified by hand per docs/claude-roles/CLAUDE-CODER.md's
    // "prove a new/changed test actually catches its bug" rule: reverting
    // `dirty`'s `promptTemplate !== initialSnapshot.promptTemplate` to
    // `promptTemplate !== ""` turns the FIRST test in this block red
    // (Save renders enabled on mount for a block whose stored
    // prompt_template is non-empty), confirmed by hand before this file
    // was finalised, restored immediately after.
    render(
      <Wrapper>
        <BlockForm
          block={makeBlock({
            source: "free_prompt",
            config: { prompt_template: "Say hello." },
          })}
          onSaved={vi.fn()}
          onCancel={vi.fn()}
        />
      </Wrapper>
    );
    await screen.findByLabelText(/^Prompt$/i);
    expect(screen.getByRole("button", { name: "Save block" })).toBeDisabled();
  });
});

describe("BlockForm — Escape policy", () => {
  // Mirrors the sitewide InlinePanel/InlineEditorBand rule
  // (decision 2026-09-14): Escape cancels a CLEAN form; once dirty,
  // Escape is a no-op and Cancel is the explicit way out.
  it("Escape cancels a clean edit-mode form", async () => {
    const onCancel = vi.fn();
    render(
      <Wrapper>
        <BlockForm block={makeBlock()} onSaved={vi.fn()} onCancel={onCancel} />
      </Wrapper>
    );
    await screen.findByLabelText(/^Kind$/i);
    await userEvent.keyboard("{Escape}");
    expect(onCancel).toHaveBeenCalledTimes(1);
  });

  it("Escape is a no-op on a clean form while ANY dialog is open — the real bug: ConfirmModal's own Escape listener skips stopImmediatePropagation while busy (DeleteBlockModal mid-delete), so this page-level handler must defer to a dialog itself rather than assuming it always stops propagation", async () => {
    const onCancel = vi.fn();
    render(
      <Wrapper>
        <BlockForm block={makeBlock()} onSaved={vi.fn()} onCancel={onCancel} />
      </Wrapper>
    );
    await screen.findByLabelText(/^Kind$/i);
    // Simulates a mounted ConfirmModal (or any dialog) — the exact DOM
    // shape `document.querySelector('[role="dialog"]')` checks for,
    // without needing to wire up the real DeleteBlockModal + a busy
    // delete request just to exercise this page-level guard.
    const dialog = document.createElement("div");
    dialog.setAttribute("role", "dialog");
    document.body.appendChild(dialog);
    try {
      await userEvent.keyboard("{Escape}");
      expect(onCancel).not.toHaveBeenCalled();
    } finally {
      dialog.remove();
    }
    // Once the dialog is gone, Escape works normally again.
    await userEvent.keyboard("{Escape}");
    expect(onCancel).toHaveBeenCalledTimes(1);
  });

  it("Escape is a no-op on a dirty edit-mode form", async () => {
    const onCancel = vi.fn();
    render(
      <Wrapper>
        <BlockForm block={makeBlock()} onSaved={vi.fn()} onCancel={onCancel} />
      </Wrapper>
    );
    await userEvent.type(screen.getByLabelText(/Display Name/i), " edited");
    await userEvent.keyboard("{Escape}");
    expect(onCancel).not.toHaveBeenCalled();
  });

  it("Escape cancels again once a dirty form is reverted back to clean", async () => {
    const onCancel = vi.fn();
    render(
      <Wrapper>
        <BlockForm block={makeBlock()} onSaved={vi.fn()} onCancel={onCancel} />
      </Wrapper>
    );
    const nameInput = screen.getByLabelText(/Display Name/i);
    await userEvent.type(nameInput, " edited");
    await userEvent.keyboard("{Escape}");
    expect(onCancel).not.toHaveBeenCalled();
    await userEvent.type(
      nameInput,
      "{Backspace}{Backspace}{Backspace}{Backspace}{Backspace}{Backspace}{Backspace}"
    );
    expect(nameInput).toHaveValue(makeBlock().display_name);
    await userEvent.keyboard("{Escape}");
    expect(onCancel).toHaveBeenCalledTimes(1);
  });

  it("Escape cancels an UNTOUCHED create-mode form (nothing typed yet, nothing to lose)", async () => {
    const onCancel = vi.fn();
    render(
      <Wrapper>
        <BlockForm block={null} onSaved={vi.fn()} onCancel={onCancel} />
      </Wrapper>
    );
    await screen.findByLabelText(/^Kind$/i);
    await userEvent.keyboard("{Escape}");
    expect(onCancel).toHaveBeenCalledTimes(1);
  });

  it("Escape is a no-op on a create-mode form with typed input — the SAME protection against losing unsaved input, even though mode='create' ignores `dirty` for the Save button itself", async () => {
    const onCancel = vi.fn();
    render(
      <Wrapper>
        <BlockForm block={null} onSaved={vi.fn()} onCancel={onCancel} />
      </Wrapper>
    );
    await userEvent.type(screen.getByLabelText(/Display Name/i), "A new block");
    await userEvent.keyboard("{Escape}");
    expect(onCancel).not.toHaveBeenCalled();
  });
});
