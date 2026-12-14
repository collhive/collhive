/**
 * Sociable tests for `AutomationGraphComposer`
 * — the shared composer extracted from `AutomationsScreen`. Its behavior
 * as consumed by the EMPLOYEE host is already exhaustively covered by
 * `AutomationsScreen.test.tsx` (which renders this component for real, via
 * a full `CollHiveClient`); this file covers the surface that ONLY exists
 * because the hook/component is now generalized: an arbitrary
 * `AutomationDraftClient`, the caller-supplied `statusForDirty`/
 * `titleExtra`, and the admin-only `confirm_required` save-error banner +
 * retry — none of which the employee's own client ever exercises.
 *
 * External seam mocked: the `AutomationDraftClient` (outbound HTTP, from
 * the caller's point of view). Everything else — real rendering, real
 * state — runs for real.
 */
import { ApiError } from "@collhive/api-client";
import type { AutomationBlockOut, AutomationOut } from "@collhive/types";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import AutomationGraphComposer from "./AutomationGraphComposer";

/**
 * The structured `ConflictError.detail` shape the confirm-required gate
 * raises. Mirrors the identical
 * helper in `useAutomationDraft.test.ts` — see that file's own comment
 * for why the unsafe cast matches the `ModelDeleteBlockers` precedent.
 */
function confirmRequiredError(flag: string, message: string, affectedInstances = 1): ApiError {
  const err = new ApiError(409, message);
  (err as unknown as { detail: unknown }).detail = {
    code: "confirm_required",
    flag,
    affected_instances: affectedInstances,
    message,
  };
  return err;
}

const triggerBlock = {
  id: "block-trigger",
  kind: "trigger",
  subtype: "scheduled",
  display_name: "Scheduled",
  parameter_schema: {},
} as unknown as AutomationBlockOut;

const actionBlock = {
  id: "block-action",
  kind: "action",
  subtype: "ai_step",
  display_name: "Prep brief",
  parameter_schema: {},
} as unknown as AutomationBlockOut;

// A SECOND trigger block, distinct from `triggerBlock` above (already used
// by `baseAutomation`'s own trigger step) — the picker row for insertion
// tests below must not share display text with an existing Board card.
const webhookTriggerBlock = {
  id: "block-webhook-trigger",
  kind: "trigger",
  subtype: "webhook",
  display_name: "Webhook",
  parameter_schema: {},
} as unknown as AutomationBlockOut;

const baseAutomation: AutomationOut = {
  id: "bp-1",
  instance_id: "bp-1",
  blueprint_id: "bp-1",
  display_name: "Daily Digest",
  enabled: true,
  status: "active",
  created_at: "2026-09-01T00:00:00Z",
  updated_at: "2026-09-01T00:00:00Z",
  steps: [
    { id: "step-trigger", block_id: "block-trigger", role: "trigger", position: 0, params: {} },
    { id: "step-action", block_id: "block-action", role: "action", position: 0, params: {} },
  ],
  edges: [{ id: "e1", from_step_id: "step-trigger", to_step_id: "step-action", outcome_key: null }],
  paths: [],
};

function makeClient(overrides: Record<string, unknown> = {}) {
  return {
    getAutomation: vi.fn().mockResolvedValue(baseAutomation),
    saveAutomationGraph: vi.fn().mockResolvedValue(baseAutomation),
    validateAutomationGraph: vi.fn().mockResolvedValue({ issues: [] }),
    ...overrides,
  };
}

const blocksByColumn = {
  when: [triggerBlock, webhookTriggerBlock],
  check: [],
  do: [actionBlock],
  send: [],
};
const blockById = new Map([
  ["block-trigger", triggerBlock],
  ["block-action", actionBlock],
  ["block-webhook-trigger", webhookTriggerBlock],
]);

