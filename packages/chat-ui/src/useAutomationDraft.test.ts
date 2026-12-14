/**
 * Sociable tests for the composer's draft hook. External
 * seam mocked: the CollHiveClient (api-client calls — outbound HTTP).
 * Everything else — the real hook, real React state — runs for real.
 */
import { ApiError, AutomationGraphValidationError } from "@collhive/api-client";
import type { AutomationBlockOut, AutomationOut } from "@collhive/types";
import { act, renderHook } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { useAutomationDraft } from "./useAutomationDraft";

/**
 * The structured `ConflictError.detail` shape the confirm-required gate
 * raises (`backend/constants.py`'s
 * `CONFIRM_REQUIRED_CODE`/`CONFIRM_FLAG_TRIGGER_WEBHOOK_ADDITION`/`_
 * REMOVAL`). `ApiError.detail` is typed `string`, but — matching the
 * `ModelDeleteBlockers` precedent `useAutomationDraft.ts` itself
 * documents — the transport passes whatever JSON value the backend sent;
 * this mirrors that at the test boundary too, via the same unsafe cast.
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
  description: null,
  parameter_schema: {},
  max_autonomy: null,
} as unknown as AutomationBlockOut;

const actionBlock = {
  id: "block-action",
  kind: "action",
  subtype: "ai_step",
  display_name: "Draft Digest",
  description: "Drafts a digest",
  parameter_schema: {},
  max_autonomy: "read_only",
} as unknown as AutomationBlockOut;

const conditionBlock = {
  id: "block-condition",
  kind: "condition",
  subtype: "expression",
  display_name: "Check overdue",
  description: null,
  parameter_schema: {},
  max_autonomy: null,
} as unknown as AutomationBlockOut;

const baseAutomation: AutomationOut = {
  id: "auto-1",
  display_name: "My Automation",
  enabled: true,
  status: "active",
  last_run_at: null,
  created_at: "2026-08-01T00:00:00Z",
  updated_at: "2026-08-01T00:00:00Z",
  steps: [
    {
      id: "step-trigger",
      block_id: "block-trigger",
      role: "trigger",
      position: 0,
      params: {},
    },
  ],
  edges: [],
  paths: [],
} as unknown as AutomationOut;

function makeClient(overrides: Record<string, unknown> = {}) {
  return {
    saveAutomationGraph: vi.fn(),
    getAutomation: vi.fn(),
    ...overrides,
  } as unknown as Parameters<typeof useAutomationDraft>[0]["client"];
}

describe("useAutomationDraft — initialization", () => {
  it("is null until an automation is open", () => {
    const { result } = renderHook(() =>
      useAutomationDraft({ client: makeClient(), automationId: null, automation: null })
    );
    expect(result.current.draft).toBeNull();
    expect(result.current.dirty).toBe(false);
  });

  it("seeds the draft from the fetched detail once open, starting clean", () => {
    const { result } = renderHook(() =>
      useAutomationDraft({
        client: makeClient(),
        automationId: "auto-1",
        automation: baseAutomation,
      })
    );
    expect(result.current.draft?.steps).toHaveLength(1);
    expect(result.current.dirty).toBe(false);
  });

  it("does not re-seed (clobber in-progress edits) when the SAME automation's detail object changes identity", () => {
    const { result, rerender } = renderHook(
      ({ automation }: { automation: AutomationOut }) =>
        useAutomationDraft({ client: makeClient(), automationId: "auto-1", automation }),
      { initialProps: { automation: baseAutomation } }
    );

    act(() => result.current.insertStep(actionBlock, null));
    expect(result.current.dirty).toBe(true);
    expect(result.current.draft?.steps).toHaveLength(2);

    // A structurally-identical but NEW object for the SAME automation id —
    // e.g. a stray re-render passing a fresh reference.
    rerender({ automation: { ...baseAutomation } });

    expect(result.current.dirty).toBe(true);
    expect(result.current.draft?.steps).toHaveLength(2);
  });

  it("re-seeds a fresh, clean draft when a DIFFERENT automation is opened", () => {
    const other: AutomationOut = { ...baseAutomation, id: "auto-2", steps: [] };
    const { result, rerender } = renderHook(
      (props: { automationId: string; automation: AutomationOut }) =>
        useAutomationDraft({ client: makeClient(), ...props }),
      { initialProps: { automationId: "auto-1", automation: baseAutomation } }
    );

    act(() => result.current.insertStep(actionBlock, null));
    expect(result.current.dirty).toBe(true);

    rerender({ automationId: "auto-2", automation: other });

    expect(result.current.dirty).toBe(false);
    expect(result.current.draft?.steps).toHaveLength(0);
  });
});

describe("useAutomationDraft — insertStep", () => {
  it("appends a trigger with NO edge and marks the draft dirty", () => {
    const { result } = renderHook(() =>
      useAutomationDraft({
        client: makeClient(),
        automationId: "auto-1",
        automation: baseAutomation,
      })
    );

    act(() => result.current.insertStep(triggerBlock, null));

    expect(result.current.dirty).toBe(true);
    expect(result.current.draft?.steps).toHaveLength(2);
    const newStep = result.current.draft?.steps.find(
      (s) => s.block_id === "block-trigger" && s.id !== "step-trigger"
    );
    expect(newStep).toBeTruthy();
    expect(result.current.draft?.edges.some((e) => e.to_step_id === newStep?.id)).toBe(false);
  });

  it("appends a non-trigger wired from the sole existing trigger (no selection)", () => {
    const { result } = renderHook(() =>
      useAutomationDraft({
        client: makeClient(),
        automationId: "auto-1",
        automation: baseAutomation,
      })
    );

    act(() => result.current.insertStep(actionBlock, null));

    const newStep = result.current.draft?.steps.find((s) => s.role === "action");
    expect(newStep).toBeTruthy();
    expect(result.current.draft?.edges).toContainEqual(
      expect.objectContaining({
        from_step_id: "step-trigger",
        to_step_id: newStep?.id,
        outcome_key: null,
      })
    );
  });

  it("wires a non-trigger from the selected card when one is selected", () => {
    const withAction: AutomationOut = {
      ...baseAutomation,
      steps: [
        ...(baseAutomation.steps ?? []),
        { id: "step-action", block_id: "block-action", role: "action", position: 0, params: {} },
      ],
    } as AutomationOut;
    const { result } = renderHook(() =>
      useAutomationDraft({ client: makeClient(), automationId: "auto-1", automation: withAction })
    );

    act(() => result.current.insertStep(actionBlock, "step-action"));

    const newStep = result.current.draft?.steps.find(
      (s) => s.role === "action" && s.id !== "step-action"
    );
    expect(result.current.draft?.edges).toContainEqual(
      expect.objectContaining({ from_step_id: "step-action", to_step_id: newStep?.id })
    );
  });

  it("seeds two default paths when the inserted block is a condition — chips have data to render immediately", () => {
    const { result } = renderHook(() =>
      useAutomationDraft({
        client: makeClient(),
        automationId: "auto-1",
        automation: baseAutomation,
      })
    );

    act(() => result.current.insertStep(conditionBlock, null));

    const conditionStep = result.current.draft?.steps.find((s) => s.role === "condition");
    expect(conditionStep).toBeTruthy();
    const paths = result.current.draft?.paths.filter(
      (p) => p.condition_step_id === conditionStep?.id
    );
    expect(paths).toHaveLength(2);
    expect(paths?.map((p) => p.when).sort()).toEqual(["false", "true"]);
    expect(paths?.find((p) => p.when === "true")).toMatchObject({
      outcome_key: "yes",
      name: "yes",
    });
    expect(paths?.find((p) => p.when === "false")).toMatchObject({ outcome_key: "no", name: "no" });
  });

  it("is a no-op when the draft isn't ready yet (nothing open)", () => {
    const { result } = renderHook(() =>
      useAutomationDraft({ client: makeClient(), automationId: null, automation: null })
    );
    act(() => result.current.insertStep(actionBlock, null));
    expect(result.current.draft).toBeNull();
  });
});

describe("useAutomationDraft — updateStepParams", () => {
  it("merges the given keys into the step's existing params, marks dirty, clears saveError", () => {
    const withParams: AutomationOut = {
      ...baseAutomation,
      steps: [
        { ...(baseAutomation.steps ?? [])[0] },
        {
          id: "step-condition",
          block_id: "block-condition",
          role: "condition",
          position: 0,
          params: { left_ref: "{overdue}" },
        },
      ],
    } as AutomationOut;
    const { result } = renderHook(() =>
      useAutomationDraft({ client: makeClient(), automationId: "auto-1", automation: withParams })
    );

    act(() => result.current.updateStepParams("step-condition", { operator: "gt" }));

    const step = result.current.draft?.steps.find((s) => s.id === "step-condition");
    expect(step?.params).toEqual({ left_ref: "{overdue}", operator: "gt" });
    expect(result.current.dirty).toBe(true);
  });

  it("does not touch any other step", () => {
    const withTwo: AutomationOut = {
      ...baseAutomation,
      steps: [
        ...(baseAutomation.steps ?? []),
        {
          id: "step-action",
          block_id: "block-action",
          role: "action",
          position: 0,
          params: { a: "1" },
        },
      ],
    } as AutomationOut;
    const { result } = renderHook(() =>
      useAutomationDraft({ client: makeClient(), automationId: "auto-1", automation: withTwo })
    );

    act(() => result.current.updateStepParams("step-trigger", { cron: "0 9 * * *" }));

    const untouched = result.current.draft?.steps.find((s) => s.id === "step-action");
    expect(untouched?.params).toEqual({ a: "1" });
  });

  it("clears a stale saveError, like insertStep", async () => {
    const issues = [{ code: "missing_condition_left_ref", message: "boom", step_id: null }];
    const client = makeClient({
      saveAutomationGraph: vi.fn().mockRejectedValue(new AutomationGraphValidationError(issues)),
    });
    const { result } = renderHook(() =>
      useAutomationDraft({ client, automationId: "auto-1", automation: baseAutomation })
    );
    await act(async () => {
      await result.current.save();
    });
    expect(result.current.saveError).not.toBeNull();

    act(() => result.current.updateStepParams("step-trigger", { cron: "0 10 * * *" }));

    expect(result.current.saveError).toBeNull();
  });

  it("is a no-op while a save is in flight (save-in-flight freeze)", async () => {
    let resolveSave: (v: AutomationOut) => void = () => {};
    const client = makeClient({
      saveAutomationGraph: vi.fn(() => new Promise<AutomationOut>((r) => (resolveSave = r))),
    });
    const { result } = renderHook(() =>
      useAutomationDraft({ client, automationId: "auto-1", automation: baseAutomation })
    );
    let savePromise!: Promise<void>;
    act(() => {
      savePromise = result.current.save();
    });
    expect(result.current.saving).toBe(true);

    act(() => result.current.updateStepParams("step-trigger", { cron: "0 10 * * *" }));
    const step = result.current.draft?.steps.find((s) => s.id === "step-trigger");
    expect(step?.params).toEqual({});

    resolveSave(baseAutomation);
    await act(async () => {
      await savePromise;
    });
  });

  it("is a no-op when the draft isn't ready yet", () => {
    const { result } = renderHook(() =>
      useAutomationDraft({ client: makeClient(), automationId: null, automation: null })
    );
    act(() => result.current.updateStepParams("step-x", { a: "1" }));
    expect(result.current.draft).toBeNull();
  });

  // -------------------------------------------------------------------------
  // An empty-string value DELETES the key rather
  // than persisting "". The reproduction: a seeded scheduled trigger with
  // BOTH cron and interval_seconds set; clearing interval_seconds must
  // leave ONLY cron in params (and, symmetrically, the PUT payload).
  // -------------------------------------------------------------------------

  it('an empty-string value DELETES the key from params, not `params[key] = ""`', () => {
    const seeded: AutomationOut = {
      ...baseAutomation,
      steps: [
        {
          ...(baseAutomation.steps ?? [])[0],
          params: { cron: "0 8 * * *", interval_seconds: 300 },
        },
      ],
    } as AutomationOut;
    const { result } = renderHook(() =>
      useAutomationDraft({ client: makeClient(), automationId: "auto-1", automation: seeded })
    );

    act(() => result.current.updateStepParams("step-trigger", { interval_seconds: "" }));

    const step = result.current.draft?.steps.find((s) => s.id === "step-trigger");
    expect(step?.params).toEqual({ cron: "0 8 * * *" });
    expect(step?.params).not.toHaveProperty("interval_seconds");
  });

  it("the scheduled-trigger reproduction: the saved PUT payload carries only cron after clearing interval_seconds", async () => {
    const seeded: AutomationOut = {
      ...baseAutomation,
      steps: [
        {
          ...(baseAutomation.steps ?? [])[0],
          params: { cron: "0 8 * * *", interval_seconds: 300 },
        },
      ],
    } as AutomationOut;
    const client = makeClient({ saveAutomationGraph: vi.fn().mockResolvedValue(seeded) });
    const { result } = renderHook(() =>
      useAutomationDraft({ client, automationId: "auto-1", automation: seeded })
    );

    act(() => result.current.updateStepParams("step-trigger", { interval_seconds: "" }));
    await act(async () => {
      await result.current.save();
    });

    const body = (client.saveAutomationGraph as ReturnType<typeof vi.fn>).mock.calls[0][1];
    expect(body.steps[0].params).toEqual({ cron: "0 8 * * *" });
  });

  it("clearing an already-set item_cap un-sets it (does not ship item_cap: '')", () => {
    const seeded: AutomationOut = {
      ...baseAutomation,
      steps: [
        {
          id: "loop-1",
          block_id: "block-for-each",
          role: "for_each",
          position: 0,
          params: { list_ref: "{trigger.items}", item_cap: 5 },
        },
      ],
    } as AutomationOut;
    const { result } = renderHook(() =>
      useAutomationDraft({ client: makeClient(), automationId: "auto-1", automation: seeded })
    );

    act(() => result.current.updateStepParams("loop-1", { item_cap: "" }));

    const step = result.current.draft?.steps.find((s) => s.id === "loop-1");
    expect(step?.params).toEqual({ list_ref: "{trigger.items}" });
  });

  it("clearing a required schema param still removes the key — the resulting 422 is the real backend's business, not a client-side ''", async () => {
    const withAction: AutomationOut = {
      ...baseAutomation,
      steps: [
        ...(baseAutomation.steps ?? []),
        {
          id: "step-action",
          block_id: "block-action",
          role: "action",
          position: 0,
          params: { focus: "sales" },
        },
      ],
    } as AutomationOut;
    const { result } = renderHook(() =>
      useAutomationDraft({ client: makeClient(), automationId: "auto-1", automation: withAction })
    );

    act(() => result.current.updateStepParams("step-action", { focus: "" }));

    const step = result.current.draft?.steps.find((s) => s.id === "step-action");
    expect(step?.params).toEqual({});
  });
});

describe("useAutomationDraft — updateStepOutputKey", () => {
  it("sets a step's output_key and marks dirty", () => {
    const { result } = renderHook(() =>
      useAutomationDraft({
        client: makeClient(),
        automationId: "auto-1",
        automation: baseAutomation,
      })
    );

    act(() => result.current.updateStepOutputKey("step-trigger", "my_output"));

    const step = result.current.draft?.steps.find((s) => s.id === "step-trigger");
    expect(step?.output_key).toBe("my_output");
    expect(result.current.dirty).toBe(true);
  });

  it("clears output_key back to null", () => {
    const withKey: AutomationOut = {
      ...baseAutomation,
      steps: [{ ...(baseAutomation.steps ?? [])[0], output_key: "existing" }],
    } as AutomationOut;
    const { result } = renderHook(() =>
      useAutomationDraft({ client: makeClient(), automationId: "auto-1", automation: withKey })
    );

    act(() => result.current.updateStepOutputKey("step-trigger", null));

    const step = result.current.draft?.steps.find((s) => s.id === "step-trigger");
    expect(step?.output_key).toBeNull();
  });

  // ---------------------------------------------------------------------
  // A reserved/invalid output_key must never
  // ship. Defense in depth at the hook level: the panel already refuses to
  // CALL this for a rejected value, but the hook itself no-ops too.
  // ---------------------------------------------------------------------

  it("rejects a reserved output_key ('trigger'/'each') as a no-op — the draft is untouched", () => {
    const withKey: AutomationOut = {
      ...baseAutomation,
      steps: [{ ...(baseAutomation.steps ?? [])[0], output_key: "existing" }],
    } as AutomationOut;
    const { result } = renderHook(() =>
      useAutomationDraft({ client: makeClient(), automationId: "auto-1", automation: withKey })
    );

    act(() => result.current.updateStepOutputKey("step-trigger", "trigger"));
    let step = result.current.draft?.steps.find((s) => s.id === "step-trigger");
    expect(step?.output_key).toBe("existing");
    expect(result.current.dirty).toBe(false);

    act(() => result.current.updateStepOutputKey("step-trigger", "each"));
    step = result.current.draft?.steps.find((s) => s.id === "step-trigger");
    expect(step?.output_key).toBe("existing");
  });
});

describe("useAutomationDraft — updatePath (rename/recolor only)", () => {
  it("merges name/color into the matching path row only", () => {
    const withPaths: AutomationOut = {
      ...baseAutomation,
      paths: [
        {
          id: "path-yes",
          condition_step_id: "c1",
          outcome_key: "yes",
          name: "yes",
          color: "#d9b878",
          when: "true",
        },
        {
          id: "path-no",
          condition_step_id: "c1",
          outcome_key: "no",
          name: "no",
          color: "#5f8fa8",
          when: "false",
        },
      ],
    } as AutomationOut;
    const { result } = renderHook(() =>
      useAutomationDraft({ client: makeClient(), automationId: "auto-1", automation: withPaths })
    );

    act(() => result.current.updatePath("path-yes", { name: "Overdue", color: "#123456" }));

    expect(result.current.draft?.paths.find((p) => p.id === "path-yes")).toMatchObject({
      name: "Overdue",
      color: "#123456",
    });
    // The OTHER path is untouched.
    expect(result.current.draft?.paths.find((p) => p.id === "path-no")).toMatchObject({
      name: "no",
      color: "#5f8fa8",
    });
    expect(result.current.dirty).toBe(true);
  });
});

describe("useAutomationDraft — save", () => {
  it("on success: refreshes the draft from the response and clears dirty", async () => {
    const saved: AutomationOut = {
      ...baseAutomation,
      updated_at: "2026-08-02T00:00:00Z",
      steps: [
        ...(baseAutomation.steps ?? []),
        { id: "step-action", block_id: "block-action", role: "action", position: 0, params: {} },
      ],
    } as AutomationOut;
    const client = makeClient({ saveAutomationGraph: vi.fn().mockResolvedValue(saved) });
    const { result } = renderHook(() =>
      useAutomationDraft({ client, automationId: "auto-1", automation: baseAutomation })
    );

    act(() => result.current.insertStep(actionBlock, null));
    expect(result.current.dirty).toBe(true);

    await act(async () => {
      await result.current.save();
    });

    // Third arg is the admin-only confirm-flag `extra` —
    // `undefined` here since this call passed none.
    expect(client.saveAutomationGraph).toHaveBeenCalledWith(
      "auto-1",
      expect.objectContaining({ version: "2026-08-01T00:00:00Z" }),
      undefined
    );
    expect(result.current.dirty).toBe(false);
    expect(result.current.draft?.steps).toHaveLength(2);
  });

  it("sends version = the loaded automation's updated_at, and the draft's steps/edges/paths as GraphStepIn/GraphEdgeIn/GraphPathIn shapes", async () => {
    const client = makeClient({ saveAutomationGraph: vi.fn().mockResolvedValue(baseAutomation) });
    const { result } = renderHook(() =>
      useAutomationDraft({ client, automationId: "auto-1", automation: baseAutomation })
    );

    await act(async () => {
      await result.current.save();
    });

    const body = (client.saveAutomationGraph as ReturnType<typeof vi.fn>).mock.calls[0][1];
    expect(body.version).toBe(baseAutomation.updated_at);
    expect(body.steps).toEqual([
      {
        id: "step-trigger",
        block_id: "block-trigger",
        role: "trigger",
        position: 0,
        params: {},
        output_key: null,
        container_step_id: null,
      },
    ]);
    expect(body.edges).toEqual([]);
    expect(body.paths).toEqual([]);
  });

  it("calls onServerAutomationChanged with the fresh AutomationOut on success", async () => {
    const saved: AutomationOut = { ...baseAutomation, updated_at: "2026-08-02T00:00:00Z" };
    const client = makeClient({ saveAutomationGraph: vi.fn().mockResolvedValue(saved) });
    const onServerAutomationChanged = vi.fn();
    const { result } = renderHook(() =>
      useAutomationDraft({
        client,
        automationId: "auto-1",
        automation: baseAutomation,
        onServerAutomationChanged,
      })
    );

    await act(async () => {
      await result.current.save();
    });

    expect(onServerAutomationChanged).toHaveBeenCalledWith(saved);
  });

  it("reveals the one-time webhook secret when the save response carries one", async () => {
    const saved: AutomationOut = {
      ...baseAutomation,
      webhooks: [
        {
          step_id: "step-trigger",
          rotate_token: "step-trigger",
          step_name: "Webhook Trigger",
          url: "https://collhive.example/webhooks/abc",
          auth_mode: "token",
          signature_header: null,
          secret: "s3cr3t",
        },
      ],
    };
    const client = makeClient({ saveAutomationGraph: vi.fn().mockResolvedValue(saved) });
    const { result } = renderHook(() =>
      useAutomationDraft({ client, automationId: "auto-1", automation: baseAutomation })
    );

    await act(async () => {
      await result.current.save();
    });

    expect(result.current.webhookSecrets).toEqual([
      {
        direction: "inbound",
        url: "https://collhive.example/webhooks/abc",
        secret: "s3cr3t",
        authType: "token",
        signatureHeader: null,
      },
    ]);

    act(() => result.current.dismissWebhookSecret());
    expect(result.current.webhookSecrets).toEqual([]);
  });

  it("reveals EVERY newly-minted webhook secret, not just the first (mutation-provable)", async () => {
    const saved: AutomationOut = {
      ...baseAutomation,
      webhooks: [
        {
          step_id: "step-trigger-a",
          rotate_token: "step-trigger-a",
          step_name: "Webhook Trigger A",
          url: "https://collhive.example/webhooks/aaa",
          auth_mode: "token",
          signature_header: null,
          secret: "secret-a",
        },
        {
          step_id: "step-trigger-b",
          rotate_token: "step-trigger-b",
          step_name: "Webhook Trigger B",
          url: "https://collhive.example/webhooks/bbb",
          auth_mode: "token",
          signature_header: null,
          secret: "secret-b",
        },
      ],
    };
    const client = makeClient({ saveAutomationGraph: vi.fn().mockResolvedValue(saved) });
    const { result } = renderHook(() =>
      useAutomationDraft({ client, automationId: "auto-1", automation: baseAutomation })
    );

    await act(async () => {
      await result.current.save();
    });

    expect(result.current.webhookSecrets).toEqual([
      {
        direction: "inbound",
        url: "https://collhive.example/webhooks/aaa",
        secret: "secret-a",
        authType: "token",
        signatureHeader: null,
      },
      {
        direction: "inbound",
        url: "https://collhive.example/webhooks/bbb",
        secret: "secret-b",
        authType: "token",
        signatureHeader: null,
      },
    ]);
  });

  it("does not reveal a webhook secret when the response carries none", async () => {
    const client = makeClient({ saveAutomationGraph: vi.fn().mockResolvedValue(baseAutomation) });
    const { result } = renderHook(() =>
      useAutomationDraft({ client, automationId: "auto-1", automation: baseAutomation })
    );
    await act(async () => {
      await result.current.save();
    });
    expect(result.current.webhookSecrets).toEqual([]);
  });

  it("on 422: surfaces the validation issues and leaves the draft dirty (nothing was saved)", async () => {
    const issues = [{ code: "missing_condition_left_ref", message: "boom", step_id: null }];
    const client = makeClient({
      saveAutomationGraph: vi.fn().mockRejectedValue(new AutomationGraphValidationError(issues)),
    });
    const { result } = renderHook(() =>
      useAutomationDraft({ client, automationId: "auto-1", automation: baseAutomation })
    );
    act(() => result.current.insertStep(conditionBlock, null));

    await act(async () => {
      await result.current.save();
    });

    expect(result.current.saveError).toEqual({ kind: "validation", issues });
    expect(result.current.dirty).toBe(true);
  });

  it("on 409: surfaces a conflict error", async () => {
    const client = makeClient({
      saveAutomationGraph: vi.fn().mockRejectedValue(new ApiError(409, "changed elsewhere")),
    });
    const { result } = renderHook(() =>
      useAutomationDraft({ client, automationId: "auto-1", automation: baseAutomation })
    );

    await act(async () => {
      await result.current.save();
    });

    expect(result.current.saveError).toEqual({ kind: "conflict" });
  });

  // The admin blueprint composer's own 409 —
  // never reachable from the employee's own save (its client never raises
  // this detail shape), but the ONE shared hook must still render it
  // correctly for the admin host that does. Distinguished from the plain
  // "conflict" 409 above by the backend's structured `ConflictError.detail`
  // — never by parsing `message`.
  it("on a 409 whose detail names confirm_trigger_webhook_addition: surfaces confirm_required, not conflict", async () => {
    const client = makeClient({
      saveAutomationGraph: vi
        .fn()
        .mockRejectedValue(
          confirmRequiredError(
            "confirm_trigger_webhook_addition",
            "This save adds a webhook trigger step..."
          )
        ),
    });
    const { result } = renderHook(() =>
      useAutomationDraft({ client, automationId: "auto-1", automation: baseAutomation })
    );

    await act(async () => {
      await result.current.save();
    });

    expect(result.current.saveError).toEqual({
      kind: "confirm_required",
      message: "This save adds a webhook trigger step...",
      flag: "confirm_trigger_webhook_addition",
    });
  });

  it("on a 409 whose detail names confirm_trigger_webhook_removal: surfaces confirm_required too", async () => {
    const client = makeClient({
      saveAutomationGraph: vi
        .fn()
        .mockRejectedValue(
          confirmRequiredError("confirm_trigger_webhook_removal", "This save removes...")
        ),
    });
    const { result } = renderHook(() =>
      useAutomationDraft({ client, automationId: "auto-1", automation: baseAutomation })
    );

    await act(async () => {
      await result.current.save();
    });

    expect(result.current.saveError).toEqual({
      kind: "confirm_required",
      message: "This save removes...",
      flag: "confirm_trigger_webhook_removal",
    });
  });

  // A 409 with a plain string detail (no structured shape) — e.g. the
  // pre-existing version-conflict 409 — must still classify as "conflict",
  // never confirm_required (defensive: proves the classifier requires the
  // FULL shape, not just "any object").
  it("on a 409 with no structured detail: still surfaces a plain conflict", async () => {
    const client = makeClient({
      saveAutomationGraph: vi.fn().mockRejectedValue(new ApiError(409, "changed elsewhere")),
    });
    const { result } = renderHook(() =>
      useAutomationDraft({ client, automationId: "auto-1", automation: baseAutomation })
    );

    await act(async () => {
      await result.current.save();
    });

    expect(result.current.saveError).toEqual({ kind: "conflict" });
  });

  it("save(extra) forwards the confirm flags to the client as a third argument, and a retry with them clears the error on success", async () => {
    const saveFn = vi
      .fn()
      .mockRejectedValueOnce(
        confirmRequiredError("confirm_trigger_webhook_addition", "This save adds...")
      )
      .mockResolvedValueOnce({ ...baseAutomation, updated_at: "2026-08-01T00:05:00Z" });
    const client = makeClient({ saveAutomationGraph: saveFn });
    const { result } = renderHook(() =>
      useAutomationDraft({ client, automationId: "auto-1", automation: baseAutomation })
    );

    await act(async () => {
      await result.current.save();
    });
    expect(result.current.saveError?.kind).toBe("confirm_required");

    await act(async () => {
      await result.current.save({ confirm_trigger_webhook_addition: true });
    });

    expect(saveFn).toHaveBeenLastCalledWith("auto-1", expect.anything(), {
      confirm_trigger_webhook_addition: true,
    });
    expect(result.current.saveError).toBeNull();
  });

  it("on any other error: surfaces a generic message", async () => {
    const client = makeClient({
      saveAutomationGraph: vi.fn().mockRejectedValue(new Error("network down")),
    });
    const { result } = renderHook(() =>
      useAutomationDraft({ client, automationId: "auto-1", automation: baseAutomation })
    );

    await act(async () => {
      await result.current.save();
    });

    expect(result.current.saveError).toEqual({ kind: "other", message: "network down" });
  });

  it("reports saving=true while the request is in flight", async () => {
    let resolveSave: (v: AutomationOut) => void = () => {};
    const client = makeClient({
      saveAutomationGraph: vi.fn(() => new Promise<AutomationOut>((r) => (resolveSave = r))),
    });
    const { result } = renderHook(() =>
      useAutomationDraft({ client, automationId: "auto-1", automation: baseAutomation })
    );

    let savePromise!: Promise<void>;
    act(() => {
      savePromise = result.current.save();
    });
    expect(result.current.saving).toBe(true);

    resolveSave(baseAutomation);
    await act(async () => {
      await savePromise;
    });
    expect(result.current.saving).toBe(false);
  });
});

describe("useAutomationDraft — validate", () => {
  it("sends the exact same payload shape save() would, but calls validateAutomationGraph", async () => {
    const client = makeClient({
      saveAutomationGraph: vi.fn(),
      validateAutomationGraph: vi.fn().mockResolvedValue({ issues: [] }),
    });
    const { result } = renderHook(() =>
      useAutomationDraft({ client, automationId: "auto-1", automation: baseAutomation })
    );

    await act(async () => {
      await result.current.validate();
    });

    expect(client.saveAutomationGraph).not.toHaveBeenCalled();
    const body = (client.validateAutomationGraph as ReturnType<typeof vi.fn>).mock.calls[0][1];
    expect(body.version).toBe(baseAutomation.updated_at);
    expect(body.steps).toEqual([
      {
        id: "step-trigger",
        block_id: "block-trigger",
        role: "trigger",
        position: 0,
        params: {},
        output_key: null,
        container_step_id: null,
      },
    ]);
    expect(body.edges).toEqual([]);
    expect(body.paths).toEqual([]);
  });

  it("on an empty result: clears saveError, resolves true, and does NOT touch dirty/draft", async () => {
    const client = makeClient({
      validateAutomationGraph: vi.fn().mockResolvedValue({ issues: [] }),
    });
    const { result } = renderHook(() =>
      useAutomationDraft({ client, automationId: "auto-1", automation: baseAutomation })
    );
    act(() => result.current.insertStep(actionBlock, null));
    expect(result.current.dirty).toBe(true);
    const draftBefore = result.current.draft;

    let resolved: boolean | undefined;
    await act(async () => {
      resolved = await result.current.validate();
    });

    expect(resolved).toBe(true);
    expect(result.current.saveError).toBeNull();
    // Nothing was written — dirty stays true, the draft object is untouched.
    expect(result.current.dirty).toBe(true);
    expect(result.current.draft).toBe(draftBefore);
  });

  it("on issues: surfaces them via the SAME saveError channel a failed save uses, and resolves false", async () => {
    const issues = [{ code: "missing_condition_left_ref", message: "boom", step_id: null }];
    const client = makeClient({
      validateAutomationGraph: vi.fn().mockResolvedValue({ issues }),
    });
    const { result } = renderHook(() =>
      useAutomationDraft({ client, automationId: "auto-1", automation: baseAutomation })
    );

    let resolved: boolean | undefined;
    await act(async () => {
      resolved = await result.current.validate();
    });

    expect(resolved).toBe(false);
    expect(result.current.saveError).toEqual({ kind: "validation", issues });
  });

  it("on error: surfaces a generic message and resolves false", async () => {
    const client = makeClient({
      validateAutomationGraph: vi.fn().mockRejectedValue(new Error("network down")),
    });
    const { result } = renderHook(() =>
      useAutomationDraft({ client, automationId: "auto-1", automation: baseAutomation })
    );

    let resolved: boolean | undefined;
    await act(async () => {
      resolved = await result.current.validate();
    });

    expect(resolved).toBe(false);
    expect(result.current.saveError).toEqual({ kind: "other", message: "network down" });
  });

  it("reports validating=true while the request is in flight, independent of saving", async () => {
    let resolveValidate: (v: { issues: never[] }) => void = () => {};
    const client = makeClient({
      validateAutomationGraph: vi.fn(() => new Promise((r) => (resolveValidate = r))),
    });
    const { result } = renderHook(() =>
      useAutomationDraft({ client, automationId: "auto-1", automation: baseAutomation })
    );

    let validatePromise!: Promise<boolean>;
    act(() => {
      validatePromise = result.current.validate();
    });
    expect(result.current.validating).toBe(true);
    expect(result.current.saving).toBe(false);

    resolveValidate({ issues: [] });
    await act(async () => {
      await validatePromise;
    });
    expect(result.current.validating).toBe(false);
  });

  it("a subsequent successful save clears an issue list a prior validate left in saveError", async () => {
    const issues = [{ code: "missing_condition_left_ref", message: "boom", step_id: null }];
    const client = makeClient({
      validateAutomationGraph: vi.fn().mockResolvedValue({ issues }),
      saveAutomationGraph: vi.fn().mockResolvedValue(baseAutomation),
    });
    const { result } = renderHook(() =>
      useAutomationDraft({ client, automationId: "auto-1", automation: baseAutomation })
    );

    await act(async () => {
      await result.current.validate();
    });
    expect(result.current.saveError).toEqual({ kind: "validation", issues });

    await act(async () => {
      await result.current.save();
    });
    expect(result.current.saveError).toBeNull();
  });

  describe("staleness guard", () => {
    it("PROBE3 — a validate() that resolves with issues AFTER a save has already completed is dropped silently, not painted over the fresh save", async () => {
      let resolveValidate: (v: { issues: unknown[] }) => void = () => {};
      const issues = [{ code: "no_runnable_steps", message: "boom", step_id: null }];
      const client = makeClient({
        validateAutomationGraph: vi.fn(() => new Promise((r) => (resolveValidate = r))),
        saveAutomationGraph: vi
          .fn()
          .mockResolvedValue({ ...baseAutomation, updated_at: "2026-08-02T00:00:00Z" }),
      });
      const { result } = renderHook(() =>
        useAutomationDraft({ client, automationId: "auto-1", automation: baseAutomation })
      );

      let validatePromise!: Promise<boolean>;
      act(() => {
        validatePromise = result.current.validate();
      });
      expect(result.current.validating).toBe(true);

      // The save completes FIRST, while the validate call above is still in
      // flight — replaces the draft object (a fresh, clean save).
      await act(async () => {
        await result.current.save();
      });
      expect(result.current.saveError).toBeNull();

      // The late validate result now lands, describing the PRE-save draft.
      resolveValidate({ issues });
      let resolved: boolean | undefined;
      await act(async () => {
        resolved = await validatePromise;
      });

      expect(resolved).toBe(false);
      // The phantom issues never land — the saveError left by the
      // successful save (null) is untouched.
      expect(result.current.saveError).toBeNull();
    });

    it("PROBE4 — a validate() clean result that resolves AFTER a further edit is dropped silently, not shown as a clean banner for the edited draft", async () => {
      let resolveValidate: (v: { issues: never[] }) => void = () => {};
      const client = makeClient({
        validateAutomationGraph: vi.fn(() => new Promise((r) => (resolveValidate = r))),
      });
      const { result } = renderHook(() =>
        useAutomationDraft({ client, automationId: "auto-1", automation: baseAutomation })
      );

      let validatePromise!: Promise<boolean>;
      act(() => {
        validatePromise = result.current.validate();
      });

      // The user edits mid-flight — replaces the draft object.
      act(() => result.current.insertStep(actionBlock, null));
      const draftAfterEdit = result.current.draft;

      resolveValidate({ issues: [] });
      let resolved: boolean | undefined;
      await act(async () => {
        resolved = await validatePromise;
      });

      // The caller (AutomationsScreen.handleValidate) only shows the "no
      // issues found" confirmation when this resolves true — a stale clean
      // result must resolve false instead, for exactly this reason.
      expect(resolved).toBe(false);
      expect(result.current.draft).toBe(draftAfterEdit);
    });

    it("a validate() result that lands with NOTHING having changed still applies normally (not universally suppressed)", async () => {
      const client = makeClient({
        validateAutomationGraph: vi.fn().mockResolvedValue({ issues: [] }),
      });
      const { result } = renderHook(() =>
        useAutomationDraft({ client, automationId: "auto-1", automation: baseAutomation })
      );

      let resolved: boolean | undefined;
      await act(async () => {
        resolved = await result.current.validate();
      });

      expect(resolved).toBe(true);
      expect(result.current.saveError).toBeNull();
    });
  });
});

describe("useAutomationDraft — reloadAfterConflict", () => {
  it("re-fetches the automation and resets the draft, clearing dirty and the conflict error", async () => {
    const fresh: AutomationOut = { ...baseAutomation, updated_at: "2026-08-03T00:00:00Z" };
    const client = makeClient({
      saveAutomationGraph: vi.fn().mockRejectedValue(new ApiError(409, "changed elsewhere")),
      getAutomation: vi.fn().mockResolvedValue(fresh),
    });
    const onServerAutomationChanged = vi.fn();
    const { result } = renderHook(() =>
      useAutomationDraft({
        client,
        automationId: "auto-1",
        automation: baseAutomation,
        onServerAutomationChanged,
      })
    );
    act(() => result.current.insertStep(actionBlock, null));
    await act(async () => {
      await result.current.save();
    });
    expect(result.current.saveError).toEqual({ kind: "conflict" });

    await act(async () => {
      await result.current.reloadAfterConflict();
    });

    expect(client.getAutomation).toHaveBeenCalledWith("auto-1");
    expect(result.current.dirty).toBe(false);
    expect(result.current.saveError).toBeNull();
    expect(result.current.draft?.steps).toHaveLength(1); // back to server truth — the local insert is gone
    expect(onServerAutomationChanged).toHaveBeenCalledWith(fresh);
  });
});

describe("useAutomationDraft — webhook secret does not leak across automations", () => {
  it("clears the revealed secret when the open automation changes to a DIFFERENT one", async () => {
    const saved: AutomationOut = {
      ...baseAutomation,
      webhooks: [
        {
          step_id: "step-trigger",
          rotate_token: "step-trigger",
          step_name: "Webhook Trigger",
          url: "https://collhive.example/webhooks/abc",
          auth_mode: "token",
          signature_header: null,
          secret: "s3cr3t",
        },
      ],
    };
    const client = makeClient({ saveAutomationGraph: vi.fn().mockResolvedValue(saved) });
    const { result, rerender } = renderHook(
      (props: { automationId: string; automation: AutomationOut }) =>
        useAutomationDraft({ client, ...props }),
      { initialProps: { automationId: "auto-1", automation: baseAutomation } }
    );

    await act(async () => {
      await result.current.save();
    });
    expect(result.current.webhookSecrets.length).toBeGreaterThan(0);

    const other: AutomationOut = { ...baseAutomation, id: "auto-2", steps: [] };
    rerender({ automationId: "auto-2", automation: other });

    expect(result.current.webhookSecrets).toEqual([]);
  });

  it("clears the revealed secret when the automation closes (automationId -> null)", async () => {
    const saved: AutomationOut = {
      ...baseAutomation,
      webhooks: [
        {
          step_id: "step-trigger",
          rotate_token: "step-trigger",
          step_name: "Webhook Trigger",
          url: "https://collhive.example/webhooks/abc",
          auth_mode: "token",
          signature_header: null,
          secret: "s3cr3t",
        },
      ],
    };
    const client = makeClient({ saveAutomationGraph: vi.fn().mockResolvedValue(saved) });
    const { result, rerender } = renderHook(
      (props: { automationId: string | null; automation: AutomationOut | null }) =>
        useAutomationDraft({ client, ...props }),
      {
        initialProps: {
          automationId: "auto-1" as string | null,
          automation: baseAutomation as AutomationOut | null,
        },
      }
    );

    await act(async () => {
      await result.current.save();
    });
    expect(result.current.webhookSecrets.length).toBeGreaterThan(0);

    rerender({ automationId: null, automation: null });

    expect(result.current.webhookSecrets).toEqual([]);
  });
});

describe("useAutomationDraft — insertStep clears a stale saveError", () => {
  it("clears saveError when a further edit is made after a failed save", async () => {
    const issues = [{ code: "missing_condition_left_ref", message: "boom", step_id: null }];
    const client = makeClient({
      saveAutomationGraph: vi.fn().mockRejectedValue(new AutomationGraphValidationError(issues)),
    });
    const { result } = renderHook(() =>
      useAutomationDraft({ client, automationId: "auto-1", automation: baseAutomation })
    );

    await act(async () => {
      await result.current.save();
    });
    expect(result.current.saveError).not.toBeNull();

    act(() => result.current.insertStep(actionBlock, null));

    expect(result.current.saveError).toBeNull();
  });
});

describe("useAutomationDraft — discard", () => {
  it("drops pending edits and reverts to the last-loaded server state", () => {
    const { result } = renderHook(() =>
      useAutomationDraft({
        client: makeClient(),
        automationId: "auto-1",
        automation: baseAutomation,
      })
    );
    act(() => result.current.insertStep(actionBlock, null));
    expect(result.current.dirty).toBe(true);
    expect(result.current.draft?.steps).toHaveLength(2);

    act(() => result.current.discard());

    expect(result.current.dirty).toBe(false);
    expect(result.current.draft?.steps).toHaveLength(1);
  });
});

// ---------------------------------------------------------------------------
// wiring + structural ops (SPEC)
// ---------------------------------------------------------------------------

/** trigger -> condition -> {yes: actionA, no: actionB} */
const branchedAutomation: AutomationOut = {
  id: "auto-branched",
  display_name: "Branched Automation",
  enabled: true,
  status: "active",
  last_run_at: null,
  created_at: "2026-08-01T00:00:00Z",
  updated_at: "2026-08-01T00:00:00Z",
  steps: [
    { id: "step-trigger", block_id: "block-trigger", role: "trigger", position: 0, params: {} },
    {
      id: "step-condition",
      block_id: "block-condition",
      role: "condition",
      position: 0,
      params: { left_ref: "{trigger.n}", operator: "gt", right: "0" },
    },
    { id: "step-a", block_id: "block-action", role: "action", position: 0, params: {} },
    { id: "step-b", block_id: "block-action", role: "action", position: 1, params: {} },
  ],
  edges: [
    {
      id: "e-trigger-cond",
      from_step_id: "step-trigger",
      to_step_id: "step-condition",
      outcome_key: null,
    },
    { id: "e-cond-a", from_step_id: "step-condition", to_step_id: "step-a", outcome_key: "yes" },
    { id: "e-cond-b", from_step_id: "step-condition", to_step_id: "step-b", outcome_key: "no" },
  ],
  paths: [
    {
      id: "path-yes",
      condition_step_id: "step-condition",
      outcome_key: "yes",
      name: "yes",
      color: "#d9b878",
      when: "true",
    },
    {
      id: "path-no",
      condition_step_id: "step-condition",
      outcome_key: "no",
      name: "no",
      color: "#5f8fa8",
      when: "false",
    },
  ],
} as unknown as AutomationOut;