describe("AutomationGraphComposer — generic client + caller-supplied status vocabulary", () => {
  it("renders the caller-supplied title immediately, then the fetched detail's graph once ready", async () => {
    const client = makeClient();
    render(
      <AutomationGraphComposer
        automationId="bp-1"
        title="Daily Digest"
        statusForDirty={() => "published"}
        blocksByColumn={blocksByColumn}
        blockById={blockById}
        client={client}
        onBack={vi.fn()}
      />
    );
    expect(screen.getByText("Daily Digest")).toBeTruthy();
    expect(screen.getByText("PUBLISHED")).toBeTruthy();
    await waitFor(() => expect(screen.getByText("Prep brief")).toBeTruthy());
  });

  // master rendered the paths-bar
  // count label off the lean list row's OWN steps while the graph-bearing
  // detail fetch was still in flight — "0 steps · 0 triggers · 0
  // deliveries" never flashed. The extraction dropped that; `initialSteps`
  // restores it.
  it("shows the lean row's real counts via initialSteps while the detail fetch is still in flight, not a flash of zeroes", async () => {
    const client = makeClient({
      // Never resolves within this test — the count label must be correct
      // from the very first render, before any fetch settles.
      getAutomation: vi.fn(() => new Promise<never>(() => {})),
    });
    render(
      <AutomationGraphComposer
        automationId="bp-1"
        title="Daily Digest"
        initialSteps={baseAutomation.steps}
        statusForDirty={() => "published"}
        blocksByColumn={blocksByColumn}
        blockById={blockById}
        client={client}
        onBack={vi.fn()}
      />
    );
    expect(screen.getByText("2 steps · 1 trigger · 0 deliveries")).toBeTruthy();
  });

  it("falls back to zeroed counts while loading when the host has no initialSteps to offer", async () => {
    const client = makeClient({
      getAutomation: vi.fn(() => new Promise<never>(() => {})),
    });
    render(
      <AutomationGraphComposer
        automationId="bp-1"
        title="Daily Digest"
        statusForDirty={() => "published"}
        blocksByColumn={blocksByColumn}
        blockById={blockById}
        client={client}
        onBack={vi.fn()}
      />
    );
    expect(screen.getByText("0 steps · 0 triggers · 0 deliveries")).toBeTruthy();
  });

  it("calls statusForDirty(dirty) — the admin host's published/draft vocabulary flips to draft once dirty", async () => {
    const client = makeClient();
    const statusForDirty = vi.fn((dirty: boolean) => (dirty ? "draft" : "published") as const);
    render(
      <AutomationGraphComposer
        automationId="bp-1"
        title="Daily Digest"
        statusForDirty={statusForDirty}
        blocksByColumn={blocksByColumn}
        blockById={blockById}
        client={client}
        onBack={vi.fn()}
      />
    );
    await waitFor(() => expect(screen.getByText("Prep brief")).toBeTruthy());
    expect(screen.getByText("PUBLISHED")).toBeTruthy();

    const user = userEvent.setup();
    await user.click(screen.getByText("Prep brief").closest("[data-automation-board-card]")!);
    await user.click(screen.getByRole("button", { name: "+ Trigger" }));
    // Arming a column doesn't itself dirty the draft — insert a step via the
    // picker instead, which does.
    await user.click(screen.getByText("Webhook"));

    await waitFor(() => expect(screen.getByText("DRAFT")).toBeTruthy());
    expect(statusForDirty).toHaveBeenCalledWith(true);
  });

  it("reports the draft's dirtiness through onDirtyChange, and false again on unmount", async () => {
    const client = makeClient();
    const onDirtyChange = vi.fn();
    const { unmount } = render(
      <AutomationGraphComposer
        automationId="bp-1"
        title="Daily Digest"
        statusForDirty={(dirty: boolean) => (dirty ? "draft" : "published")}
        blocksByColumn={blocksByColumn}
        blockById={blockById}
        client={client}
        onBack={vi.fn()}
        onDirtyChange={onDirtyChange}
      />
    );
    await waitFor(() => expect(screen.getByText("Prep brief")).toBeTruthy());
    expect(onDirtyChange).toHaveBeenLastCalledWith(false);

    const user = userEvent.setup();
    await user.click(screen.getByText("Prep brief").closest("[data-automation-board-card]")!);
    await user.click(screen.getByRole("button", { name: "+ Trigger" }));
    await user.click(screen.getByText("Webhook"));
    await waitFor(() => expect(onDirtyChange).toHaveBeenLastCalledWith(true));

    unmount();
    expect(onDirtyChange).toHaveBeenLastCalledWith(false);
  });

  it("renders titleExtra chrome (e.g. an attached-persona chip)", async () => {
    const client = makeClient();
    render(
      <AutomationGraphComposer
        automationId="bp-1"
        title="Daily Digest"
        statusForDirty={() => "published"}
        titleExtra={<span>✦ Sales Ops</span>}
        blocksByColumn={blocksByColumn}
        blockById={blockById}
        client={client}
        onBack={vi.fn()}
      />
    );
    expect(screen.getByText("✦ Sales Ops")).toBeTruthy();
  });
});

describe("AutomationGraphComposer — confirm_required (admin-only webhook add/remove gate)", () => {
  it("renders a confirm banner (not a plain conflict banner) when the client's save 409s naming the confirm flag", async () => {
    const saveFn = vi
      .fn()
      .mockRejectedValueOnce(
        confirmRequiredError(
          "confirm_trigger_webhook_addition",
          "This save adds a webhook trigger step. Resubmit with confirm_trigger_webhook_addition: true"
        )
      );
    const client = makeClient({ saveAutomationGraph: saveFn });
    render(
      <AutomationGraphComposer
        automationId="bp-1"
        title="Daily Digest"
        statusForDirty={() => "published"}
        blocksByColumn={blocksByColumn}
        blockById={blockById}
        client={client}
        onBack={vi.fn()}
      />
    );
    await waitFor(() => expect(screen.getByText("Prep brief")).toBeTruthy());

    const user = userEvent.setup();
    await user.click(screen.getByText("Prep brief").closest("[data-automation-board-card]")!);
    await user.click(screen.getByRole("button", { name: "+ Trigger" }));
    await user.click(screen.getByText("Webhook"));
    await user.click(screen.getByRole("button", { name: "Save" }));

    expect(await screen.findByText(/Resubmit with confirm_trigger_webhook_addition/)).toBeTruthy();
    // NOT the plain conflict banner's own copy.
    expect(screen.queryByText(/your draft is out of date/)).toBeNull();
    expect(screen.getByRole("button", { name: "Confirm and retry" })).toBeTruthy();
  });

  // "Confirm and retry" used to send
  // BOTH confirm flags unconditionally, silently confirming a SECOND gate
  // the admin was never shown a banner for. It must send ONLY the flag the
  // CURRENT banner named.
  it("clicking Confirm and retry resends the save with ONLY the flag the banner named, as the exact same graph plus that one flag", async () => {
    const saveFn = vi
      .fn()
      .mockRejectedValueOnce(confirmRequiredError("confirm_trigger_webhook_addition", "add msg"))
      .mockResolvedValueOnce({ ...baseAutomation, updated_at: "2026-09-01T00:05:00Z" });
    const client = makeClient({ saveAutomationGraph: saveFn });
    render(
      <AutomationGraphComposer
        automationId="bp-1"
        title="Daily Digest"
        statusForDirty={() => "published"}
        blocksByColumn={blocksByColumn}
        blockById={blockById}
        client={client}
        onBack={vi.fn()}
      />
    );
    await waitFor(() => expect(screen.getByText("Prep brief")).toBeTruthy());

    const user = userEvent.setup();
    await user.click(screen.getByText("Prep brief").closest("[data-automation-board-card]")!);
    await user.click(screen.getByRole("button", { name: "+ Trigger" }));
    await user.click(screen.getByText("Webhook"));
    await user.click(screen.getByRole("button", { name: "Save" }));
    await screen.findByRole("button", { name: "Confirm and retry" });

    await user.click(screen.getByRole("button", { name: "Confirm and retry" }));

    await waitFor(() => expect(saveFn).toHaveBeenCalledTimes(2));
    // `expect.anything()` on the graph argument
    // cannot fail on its contents — assert the retry resent the EXACT
    // SAME graph the first (refused) attempt sent, not a stale or
    // re-derived one, alongside the single named flag.
    expect(saveFn.mock.calls[1][1]).toEqual(saveFn.mock.calls[0][1]);
    expect(saveFn.mock.calls[1][2]).toEqual({ confirm_trigger_webhook_addition: true });
    await waitFor(() =>
      expect(screen.queryByText(/Resubmit with confirm_trigger_webhook_addition/)).toBeNull()
    );
  });

  // the backend raises the two
  // webhook-add/remove gates as INDEPENDENT, sequentially-checked
  // ConflictErrors — confirming one can surface the OTHER on the very
  // next save. Both orders are exercised (the backend's own reproduction
  // happened to check removal before addition; nothing about the
  // frontend's own flag-accumulation logic is order-dependent).
  it.each([
    ["confirm_trigger_webhook_removal", "confirm_trigger_webhook_addition"],
    ["confirm_trigger_webhook_addition", "confirm_trigger_webhook_removal"],
  ])("confirming %s then hitting the %s gate shows ITS banner too, and the final retry sends BOTH accumulated flags", async (firstFlag, secondFlag) => {
    const saveFn = vi
      .fn()
      .mockRejectedValueOnce(confirmRequiredError(firstFlag, `${firstFlag} msg`))
      .mockRejectedValueOnce(confirmRequiredError(secondFlag, `${secondFlag} msg`))
      .mockResolvedValueOnce({ ...baseAutomation, updated_at: "2026-09-01T00:05:00Z" });
    const client = makeClient({ saveAutomationGraph: saveFn });
    render(
      <AutomationGraphComposer
        automationId="bp-1"
        title="Daily Digest"
        statusForDirty={() => "published"}
        blocksByColumn={blocksByColumn}
        blockById={blockById}
        client={client}
        onBack={vi.fn()}
      />
    );
    await waitFor(() => expect(screen.getByText("Prep brief")).toBeTruthy());

    const user = userEvent.setup();
    await user.click(screen.getByText("Prep brief").closest("[data-automation-board-card]")!);
    await user.click(screen.getByRole("button", { name: "+ Trigger" }));
    await user.click(screen.getByText("Webhook"));
    await user.click(screen.getByRole("button", { name: "Save" }));

    // First banner names `firstFlag` only.
    expect(await screen.findByText(`${firstFlag} msg`)).toBeTruthy();
    await user.click(screen.getByRole("button", { name: "Confirm and retry" }));
    expect(saveFn.mock.calls[1][2]).toEqual({ [firstFlag]: true });

    // The retry hits the SECOND gate — its own, DIFFERENT banner renders.
    expect(await screen.findByText(`${secondFlag} msg`)).toBeTruthy();
    expect(screen.queryByText(`${firstFlag} msg`)).toBeNull();

    await user.click(screen.getByRole("button", { name: "Confirm and retry" }));

    // The final retry must carry BOTH flags — the backend is stateless,
    // so the earlier confirmation has to be resent alongside the new one.
    await waitFor(() => expect(saveFn).toHaveBeenCalledTimes(3));
    expect(saveFn.mock.calls[2][2]).toEqual({ [firstFlag]: true, [secondFlag]: true });
    await waitFor(() => expect(screen.queryByText(`${secondFlag} msg`)).toBeNull());
  });

  // the accumulation-reset
  // guard (`confirmedFlagsRef` cleared whenever `draftState.draft` changes
  // identity — i.e. on every successful save) had no test of its own. If
  // it were disabled, a flag confirmed in an EARLIER, already-completed
  // save/confirm cycle would leak into a LATER, unrelated one — silently
  // confirming a consequence the admin was never shown a banner for THIS
  // TIME, the exact defect class the send-only-the-named-flag rule exists
  // to prevent.
  it("a confirm flag from an earlier, already-succeeded save cycle does not leak into a later one", async () => {
    const saveFn = vi
      .fn()
      // Cycle 1: 409 naming addition, then a successful confirmed retry.
      .mockRejectedValueOnce(confirmRequiredError("confirm_trigger_webhook_addition", "add msg"))
      .mockResolvedValueOnce({ ...baseAutomation, updated_at: "2026-09-01T00:05:00Z" })
      // Cycle 2 (after a FRESH edit): 409 naming removal — unrelated to cycle 1.
      .mockRejectedValueOnce(confirmRequiredError("confirm_trigger_webhook_removal", "remove msg"))
      .mockResolvedValueOnce({ ...baseAutomation, updated_at: "2026-09-01T00:10:00Z" });
    const client = makeClient({ saveAutomationGraph: saveFn });
    render(
      <AutomationGraphComposer
        automationId="bp-1"
        title="Daily Digest"
        statusForDirty={() => "published"}
        blocksByColumn={blocksByColumn}
        blockById={blockById}
        client={client}
        onBack={vi.fn()}
      />
    );
    await waitFor(() => expect(screen.getByText("Prep brief")).toBeTruthy());
    const user = userEvent.setup();

    // Cycle 1 — dirty, save, confirm, succeed.
    await user.click(screen.getByRole("button", { name: "+ Trigger" }));
    await user.click(screen.getByText("Webhook"));
    await user.click(screen.getByRole("button", { name: "Save" }));
    await screen.findByText("add msg");
    await user.click(screen.getByRole("button", { name: "Confirm and retry" }));
    expect(saveFn.mock.calls[1][2]).toEqual({ confirm_trigger_webhook_addition: true });
    await waitFor(() => expect(screen.queryByText("add msg")).toBeNull());
    // The Save button disables again once the draft is clean — proves
    // cycle 1 genuinely completed (draftState.draft was replaced), not
    // just that the banner cleared.
    await waitFor(() => expect(screen.getByRole("button", { name: "Save" })).toBeDisabled());

    // A FRESH edit — a new, unrelated dirty session. Reuses "+ Trigger" ->
    // "Webhook" (not "+ Step" -> "Prep brief"): the mock's cycle-1 success
    // response echoes back baseAutomation's ORIGINAL two steps (no
    // webhook trigger merged in — this test only cares about the CONFIRM
    // flow, not persisting the inserted step), so the graph is back to
    // just trigger+action and "Webhook" is unambiguous again; "Prep
    // brief" is NOT (it's already on the graph as the existing action
    // step, colliding with the picker's own row of the same name).
    await user.click(screen.getByRole("button", { name: "+ Trigger" }));
    await user.click(screen.getByText("Webhook"));

    // Cycle 2 — save, confirm.
    await user.click(screen.getByRole("button", { name: "Save" }));
    await screen.findByText("remove msg");
    await user.click(screen.getByRole("button", { name: "Confirm and retry" }));

    // The retry must carry ONLY the flag THIS cycle's banner named — not
    // cycle 1's `confirm_trigger_webhook_addition` too.
    await waitFor(() => expect(saveFn).toHaveBeenCalledTimes(4));
    expect(saveFn.mock.calls[3][2]).toEqual({ confirm_trigger_webhook_removal: true });
  });
});