describe("useAutomationDraft — setEdgeOutcome (the branch editor)", () => {
  it("sets the matched edge's outcome_key, marks dirty, clears saveError", () => {
    const { result } = renderHook(() =>
      useAutomationDraft({
        client: makeClient(),
        automationId: "auto-branched",
        automation: branchedAutomation,
      })
    );
    const edge = result.current.draft?.edges.find((e) => e.id === "e-cond-a");
    act(() => result.current.setEdgeOutcome(edge!, null));

    const updated = result.current.draft?.edges.find((e) => e.id === "e-cond-a");
    expect(updated?.outcome_key).toBeNull();
    expect(result.current.dirty).toBe(true);
  });

  it("does not touch any other edge", () => {
    const { result } = renderHook(() =>
      useAutomationDraft({
        client: makeClient(),
        automationId: "auto-branched",
        automation: branchedAutomation,
      })
    );
    const edge = result.current.draft?.edges.find((e) => e.id === "e-cond-a");
    act(() => result.current.setEdgeOutcome(edge!, null));

    const untouched = result.current.draft?.edges.find((e) => e.id === "e-cond-b");
    expect(untouched?.outcome_key).toBe("no");
  });

  it("is a no-op while a save is in flight (save-in-flight freeze)", async () => {
    let resolveSave: (v: AutomationOut) => void = () => {};
    const client = makeClient({
      saveAutomationGraph: vi.fn(() => new Promise<AutomationOut>((r) => (resolveSave = r))),
    });
    const { result } = renderHook(() =>
      useAutomationDraft({ client, automationId: "auto-branched", automation: branchedAutomation })
    );
    let savePromise!: Promise<void>;
    act(() => {
      savePromise = result.current.save();
    });
    const edge = result.current.draft?.edges.find((e) => e.id === "e-cond-a");
    act(() => result.current.setEdgeOutcome(edge!, null));
    expect(result.current.draft?.edges.find((e) => e.id === "e-cond-a")?.outcome_key).toBe("yes");

    resolveSave(branchedAutomation);
    await act(async () => {
      await savePromise;
    });
  });

  // ---------------------------------------------------------------------
  // Moving a chip onto a row where an
  // equivalent edge already exists must MERGE, not manufacture a
  // duplicate_edge. Mirrors addEdge's own "never a duplicate_edge" guard.
  // ---------------------------------------------------------------------

  it("merges onto an existing row instead of manufacturing a duplicate_edge: C->X[yes] + C->X[no], moving 'no' to 'yes' leaves ONE edge", () => {
    const shape: AutomationOut = {
      ...branchedAutomation,
      steps: [
        branchedAutomation.steps![0],
        branchedAutomation.steps![1],
        { id: "step-x", block_id: "block-action", role: "action", position: 0, params: {} },
      ],
      edges: [
        branchedAutomation.edges![0],
        {
          id: "e-cond-x-yes",
          from_step_id: "step-condition",
          to_step_id: "step-x",
          outcome_key: "yes",
        },
        {
          id: "e-cond-x-no",
          from_step_id: "step-condition",
          to_step_id: "step-x",
          outcome_key: "no",
        },
      ],
    } as unknown as AutomationOut;
    const { result } = renderHook(() =>
      useAutomationDraft({ client: makeClient(), automationId: "auto-branched", automation: shape })
    );

    const noEdge = result.current.draft?.edges.find((e) => e.id === "e-cond-x-no");
    act(() => result.current.setEdgeOutcome(noEdge!, "yes"));

    const toX = result.current.draft?.edges.filter(
      (e) => e.from_step_id === "step-condition" && e.to_step_id === "step-x"
    );
    expect(toX).toHaveLength(1);
    expect(toX?.[0]?.id).toBe("e-cond-x-yes");
    expect(toX?.[0]?.outcome_key).toBe("yes");
    expect(result.current.dirty).toBe(true);
  });

  it("merges a labelled edge moved to 'always' onto an existing PLAIN edge to the same target", () => {
    const shape: AutomationOut = {
      ...branchedAutomation,
      steps: [
        branchedAutomation.steps![0],
        branchedAutomation.steps![1],
        { id: "step-x", block_id: "block-action", role: "action", position: 0, params: {} },
      ],
      edges: [
        branchedAutomation.edges![0],
        {
          id: "e-cond-x-yes",
          from_step_id: "step-condition",
          to_step_id: "step-x",
          outcome_key: "yes",
        },
        {
          id: "e-cond-x-plain",
          from_step_id: "step-condition",
          to_step_id: "step-x",
          outcome_key: null,
        },
      ],
    } as unknown as AutomationOut;
    const { result } = renderHook(() =>
      useAutomationDraft({ client: makeClient(), automationId: "auto-branched", automation: shape })
    );

    const yesEdge = result.current.draft?.edges.find((e) => e.id === "e-cond-x-yes");
    act(() => result.current.setEdgeOutcome(yesEdge!, null));

    const toX = result.current.draft?.edges.filter(
      (e) => e.from_step_id === "step-condition" && e.to_step_id === "step-x"
    );
    expect(toX).toHaveLength(1);
    expect(toX?.[0]?.id).toBe("e-cond-x-plain");
    expect(toX?.[0]?.outcome_key).toBeNull();
  });
});

describe("useAutomationDraft — addEdge / removeEdge (the fan-in editor)", () => {
  it("addEdge appends a new PLAIN edge", () => {
    const { result } = renderHook(() =>
      useAutomationDraft({
        client: makeClient(),
        automationId: "auto-branched",
        automation: branchedAutomation,
      })
    );
    act(() => result.current.addEdge("step-a", "step-b"));

    const added = result.current.draft?.edges.find(
      (e) => e.from_step_id === "step-a" && e.to_step_id === "step-b"
    );
    expect(added).toBeDefined();
    expect(added?.outcome_key).toBeNull();
    expect(result.current.dirty).toBe(true);
  });

  it("addEdge is a no-op when the exact plain edge already exists (never a duplicate_edge)", () => {
    const { result } = renderHook(() =>
      useAutomationDraft({
        client: makeClient(),
        automationId: "auto-branched",
        automation: branchedAutomation,
      })
    );
    const before = result.current.draft?.edges.length;
    act(() => result.current.addEdge("step-trigger", "step-condition"));
    expect(result.current.draft?.edges.length).toBe(before);
  });

  it("removeEdge drops exactly the matched edge", () => {
    const { result } = renderHook(() =>
      useAutomationDraft({
        client: makeClient(),
        automationId: "auto-branched",
        automation: branchedAutomation,
      })
    );
    const edge = result.current.draft?.edges.find((e) => e.id === "e-cond-b");
    act(() => result.current.removeEdge(edge!));

    expect(result.current.draft?.edges.find((e) => e.id === "e-cond-b")).toBeUndefined();
    expect(result.current.draft?.edges).toHaveLength(2);
    expect(result.current.dirty).toBe(true);
  });
});

describe("useAutomationDraft — deleteStep", () => {
  it("removes the step and re-joins the graph via spliceStepDeletion", () => {
    const { result } = renderHook(() =>
      useAutomationDraft({
        client: makeClient(),
        automationId: "auto-branched",
        automation: branchedAutomation,
      })
    );
    act(() => result.current.deleteStep("step-condition"));

    expect(result.current.draft?.steps.map((s) => s.id)).toEqual([
      "step-trigger",
      "step-a",
      "step-b",
    ]);
    expect(result.current.draft?.paths).toEqual([]);
    const newEdges =
      result.current.draft?.edges.filter((e) => e.from_step_id === "step-trigger") ?? [];
    expect(newEdges).toHaveLength(2);
    for (const e of newEdges) expect(e.outcome_key).toBeNull();
    expect(result.current.dirty).toBe(true);
  });

  it("is a no-op while a save is in flight (save-in-flight freeze)", async () => {
    let resolveSave: (v: AutomationOut) => void = () => {};
    const client = makeClient({
      saveAutomationGraph: vi.fn(() => new Promise<AutomationOut>((r) => (resolveSave = r))),
    });
    const { result } = renderHook(() =>
      useAutomationDraft({ client, automationId: "auto-branched", automation: branchedAutomation })
    );
    let savePromise!: Promise<void>;
    act(() => {
      savePromise = result.current.save();
    });
    act(() => result.current.deleteStep("step-a"));
    expect(result.current.draft?.steps.some((s) => s.id === "step-a")).toBe(true);

    resolveSave(branchedAutomation);
    await act(async () => {
      await savePromise;
    });
  });
});

describe("useAutomationDraft — setStepContainer (container assignment)", () => {
  /** trigger -> loop(for_each) -> body(action); a separate top-level `outsider` also feeds `body` directly (an ineligible edge that a container move must drop). */
  const withLoop: AutomationOut = {
    ...branchedAutomation,
    id: "auto-loop",
    steps: [
      { id: "step-trigger", block_id: "block-trigger", role: "trigger", position: 0, params: {} },
      {
        id: "step-loop",
        block_id: "block-for-each",
        role: "for_each",
        position: 0,
        params: { list_ref: "{trigger.items}" },
      },
      { id: "step-outsider", block_id: "block-action", role: "action", position: 1, params: {} },
      {
        id: "step-body",
        block_id: "block-action",
        role: "action",
        position: 0,
        params: {},
        container_step_id: null,
      },
    ],
    edges: [
      { id: "e1", from_step_id: "step-trigger", to_step_id: "step-loop", outcome_key: null },
      { id: "e2", from_step_id: "step-loop", to_step_id: "step-body", outcome_key: null },
      // `step-outsider` -> `step-body`: valid ONLY while step-body is top-level.
      { id: "e3", from_step_id: "step-outsider", to_step_id: "step-body", outcome_key: null },
    ],
    paths: [],
  } as unknown as AutomationOut;

  it("sets container_step_id and drops the now-ineligible edge, surfacing it via containerChangeNotice", () => {
    const { result } = renderHook(() =>
      useAutomationDraft({ client: makeClient(), automationId: "auto-loop", automation: withLoop })
    );

    act(() => result.current.setStepContainer("step-body", "step-loop"));

    const body = result.current.draft?.steps.find((s) => s.id === "step-body");
    expect(body?.container_step_id).toBe("step-loop");
    // e2 (loop -> body) stays; e3 (outsider -> body) is dropped.
    expect(result.current.draft?.edges.find((e) => e.id === "e2")).toBeDefined();
    expect(result.current.draft?.edges.find((e) => e.id === "e3")).toBeUndefined();
    expect(result.current.containerChangeNotice?.droppedEdges.map((e) => e.id)).toEqual(["e3"]);
    expect(result.current.containerChangeNotice?.stepId).toBe("step-body");
    expect(result.current.dirty).toBe(true);
  });

  it("clearContainerChangeNotice clears it", () => {
    const { result } = renderHook(() =>
      useAutomationDraft({ client: makeClient(), automationId: "auto-loop", automation: withLoop })
    );
    act(() => result.current.setStepContainer("step-body", "step-loop"));
    expect(result.current.containerChangeNotice).not.toBeNull();

    act(() => result.current.clearContainerChangeNotice());
    expect(result.current.containerChangeNotice).toBeNull();
  });

  it("a later unrelated edit clears a stale containerChangeNotice", () => {
    const { result } = renderHook(() =>
      useAutomationDraft({ client: makeClient(), automationId: "auto-loop", automation: withLoop })
    );
    act(() => result.current.setStepContainer("step-body", "step-loop"));
    expect(result.current.containerChangeNotice).not.toBeNull();

    act(() => result.current.updateStepParams("step-outsider", { a: "1" }));
    expect(result.current.containerChangeNotice).toBeNull();
  });

  it("moving one of two body siblings out of the loop drops the now-cross-boundary edge between them", () => {
    const twoBodySteps: AutomationOut = {
      ...withLoop,
      steps: [
        withLoop.steps![0],
        withLoop.steps![1],
        {
          id: "step-body1",
          block_id: "block-action",
          role: "action",
          position: 0,
          params: {},
          container_step_id: "step-loop",
        },
        {
          id: "step-body2",
          block_id: "block-action",
          role: "action",
          position: 1,
          params: {},
          container_step_id: "step-loop",
        },
      ],
      edges: [
        { id: "e1", from_step_id: "step-trigger", to_step_id: "step-loop", outcome_key: null },
        { id: "e2", from_step_id: "step-loop", to_step_id: "step-body1", outcome_key: null },
        { id: "e3", from_step_id: "step-body1", to_step_id: "step-body2", outcome_key: null },
      ],
    } as unknown as AutomationOut;
    const { result } = renderHook(() =>
      useAutomationDraft({
        client: makeClient(),
        automationId: "auto-loop",
        automation: twoBodySteps,
      })
    );

    // Un-nest body2: it's no longer in the same container as body1, and
    // body1 isn't the loop node itself, so body1 -> body2 stops being valid.
    act(() => result.current.setStepContainer("step-body2", null));

    const body2 = result.current.draft?.steps.find((s) => s.id === "step-body2");
    expect(body2?.container_step_id).toBeNull();
    expect(result.current.draft?.edges.find((e) => e.id === "e3")).toBeUndefined();
    expect(result.current.draft?.edges.find((e) => e.id === "e2")).toBeDefined();
    expect(result.current.containerChangeNotice?.droppedEdges.map((e) => e.id)).toEqual(["e3"]);
  });
});

describe("useAutomationDraft — removePath / addFalsePath", () => {
  it("removePath drops the path and its exclusively-labelled edges", () => {
    const { result } = renderHook(() =>
      useAutomationDraft({
        client: makeClient(),
        automationId: "auto-branched",
        automation: branchedAutomation,
      })
    );
    act(() => result.current.removePath("path-no"));

    expect(result.current.draft?.paths.map((p) => p.id)).toEqual(["path-yes"]);
    expect(result.current.draft?.edges.find((e) => e.id === "e-cond-b")).toBeUndefined();
    // Untouched: the yes edge/path, and step-b itself (orphans are flagged, not deleted).
    expect(result.current.draft?.edges.find((e) => e.id === "e-cond-a")).toBeDefined();
    expect(result.current.draft?.steps.some((s) => s.id === "step-b")).toBe(true);
    expect(result.current.dirty).toBe(true);
  });

  it("addFalsePath restores a when='false' path when none exists", () => {
    const trueOnly: AutomationOut = {
      ...branchedAutomation,
      paths: [branchedAutomation.paths![0]],
      edges: [branchedAutomation.edges![0], branchedAutomation.edges![1]],
    } as unknown as AutomationOut;
    const { result } = renderHook(() =>
      useAutomationDraft({
        client: makeClient(),
        automationId: "auto-branched",
        automation: trueOnly,
      })
    );

    act(() => result.current.addFalsePath("step-condition"));

    const restored = result.current.draft?.paths.find((p) => p.when === "false");
    expect(restored).toBeDefined();
    expect(restored?.name).toBe("no");
    expect(result.current.dirty).toBe(true);
  });

  it("addFalsePath is a no-op when a false path already exists", () => {
    const { result } = renderHook(() =>
      useAutomationDraft({
        client: makeClient(),
        automationId: "auto-branched",
        automation: branchedAutomation,
      })
    );
    const before = result.current.draft?.paths.length;
    act(() => result.current.addFalsePath("step-condition"));
    expect(result.current.draft?.paths.length).toBe(before);
  });
});
